"""Bewertungen von Behandlungen und daraus erworbene Kompetenzen.

Lehrende bewerten eine Behandlung je Kriterium der Klasse. Sind alle Kriterien
bewertet und erreicht der gewichtete Punkteanteil die Schwelle
(PROJEKT2_COMPETENCY_THRESHOLD, Standard 0.6), erwirbt der Student die
Kompetenzen der Klasse (siehe services/progress.py). Jede Änderung leitet die
Kompetenzen des Studenten neu ab.
"""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import audit
from ..database import get_db
from ..schemas import (
    AssessmentBulkIn,
    AssessmentIn,
    AssessmentOut,
    AssessmentSummary,
    ManualCompetencyIn,
    StudentCompetencyOut,
)
from ..security import (
    User,
    any_user,
    ensure_student_access,
    require_roles,
    scoped_student_id,
)
from ..services import progress

_writer = require_roles("teacher", "admin")

router = APIRouter(prefix="/treatment-cases", tags=["assessments"])
student_router = APIRouter(prefix="/students", tags=["competencies"])


def _case(db: Session, case_id: int):
    row = (
        db.execute(
            text(
                "select id, student_id, class_id from treatment_cases "
                "where id = :id and deleted_at is null"
            ),
            {"id": case_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Behandlungsfall nicht gefunden")
    return row


def _items(db: Session, case_id: int) -> list[AssessmentOut]:
    rows = db.execute(
        text(
            """
            select a.id, a.treatment_case_id, a.criterion_id, k.criterion,
                   k.max_points, k.weight, a.points_achieved, a.graded_by,
                   a.graded_at, a.notes
            from case_assessments as a
            join assessment_criteria as k on a.criterion_id = k.id
            where a.treatment_case_id = :id
            order by k.id
            """
        ),
        {"id": case_id},
    ).mappings()
    return [AssessmentOut.model_validate(r) for r in rows]


def _summary(db: Session, case) -> AssessmentSummary:
    score = progress.case_score(db, case["id"], case["class_id"])
    return AssessmentSummary(
        treatment_case_id=case["id"],
        class_id=case["class_id"],
        items=_items(db, case["id"]),
        criteria_total=score["criteria_total"],
        criteria_assessed=score["criteria_assessed"],
        complete=score["complete"],
        score_pct=None if score["score"] is None else round(100 * score["score"], 1),
        threshold_pct=round(100 * score["threshold"], 1),
        passed=score["passed"],
    )


@router.get("/{case_id}/assessments", response_model=AssessmentSummary)
def get_assessments(
    case_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Bewertungen der Behandlung samt Ergebnis (bestanden, Punkteanteil).
    Studierende sehen nur ihre eigenen."""
    case = _case(db, case_id)
    ensure_student_access(user, case["student_id"])
    return _summary(db, case)


def _upsert(db: Session, user: User, case, criterion_id: int, payload: AssessmentIn):
    criterion = (
        db.execute(
            text(
                "select id, class_id, max_points from assessment_criteria where id = :id"
            ),
            {"id": criterion_id},
        )
        .mappings()
        .first()
    )
    if criterion is None or criterion["class_id"] != case["class_id"]:
        raise HTTPException(
            status_code=422,
            detail=f"Kriterium {criterion_id} gehört nicht zur Klasse der Behandlung",
        )
    if criterion["max_points"] is not None and payload.points_achieved > float(
        criterion["max_points"]
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                f"points_achieved ({payload.points_achieved}) größer als "
                f"max_points ({criterion['max_points']})"
            ),
        )
    before = (
        db.execute(
            text(
                "select points_achieved, graded_by, graded_at, notes from "
                "case_assessments where treatment_case_id = :c and criterion_id = :k"
            ),
            {"c": case["id"], "k": criterion_id},
        )
        .mappings()
        .first()
    )
    values = {
        "c": case["id"],
        "k": criterion_id,
        "points": payload.points_achieved,
        "by": user.username,
        "at": (payload.graded_at or date.today()).isoformat(),
        "notes": payload.notes,
    }
    db.execute(
        text(
            """
            insert into case_assessments
                (treatment_case_id, criterion_id, points_achieved, graded_by,
                 graded_at, notes)
            values (:c, :k, :points, :by, :at, :notes)
            on conflict (treatment_case_id, criterion_id) do update set
                points_achieved = excluded.points_achieved,
                graded_by = excluded.graded_by,
                graded_at = excluded.graded_at,
                notes = excluded.notes
            """
        ),
        values,
    )
    audit.record(
        db,
        user,
        "update" if before else "create",
        "case_assessment",
        f"{case['id']}/{criterion_id}",
        before=before,
        after={
            "points_achieved": payload.points_achieved,
            "graded_by": user.username,
            "graded_at": values["at"],
            "notes": payload.notes,
        },
    )


@router.put(
    "/{case_id}/assessments/{criterion_id}", response_model=AssessmentSummary
)
def put_assessment(
    case_id: int,
    criterion_id: int,
    payload: AssessmentIn,
    user: User = Depends(_writer),
    db: Session = Depends(get_db),
):
    """Bewertet ein Kriterium (neu oder korrigiert). 422, wenn das Kriterium
    nicht zur Klasse der Behandlung gehört oder die Punkte über max_points
    liegen. Antwort: der neue Gesamtstand der Behandlung."""
    case = _case(db, case_id)
    _upsert(db, user, case, criterion_id, payload)
    progress.rederive_competencies(db, case["student_id"])
    db.commit()
    return _summary(db, case)


@router.put("/{case_id}/assessments", response_model=AssessmentSummary)
def put_assessments(
    case_id: int,
    payload: AssessmentBulkIn,
    user: User = Depends(_writer),
    db: Session = Depends(get_db),
):
    """Mehrere Kriterien auf einmal bewerten (alles oder nichts)."""
    case = _case(db, case_id)
    for item in payload.items:
        _upsert(db, user, case, item.criterion_id, item)
    progress.rederive_competencies(db, case["student_id"])
    db.commit()
    return _summary(db, case)


@router.delete("/{case_id}/assessments/{criterion_id}", status_code=204)
def delete_assessment(
    case_id: int,
    criterion_id: int,
    user: User = Depends(_writer),
    db: Session = Depends(get_db),
):
    """Nimmt eine Bewertung zurück (steht mit dem alten Wert im Audit-Log)."""
    case = _case(db, case_id)
    before = (
        db.execute(
            text(
                "select points_achieved, graded_by, graded_at, notes from "
                "case_assessments where treatment_case_id = :c and criterion_id = :k"
            ),
            {"c": case_id, "k": criterion_id},
        )
        .mappings()
        .first()
    )
    if before is None:
        raise HTTPException(status_code=404, detail="Bewertung nicht gefunden")
    db.execute(
        text(
            "delete from case_assessments "
            "where treatment_case_id = :c and criterion_id = :k"
        ),
        {"c": case_id, "k": criterion_id},
    )
    audit.record(
        db, user, "delete", "case_assessment", f"{case_id}/{criterion_id}", before=before
    )
    progress.rederive_competencies(db, case["student_id"])
    db.commit()
    return Response(status_code=204)


# --- Erworbene Kompetenzen eines Studenten ---------------------------------------------

_COMPETENCIES = """
    select sc.competency_id, comp.code, comp.name, c.name as category,
           sc.semester_achieved, sc.evidence_type,
           sc.treatment_cases_id as treatment_case_id,
           sc.student_osce_results_id as osce_result_id
    from student_competencies as sc
    join competencies as comp on sc.competency_id = comp.id
    left join categories as c on comp.category_id = c.id
    where sc.student_id = :student_id
"""


def _student_competencies(db: Session, student_id: int) -> list[StudentCompetencyOut]:
    rows = db.execute(
        text(_COMPETENCIES + " order by comp.id"), {"student_id": student_id}
    ).mappings()
    return [StudentCompetencyOut.model_validate(r) for r in rows]


def _require_student(db: Session, student_id: int) -> None:
    if db.execute(
        text("select 1 from students where id = :id"), {"id": student_id}
    ).first() is None:
        raise HTTPException(status_code=404, detail="Student nicht gefunden")


@student_router.get("/{student_id}/competencies", response_model=list[StudentCompetencyOut])
def list_student_competencies(
    student_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Von dieser Person erworbene Kompetenzen mit Nachweis (Behandlung,
    OSCE oder manuell) und Semester."""
    scoped_student_id(user, student_id)
    _require_student(db, student_id)
    return _student_competencies(db, student_id)


@student_router.put(
    "/{student_id}/competencies/{competency_id}", response_model=StudentCompetencyOut
)
def grant_competency(
    student_id: int,
    competency_id: int,
    payload: ManualCompetencyIn,
    user: User = Depends(_writer),
    db: Session = Depends(get_db),
):
    """Trägt eine Kompetenz von Hand ein (Nachweis 'manual'). 409, wenn sie
    schon aus einer Behandlung oder OSCE abgeleitet ist."""
    _require_student(db, student_id)
    if db.execute(
        text("select 1 from competencies where id = :id"), {"id": competency_id}
    ).first() is None:
        raise HTTPException(status_code=404, detail="Kompetenz nicht gefunden")
    existing = (
        db.execute(
            text(
                "select evidence_type from student_competencies "
                "where student_id = :s and competency_id = :k"
            ),
            {"s": student_id, "k": competency_id},
        )
        .mappings()
        .first()
    )
    if existing is not None and existing["evidence_type"] != "manual":
        raise HTTPException(
            status_code=409,
            detail=f"Kompetenz ist schon über '{existing['evidence_type']}' nachgewiesen",
        )
    db.execute(
        text(
            """
            insert into student_competencies
                (student_id, competency_id, semester_achieved, evidence_type)
            values (:s, :k, :sem, 'manual')
            on conflict (student_id, competency_id) do update set
                semester_achieved = excluded.semester_achieved
            """
        ),
        {"s": student_id, "k": competency_id, "sem": payload.semester_achieved},
    )
    audit.record(
        db,
        user,
        "update" if existing else "create",
        "student_competency",
        f"{student_id}/{competency_id}",
        after={"semester_achieved": payload.semester_achieved, "evidence_type": "manual"},
    )
    db.commit()
    return next(
        c for c in _student_competencies(db, student_id) if c.competency_id == competency_id
    )


@student_router.delete("/{student_id}/competencies/{competency_id}", status_code=204)
def revoke_competency(
    student_id: int,
    competency_id: int,
    user: User = Depends(_writer),
    db: Session = Depends(get_db),
):
    """Nimmt eine MANUELL eingetragene Kompetenz zurück. Abgeleitete
    verschwinden nur, wenn ihre Bewertung bzw. OSCE-Zeile sich ändert (409)."""
    row = (
        db.execute(
            text(
                "select evidence_type, semester_achieved from student_competencies "
                "where student_id = :s and competency_id = :k"
            ),
            {"s": student_id, "k": competency_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Kompetenz nicht erworben")
    if row["evidence_type"] != "manual":
        raise HTTPException(
            status_code=409,
            detail=f"Nachweis '{row['evidence_type']}' lässt sich nur über seine Quelle ändern",
        )
    db.execute(
        text(
            "delete from student_competencies where student_id = :s and competency_id = :k"
        ),
        {"s": student_id, "k": competency_id},
    )
    audit.record(
        db, user, "delete", "student_competency", f"{student_id}/{competency_id}", before=row
    )
    db.commit()
    return Response(status_code=204)


@student_router.post(
    "/{student_id}/competencies/recalculate", response_model=list[StudentCompetencyOut]
)
def recalculate_competencies(
    student_id: int, user: User = Depends(_writer), db: Session = Depends(get_db)
):
    """Leitet die Kompetenzen aus Bewertungen und OSCE-Ergebnissen neu ab, z.B.
    nach geänderter Kriterienliste, Klassen-Zuordnung oder einem OSCE-Import.
    Manuelle Einträge bleiben. Antwort: der neue Stand."""
    _require_student(db, student_id)
    progress.rederive_competencies(db, student_id)
    audit.record(db, user, "update", "student_competencies", student_id, reason="recalculate")
    db.commit()
    return _student_competencies(db, student_id)
