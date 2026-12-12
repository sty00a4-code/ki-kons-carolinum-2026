"""Auswertungen auf Kompetenzbasis (Logik in services/analytics.py).

Lesen darf, wer die Daten sehen darf: Studierende nur die eigenen, Lehrende
und Admins alle. Lernempfehlungen und Kohorten sind nur für Lehrende/Admins.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..database import get_db
from ..security import User, any_user, ensure_student_access, staff
from ..services import analytics

router = APIRouter(tags=["insights"])


def _student_for(user: User, student_id: int, db: Session) -> int:
    ensure_student_access(user, student_id)
    if db.execute(text("select 1 from students where id = :id"), {"id": student_id}).first() is None:
        raise HTTPException(status_code=404, detail="Student nicht gefunden")
    return student_id


@router.get("/competency-model", dependencies=[Depends(any_user)])
def get_competency_model(db: Session = Depends(get_db)):
    """Kompetenzmodell als Baum: Kategorie -> Kompetenz -> übende Klassen (mit
    Soll, Schwierigkeit, Dauer, Setting), plus Lücken im Katalog selbst."""
    return analytics.competency_model(db)


@router.get("/students/{student_id}/competency-timeline")
def get_competency_timeline(
    student_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Längsschnitt je Semester: Punkte, kumuliert vs. Soll-Kurve, erworbene
    Kompetenzen, Trend (ahead/on_track/behind)."""
    return analytics.competency_timeline(db, _student_for(user, student_id, db))


@router.get("/students/{student_id}/gaps")
def get_gaps(student_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)):
    """Gap-Analyse: offene Klassen, fehlende Kompetenzen, Kategorien im
    Ungleichgewicht."""
    return analytics.gap_analysis(db, _student_for(user, student_id, db))


@router.get("/students/{student_id}/recommendations", dependencies=[Depends(staff)])
def get_recommendations(
    student_id: int,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    user: User = Depends(any_user),
    db: Session = Depends(get_db),
):
    """Lernempfehlungen für Lehrende: priorisierte, begründete Hinweise inklusive
    passender Patienten aus dem Matching."""
    return analytics.recommendations(db, _student_for(user, student_id, db), limit)


@router.get("/cohort/overview", dependencies=[Depends(staff)])
def get_cohort_overview(
    min_group_size: Annotated[int | None, Query(ge=2, le=1000)] = None,
    db: Session = Depends(get_db),
):
    """Aggregierte Kohortenübersicht ohne Einzelpersonen. Gruppen unter der
    Mindestgröße (PROJEKT2_MIN_COHORT_SIZE, per Parameter nur erhöhbar)
    werden nicht ausgewiesen."""
    return analytics.cohort_overview(db, min_group_size)
