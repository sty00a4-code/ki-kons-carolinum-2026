"""Kompetenzkatalog: Kompetenzen (lesen: alle angemeldeten, ändern: Admin).
Welche Klasse welche Kompetenz übt, steht unter /classes/{id}/competencies."""

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit
from ..database import get_db
from ..schemas import CompetencyIn, CompetencyOut, CompetencyUpdate
from ..security import User, admin_only, any_user

router = APIRouter(prefix="/competencies", tags=["competencies"])

_SELECT = """
    select
        comp.id, comp.code, comp.name, comp.descr, comp.category_id,
        c.name as category
    from competencies as comp
    left join categories as c on comp.category_id = c.id
"""


def _class_ids(db: Session, competency_id: int) -> list[int]:
    return list(
        db.execute(
            text(
                "select class_id from class_competencies "
                "where competency_id = :id order by class_id"
            ),
            {"id": competency_id},
        ).scalars()
    )


def _load(db: Session, competency_id: int) -> CompetencyOut:
    row = (
        db.execute(text(_SELECT + " where comp.id = :id"), {"id": competency_id})
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Kompetenz nicht gefunden")
    return CompetencyOut.model_validate({**row, "class_ids": _class_ids(db, competency_id)})


def _check_category(db: Session, category_id: int | None) -> None:
    if category_id is None:
        return
    if db.execute(
        text("select 1 from categories where id = :id"), {"id": category_id}
    ).first() is None:
        raise HTTPException(status_code=422, detail=f"Unbekannte category_id: {category_id}")


@router.get("", response_model=list[CompetencyOut])
def list_competencies(
    category_id: int | None = None,
    class_id: int | None = None,
    _: User = Depends(any_user),
    db: Session = Depends(get_db),
):
    """Alle Kompetenzen, optional nach Kategorie oder Klasse gefiltert."""
    rows = (
        db.execute(
            text(
                _SELECT
                + """
                where (:category_id is null or comp.category_id = :category_id)
                  and (:class_id is null or comp.id in (
                        select competency_id from class_competencies
                        where class_id = :class_id))
                order by comp.id
                """
            ),
            {"category_id": category_id, "class_id": class_id},
        )
        .mappings()
        .all()
    )
    links: dict[int, list[int]] = {}
    for cid, kid in db.execute(
        text("select competency_id, class_id from class_competencies order by class_id")
    ):
        links.setdefault(cid, []).append(kid)
    return [
        CompetencyOut.model_validate({**r, "class_ids": links.get(r["id"], [])})
        for r in rows
    ]


@router.get("/{competency_id}", response_model=CompetencyOut)
def get_competency(
    competency_id: int, _: User = Depends(any_user), db: Session = Depends(get_db)
):
    return _load(db, competency_id)


@router.post("", response_model=CompetencyOut, status_code=201)
def create_competency(
    payload: CompetencyIn,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Legt eine Kompetenz an. Der Code ist eindeutig (409)."""
    _check_category(db, payload.category_id)
    try:
        result = db.execute(
            text(
                "insert into competencies (code, name, descr, category_id) "
                "values (:code, :name, :descr, :category_id)"
            ),
            payload.model_dump(),
        )
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=f"Code schon vergeben: {payload.code}"
        ) from None
    audit.record(
        db, user, "create", "competency", result.lastrowid, after=payload.model_dump()
    )
    db.commit()
    return _load(db, result.lastrowid)


@router.patch("/{competency_id}", response_model=CompetencyOut)
def update_competency(
    competency_id: int,
    payload: CompetencyUpdate,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    before = _load(db, competency_id)
    changes = payload.model_dump(exclude_unset=True)
    for field in ("code", "name"):
        if field in changes and changes[field] is None:
            raise HTTPException(status_code=422, detail=f"{field} darf nicht null sein")
    if "category_id" in changes:
        _check_category(db, changes["category_id"])
    if changes:
        set_clause = ", ".join(f"{field} = :{field}" for field in changes)
        try:
            db.execute(
                text(f"update competencies set {set_clause} where id = :id"),
                {**changes, "id": competency_id},
            )
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=409, detail=f"Code schon vergeben: {changes.get('code')}"
            ) from None
        after = _load(db, competency_id)
        audit.record(
            db,
            user,
            "update",
            "competency",
            competency_id,
            before=before.model_dump(),
            after=after.model_dump(),
        )
        db.commit()
    return _load(db, competency_id)


@router.delete("/{competency_id}", status_code=204)
def delete_competency(
    competency_id: int,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Löscht eine Kompetenz samt Klassen-Zuordnung. 409, wenn Studierende sie
    schon erworben haben oder eine OSCE-Station darauf verweist."""
    before = _load(db, competency_id)
    for table, label in (
        ("student_competencies", "erworbene Kompetenzen"),
        ("osce_stations", "OSCE-Stationen"),
    ):
        count = db.execute(
            text(f"select count(*) from {table} where competency_id = :id"),
            {"id": competency_id},
        ).scalar()
        if count:
            raise HTTPException(
                status_code=409,
                detail=f"Kompetenz wird noch von {count} {label} verwendet",
            )
    db.execute(
        text("delete from class_competencies where competency_id = :id"),
        {"id": competency_id},
    )
    db.execute(text("delete from competencies where id = :id"), {"id": competency_id})
    audit.record(
        db, user, "delete", "competency", competency_id, before=before.model_dump()
    )
    db.commit()
    return Response(status_code=204)
