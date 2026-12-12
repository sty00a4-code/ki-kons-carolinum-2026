"""Matching-Vorschläge: Ergebnis des Matchings speichern, je Paar bestätigen
oder ablehnen, Bestätigungen in patient_assignments übernehmen.

Ablauf: POST /matching-proposals (Lehrende/Admin) rechnet und speichert. Nur
Admins entscheiden (wie bei PUT /assignments, das Zuordnungen schreibt). Eine
Bestätigung prüft den aktuellen Stand: ist der Patient inzwischen einem
anderen Studierenden zugeordnet, gibt es 409 (oder overwrite=true).
"""

import json

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import audit
from ..database import get_db
from ..pagination import Page, fetch_page, page_params
from ..schemas import MatchingProposalIn, ProposalApplyIn, ProposalDecisionIn
from ..security import User, admin_only, staff
from ..services import assignment_service
from .assignments import _CURRENT, upsert_assignment

router = APIRouter(
    prefix="/matching-proposals", tags=["matching-proposals"], dependencies=[Depends(staff)]
)

_ITEM_SELECT = """
    select i.id, i.proposal_id, i.patient_id,
           coalesce(p.pseudonym, p.name) as patient, i.student_id, i.score,
           i.round, i.explanation, i.status, i.decided_by, i.decided_at,
           i.decision_note
    from matching_proposal_items as i
    join patients as p on i.patient_id = p.id
"""

_PROPOSAL_SELECT = """
    select m.id, m.created_at, m.created_by, m.algorithm_version, m.strategy,
           m.parameters, m.semester, m.note, m.total_score,
           (select count(*) from matching_proposal_items i
             where i.proposal_id = m.id and i.status = 'pending') as pending,
           (select count(*) from matching_proposal_items i
             where i.proposal_id = m.id and i.status = 'accepted') as accepted,
           (select count(*) from matching_proposal_items i
             where i.proposal_id = m.id and i.status = 'rejected') as rejected
    from matching_proposals as m
"""


def _proposal(row) -> dict:
    data = dict(row)
    data["parameters"] = json.loads(data["parameters"]) if data["parameters"] else None
    data["status"] = "open" if data["pending"] else "closed"
    return data


def _item(row) -> dict:
    data = dict(row)
    data["explanation"] = json.loads(data["explanation"]) if data["explanation"] else []
    return data


def _get_proposal(db: Session, proposal_id: int) -> dict:
    row = db.execute(text(_PROPOSAL_SELECT + " where m.id = :id"), {"id": proposal_id}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Vorschlag nicht gefunden")
    return _proposal(row)


def _get_item(db: Session, proposal_id: int, item_id: int) -> dict:
    row = db.execute(
        text(_ITEM_SELECT + " where i.id = :id and i.proposal_id = :pid"),
        {"id": item_id, "pid": proposal_id},
    ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Paar nicht gefunden")
    return _item(row)


def _with_items(db: Session, proposal_id: int, status: str | None = None) -> dict:
    data = _get_proposal(db, proposal_id)
    query = _ITEM_SELECT + " where i.proposal_id = :pid"
    params: dict = {"pid": proposal_id}
    if status:
        query += " and i.status = :status"
        params["status"] = status
    data["items"] = [
        _item(r) for r in db.execute(text(query + " order by i.id"), params).mappings()
    ]
    return data


@router.post("", status_code=201)
def create_proposal(
    payload: MatchingProposalIn,
    user: User = Depends(staff),
    db: Session = Depends(get_db),
):
    """Rechnet das Matching und speichert jedes Paar als offenen Vorschlag."""
    result = assignment_service.suggest_global_matching(
        db,
        strategy=payload.strategy,
        max_per_student=payload.max_per_student,
        scoring=payload.scoring,
        setting=payload.setting,
        max_minutes_per_student=payload.max_minutes_per_student,
        respect_existing=payload.respect_existing,
    )
    proposal_id = db.execute(
        text(
            """
            insert into matching_proposals
                (created_by, algorithm_version, strategy, parameters, semester, note, total_score)
            values (:by, :version, :strategy, :parameters, :semester, :note, :total)
            """
        ),
        {
            "by": user.username,
            "version": result["algorithm_version"],
            "strategy": result["strategy"],
            "parameters": json.dumps(result["parameters"]),
            "semester": payload.semester,
            "note": payload.note,
            "total": result["total_score"],
        },
    ).lastrowid
    for a in result["assignments"]:
        db.execute(
            text(
                """
                insert into matching_proposal_items
                    (proposal_id, patient_id, student_id, score, round, explanation)
                values (:pid, :patient, :student, :score, :round, :explanation)
                """
            ),
            {
                "pid": proposal_id,
                "patient": a["patient_id"],
                "student": a["student_id"],
                "score": a["score"],
                "round": a.get("round"),
                "explanation": json.dumps(a["matched_classes"], ensure_ascii=False),
            },
        )
    audit.record(
        db, user, "create", "matching_proposal", proposal_id,
        after={"pairs": len(result["assignments"]), **result["parameters"]},
    )
    db.commit()
    return _with_items(db, proposal_id)


@router.get("")
def list_proposals(
    response: Response,
    status: str | None = None,
    page: Page = Depends(page_params),
    db: Session = Depends(get_db),
):
    """Neueste zuerst. status=open: mit offenen Paaren; status=closed: alle entschieden."""
    if status not in (None, "open", "closed"):
        raise HTTPException(status_code=422, detail="status muss open oder closed sein")
    sql = f"select * from ({_PROPOSAL_SELECT})"
    if status:
        sql += " where pending > 0" if status == "open" else " where pending = 0"
    rows = fetch_page(db, response, sql + " order by id desc", {}, page)
    return [_proposal(r) for r in rows]


@router.get("/{proposal_id}")
def get_proposal(proposal_id: int, status: str | None = None, db: Session = Depends(get_db)):
    """Vorschlag mit allen Paaren samt Begründung (matched_classes);
    status=pending|accepted|rejected filtert die Paare."""
    if status not in (None, "pending", "accepted", "rejected"):
        raise HTTPException(status_code=422, detail="Unbekannter status")
    return _with_items(db, proposal_id, status)


def _accept(
    db: Session, user: User, proposal: dict, item: dict, body: ProposalDecisionIn
) -> dict:
    """Bestätigt ein Paar (ohne Commit). Wirft 409 bei Konflikt."""
    if item["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Paar ist bereits {item['status']}")
    for table, field in (("patients", "patient_id"), ("students", "student_id")):
        if db.execute(
            text(f"select 1 from {table} where id = :id"), {"id": item[field]}
        ).first() is None:
            raise HTTPException(status_code=409, detail=f"{field} {item[field]} existiert nicht mehr")

    current = db.execute(text(_CURRENT), {"patient_id": item["patient_id"]}).mappings().first()
    if current is not None and current["student_id"] != item["student_id"] and not body.overwrite:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Patient {item['patient_id']} ist inzwischen Student {current['student_id']} "
                "zugeordnet (overwrite=true ersetzt das)"
            ),
        )
    if current is None or current["student_id"] != item["student_id"]:
        note = f"Matching-Vorschlag #{proposal['id']} ({proposal['algorithm_version']}), Score {item['score']}"
        upsert_assignment(
            db,
            user,
            item["patient_id"],
            {
                "student_id": item["student_id"],
                "semester": body.semester or proposal["semester"],
                "note": note,
            },
            reason=f"Matching-Vorschlag {proposal['id']}",
        )
    return _decide(db, user, item, "accepted", body.note)


def _decide(db: Session, user: User, item: dict, status: str, note: str | None) -> dict:
    db.execute(
        text(
            """
            update matching_proposal_items
            set status = :status, decided_by = :by, decided_at = current_timestamp,
                decision_note = :note
            where id = :id
            """
        ),
        {"status": status, "by": user.username, "note": note, "id": item["id"]},
    )
    audit.record(
        db, user, "update", "matching_proposal_item", item["id"],
        before={"status": item["status"]}, after={"status": status}, reason=note,
    )
    return _get_item(db, item["proposal_id"], item["id"])


@router.post("/{proposal_id}/items/{item_id}/accept")
def accept_item(
    proposal_id: int,
    item_id: int,
    body: ProposalDecisionIn | None = None,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Bestätigt ein Paar und schreibt es als Zuordnung (mit Historie und
    Audit). 409, wenn schon entschieden oder der Patient inzwischen einem
    anderen Studierenden zugeordnet ist (overwrite=true ersetzt das)."""
    body = body or ProposalDecisionIn()
    proposal = _get_proposal(db, proposal_id)
    item = _accept(db, user, proposal, _get_item(db, proposal_id, item_id), body)
    db.commit()
    return item


@router.post("/{proposal_id}/items/{item_id}/reject")
def reject_item(
    proposal_id: int,
    item_id: int,
    body: ProposalDecisionIn | None = None,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Lehnt ein Paar ab; die Zuordnung bleibt unverändert."""
    body = body or ProposalDecisionIn()
    _get_proposal(db, proposal_id)
    item = _get_item(db, proposal_id, item_id)
    if item["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Paar ist bereits {item['status']}")
    result = _decide(db, user, item, "rejected", body.note)
    db.commit()
    return result


@router.post("/{proposal_id}/apply")
def apply_proposal(
    proposal_id: int,
    body: ProposalApplyIn | None = None,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Bestätigt mehrere offene Paare (item_ids, sonst alle). Konflikte
    überspringen nur das betroffene Paar und stehen unter "skipped"; die
    übrigen werden übernommen."""
    body = body or ProposalApplyIn()
    proposal = _get_proposal(db, proposal_id)
    rows = db.execute(
        text(_ITEM_SELECT + " where i.proposal_id = :pid and i.status = 'pending' order by i.id"),
        {"pid": proposal_id},
    ).mappings().all()
    pending = {r["id"]: _item(r) for r in rows}
    if body.item_ids is not None:
        unknown = [i for i in body.item_ids if i not in pending]
        if unknown:
            raise HTTPException(
                status_code=422, detail=f"Keine offenen Paare mit id: {sorted(unknown)}"
            )
        pending = {i: pending[i] for i in body.item_ids}

    decision = ProposalDecisionIn(semester=body.semester, overwrite=body.overwrite)
    applied, skipped = [], []
    for item in pending.values():
        savepoint = db.begin_nested()
        try:
            applied.append(_accept(db, user, proposal, item, decision))
            savepoint.commit()
        except HTTPException as exc:
            savepoint.rollback()
            skipped.append({"item_id": item["id"], "patient_id": item["patient_id"], "reason": exc.detail})
    db.commit()
    return {"proposal_id": proposal_id, "applied": applied, "skipped": skipped}


@router.delete("/{proposal_id}", status_code=204)
def delete_proposal(
    proposal_id: int, user: User = Depends(admin_only), db: Session = Depends(get_db)
):
    """Löscht Vorschlag und Paare. Bereits übernommene Zuordnungen bleiben
    (sie stehen in /assignments samt Historie)."""
    proposal = _get_proposal(db, proposal_id)
    db.execute(text("delete from matching_proposal_items where proposal_id = :id"), {"id": proposal_id})
    db.execute(text("delete from matching_proposals where id = :id"), {"id": proposal_id})
    audit.record(
        db, user, "delete", "matching_proposal", proposal_id,
        before={k: proposal[k] for k in ("algorithm_version", "strategy", "accepted", "rejected", "pending")},
    )
    db.commit()
    return Response(status_code=204)
