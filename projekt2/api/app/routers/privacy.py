"""Datenschutz (DSGVO) für Studierende.

- Auskunft (Art. 15): GET /students/{id}/export, für den Studierenden selbst
  und Admins.
- Anonymisieren: POST /students/{id}/anonymize löst den Personenbezug
  (Benutzerkonto weg, anon_code gelöscht), die Lerndaten bleiben für
  Kohortenauswertungen und Akkreditierung, sind aber niemandem mehr zuzuordnen.
- Löschen (Art. 17): DELETE /students/{id} entfernt alle Daten des Studierenden.

Das Audit-Log bleibt bestehen: es enthält nur technische IDs, keine Namen.
Aufbewahrungsfristen legt die Einrichtung fest; automatisch gelöscht wird nichts.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import audit
from ..database import get_db
from ..schemas import AnonymizeIn, ErasureResult
from ..security import User, admin_only, any_user, ensure_student_access

router = APIRouter(prefix="/students", tags=["privacy"])

# Tabellen mit student_id direkt (Reihenfolge fürs Löschen: Abhängige zuerst).
_STUDENT_TABLES = (
    "student_competencies",
    "student_osce_results",
    "students_classes",
    "students_categories",
    "patient_assignments",
    "patient_assignment_history",
    "analysis_jobs",
)


def _student(db: Session, student_id: int):
    row = (
        db.execute(
            text("select id, anon_code, enrollment_semester from students where id = :id"),
            {"id": student_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Student nicht gefunden")
    return row


def _rows(db: Session, sql: str, student_id: int) -> list[dict]:
    return [dict(r) for r in db.execute(text(sql), {"id": student_id}).mappings()]


@router.get("/{student_id}/export")
def export_student(
    student_id: int, user: User = Depends(any_user), db: Session = Depends(get_db)
):
    """Alle zu dieser Person gespeicherten Daten als JSON (Auskunftsrecht).
    Nur der Studierende selbst und Admins (Lehrende 403). Patienten erscheinen
    nur als ID."""
    if user.role == "teacher":
        raise HTTPException(status_code=403, detail="Auskunft nur für die Person selbst und Admins")
    ensure_student_access(user, student_id)
    student = _student(db, student_id)
    return {
        "student": dict(student),
        "user_accounts": _rows(
            db,
            "select id, username, role, active, created_at, last_login_at "
            "from users where student_id = :id",
            student_id,
        ),
        "class_points": _rows(
            db, "select * from students_classes where student_id = :id", student_id
        ),
        "category_points": _rows(
            db, "select * from students_categories where student_id = :id", student_id
        ),
        "treatment_cases": _rows(
            db, "select * from treatment_cases where student_id = :id order by id", student_id
        ),
        "assessments": _rows(
            db,
            "select a.* from case_assessments as a join treatment_cases as t "
            "on a.treatment_case_id = t.id where t.student_id = :id order by a.id",
            student_id,
        ),
        "competencies": _rows(
            db, "select * from student_competencies where student_id = :id", student_id
        ),
        "osce_results": _rows(
            db, "select * from student_osce_results where student_id = :id", student_id
        ),
        "patient_assignments": _rows(
            db, "select * from patient_assignments where student_id = :id", student_id
        ),
        "patient_assignment_history": _rows(
            db,
            "select * from patient_assignment_history where student_id = :id",
            student_id,
        ),
        "analysis_jobs": _rows(
            db,
            "select id, status, created_at, finished_at from analysis_jobs "
            "where student_id = :id",
            student_id,
        ),
    }


@router.post("/{student_id}/anonymize", response_model=ErasureResult)
def anonymize_student(
    student_id: int,
    payload: AnonymizeIn,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Löst den Personenbezug: löscht die Benutzerkonten des Studierenden und
    den anon_code. Die Lern- und Behandlungsdaten bleiben. Nicht umkehrbar."""
    before = _student(db, student_id)
    accounts = db.execute(
        text("delete from users where student_id = :id"), {"id": student_id}
    ).rowcount
    db.execute(text("update students set anon_code = null where id = :id"), {"id": student_id})
    audit.record(
        db,
        user,
        "update",
        "student",
        student_id,
        before={"had_anon_code": before["anon_code"] is not None},
        after={"anonymized": True, "accounts_removed": accounts},
        reason=payload.reason,
    )
    db.commit()
    return ErasureResult(
        student_id=student_id, mode="anonymized", removed={"users": accounts}
    )


@router.delete("/{student_id}", response_model=ErasureResult)
def delete_student(
    student_id: int,
    reason: Annotated[str, Query(min_length=3, max_length=500)],
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Löscht den Studierenden mit ALLEN Daten (Behandlungen, Bewertungen,
    Punkte, Kompetenzen, OSCE, Zuordnungen, Jobs, Konten). Endgültig; die
    Antwort zählt, was entfernt wurde. ?reason= ist Pflicht (Audit-Log)."""
    _student(db, student_id)
    removed: dict[str, int] = {}
    removed["case_assessments"] = db.execute(
        text(
            "delete from case_assessments where treatment_case_id in "
            "(select id from treatment_cases where student_id = :id)"
        ),
        {"id": student_id},
    ).rowcount
    for table in _STUDENT_TABLES:
        removed[table] = db.execute(
            text(f"delete from {table} where student_id = :id"), {"id": student_id}
        ).rowcount
    removed["treatment_cases"] = db.execute(
        text("delete from treatment_cases where student_id = :id"), {"id": student_id}
    ).rowcount
    removed["users"] = db.execute(
        text("delete from users where student_id = :id"), {"id": student_id}
    ).rowcount
    db.execute(text("delete from students where id = :id"), {"id": student_id})
    audit.record(
        db, user, "delete", "student", student_id, after={"removed": removed}, reason=reason
    )
    db.commit()
    return ErasureResult(student_id=student_id, mode="deleted", removed=removed)
