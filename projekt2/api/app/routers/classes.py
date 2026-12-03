from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import audit
from ..database import get_db
from ..schemas import (
    ClassCompetenciesIn,
    ClassOut,
    ClassUpdate,
    CompetencyOut,
    CriterionIn,
    CriterionOut,
    CriterionUpdate,
)
from ..security import User, admin_only, any_user
from .competencies import list_competencies

router = APIRouter(prefix="/classes", tags=["classes"])
criteria_router = APIRouter(prefix="/criteria", tags=["classes"])

# coalesce fängt ein von Hand gesetztes null ab, die Vorgabe der Spalte ist 1.
_SELECT = """
    select
        cl.id,
        cl.name,
        cl.descr,
        cl.min_count,
        cl.min_points,
        cl.difficulty,
        cl.expected_dur_min,
        cl.setting,
        cl.category_id,
        c.name as category,
        coalesce(cl.stretchable, 1) as stretchable,
        cl.max_semesters
    from classes as cl
    join categories as c on cl.category_id = c.id
"""


@router.get("", response_model=list[ClassOut])
def list_classes(_: User = Depends(any_user), db: Session = Depends(get_db)):
    """Katalog für die UI, damit sie die class_ids nicht hart codieren muss."""
    query = text(_SELECT + " order by c.id, cl.id;")
    rows = db.execute(query).mappings()
    return [ClassOut.model_validate(r) for r in rows]


def _load_class(class_id: int, db: Session) -> ClassOut:
    query = text(_SELECT + " where cl.id = :class_id")
    row = db.execute(query, {"class_id": class_id}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Klasse nicht gefunden")
    return ClassOut.model_validate(row)


@router.patch("/{class_id}", response_model=ClassOut)
def update_class(
    class_id: int,
    payload: ClassUpdate,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Planungswerte einer Klasse ändern (Admin). Nur gesendete Felder werden
    geschrieben, ein gesendetes null löscht den Wert."""
    before = _load_class(class_id, db)
    changes = payload.model_dump(exclude_unset=True)
    if changes:
        set_clause = ", ".join(f"{field} = :{field}" for field in changes)
        db.execute(
            text(f"update classes set {set_clause} where id = :class_id"),
            {**changes, "class_id": class_id},
        )
        audit.record(
            db,
            user,
            "update",
            "class",
            class_id,
            before={k: getattr(before, k) for k in changes},
            after=changes,
        )
        db.commit()
    return _load_class(class_id, db)


# --- Kompetenzen und Bewertungskriterien einer Klasse ---------------------------------


@router.get("/{class_id}/competencies", response_model=list[CompetencyOut])
def get_class_competencies(
    class_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Kompetenzen, die diese Klasse übt (class_competencies)."""
    _load_class(class_id, db)
    return list_competencies(class_id=class_id, _=user, db=db)


@router.put("/{class_id}/competencies", response_model=list[CompetencyOut])
def set_class_competencies(
    class_id: int,
    payload: ClassCompetenciesIn,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Ersetzt die Kompetenz-Zuordnung der Klasse durch die gesendete Liste
    (leere Liste = alle lösen). 422 bei unbekannter competency_id. Gilt für
    künftige Bewertungen; bereits erworbene Kompetenzen ändern sich erst bei
    der nächsten Neuberechnung (POST /students/{id}/competencies/recalculate)."""
    _load_class(class_id, db)
    wanted = sorted(set(payload.competency_ids))
    known = set(db.execute(text("select id from competencies")).scalars())
    unknown = [cid for cid in wanted if cid not in known]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unbekannte competency_id: {unknown}")
    before = list(
        db.execute(
            text("select competency_id from class_competencies where class_id = :c"),
            {"c": class_id},
        ).scalars()
    )
    db.execute(text("delete from class_competencies where class_id = :c"), {"c": class_id})
    for cid in wanted:
        db.execute(
            text("insert into class_competencies (class_id, competency_id) values (:c, :k)"),
            {"c": class_id, "k": cid},
        )
    audit.record(
        db,
        user,
        "update",
        "class_competencies",
        class_id,
        before={"competency_ids": sorted(before)},
        after={"competency_ids": wanted},
    )
    db.commit()
    return get_class_competencies(class_id, user, db)


def _criterion(db: Session, criterion_id: int) -> CriterionOut:
    row = (
        db.execute(
            text(
                "select id, class_id, criterion, max_points, weight "
                "from assessment_criteria where id = :id"
            ),
            {"id": criterion_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Kriterium nicht gefunden")
    return CriterionOut.model_validate(row)


@router.get("/{class_id}/criteria", response_model=list[CriterionOut])
def list_criteria(
    class_id: int, _: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Bewertungskriterien der Klasse."""
    _load_class(class_id, db)
    rows = db.execute(
        text(
            "select id, class_id, criterion, max_points, weight "
            "from assessment_criteria where class_id = :c order by id"
        ),
        {"c": class_id},
    ).mappings()
    return [CriterionOut.model_validate(r) for r in rows]


@router.post("/{class_id}/criteria", response_model=CriterionOut, status_code=201)
def create_criterion(
    class_id: int,
    payload: CriterionIn,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Neues Bewertungskriterium. Hinweis: ein zusätzliches Kriterium macht
    bereits bewertete Behandlungen unvollständig (sie gelten erst wieder nach
    Nachbewertung als bestanden, siehe Neuberechnung der Kompetenzen)."""
    _load_class(class_id, db)
    result = db.execute(
        text(
            "insert into assessment_criteria (class_id, criterion, max_points, weight) "
            "values (:class_id, :criterion, :max_points, :weight)"
        ),
        {"class_id": class_id, **payload.model_dump()},
    )
    audit.record(
        db,
        user,
        "create",
        "assessment_criterion",
        result.lastrowid,
        after={"class_id": class_id, **payload.model_dump()},
    )
    db.commit()
    return _criterion(db, result.lastrowid)


@criteria_router.patch("/{criterion_id}", response_model=CriterionOut)
def update_criterion(
    criterion_id: int,
    payload: CriterionUpdate,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    before = _criterion(db, criterion_id)
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        if value is None:
            raise HTTPException(status_code=422, detail=f"{field} darf nicht null sein")
    if changes:
        set_clause = ", ".join(f"{field} = :{field}" for field in changes)
        db.execute(
            text(f"update assessment_criteria set {set_clause} where id = :id"),
            {**changes, "id": criterion_id},
        )
        after = _criterion(db, criterion_id)
        audit.record(
            db,
            user,
            "update",
            "assessment_criterion",
            criterion_id,
            before=before.model_dump(),
            after=after.model_dump(),
        )
        db.commit()
    return _criterion(db, criterion_id)


@criteria_router.delete("/{criterion_id}", status_code=204)
def delete_criterion(
    criterion_id: int,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """409, solange Bewertungen auf das Kriterium verweisen."""
    before = _criterion(db, criterion_id)
    count = db.execute(
        text("select count(*) from case_assessments where criterion_id = :id"),
        {"id": criterion_id},
    ).scalar()
    if count:
        raise HTTPException(
            status_code=409, detail=f"Kriterium hat noch {count} Bewertungen"
        )
    db.execute(
        text("delete from assessment_criteria where id = :id"), {"id": criterion_id}
    )
    audit.record(
        db, user, "delete", "assessment_criterion", criterion_id, before=before.model_dump()
    )
    db.commit()
    return Response(status_code=204)
