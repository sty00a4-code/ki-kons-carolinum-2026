"""Massenimport für Leistungspunkte und Patienten (Endpunkte unter /import und
CLI `import-csv`). Alles oder nichts: gibt es auch nur einen fehlerhaften
Eintrag, wird nichts geschrieben und die Fehler stehen je Zeile im Ergebnis."""

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import audit
from ..routers.patients import pseudonym_policy_problem
from ..schemas import ClassPointsRow, ImportResult, PatientIn


def _fail(errors: list[dict]) -> None:
    shown = errors[:20]
    raise HTTPException(
        status_code=422,
        detail={
            "message": f"Import abgelehnt: {len(errors)} fehlerhafte Zeile(n), nichts geschrieben",
            "errors": shown,
        },
    )


def _error(index: int, message: str) -> dict:
    return {"location": "body", "field": f"rows.{index}", "message": message}


def import_class_points(
    db: Session, user, rows: list[ClassPointsRow], dry_run: bool
) -> ImportResult:
    """Setzt count/points je (Student, Klasse, Semester); vorhandene Zeilen
    werden ERSETZT, nicht addiert (der Import gilt als Quelle der Wahrheit für
    seine Zeilen). Behandlungspunkte aus /treatment-cases sind davon getrennt
    zu betrachten: wer dieselbe Zeile importiert, überschreibt sie."""
    students = set(db.execute(text("select id from students")).scalars())
    classes = set(db.execute(text("select id from classes")).scalars())
    errors, seen = [], set()
    for i, row in enumerate(rows):
        key = (row.student_id, row.class_id, row.semester)
        if row.student_id not in students:
            errors.append(_error(i, f"Unbekannte student_id: {row.student_id}"))
        if row.class_id not in classes:
            errors.append(_error(i, f"Unbekannte class_id: {row.class_id}"))
        if key in seen:
            errors.append(_error(i, "Doppelte Zeile (Student, Klasse, Semester)"))
        seen.add(key)
    if errors:
        _fail(errors)

    created = updated = 0
    for row in rows:
        exists = db.execute(
            text(
                "select 1 from students_classes where student_id = :s "
                "and class_id = :c and semester = :sem"
            ),
            {"s": row.student_id, "c": row.class_id, "sem": row.semester},
        ).first()
        created, updated = (created, updated + 1) if exists else (created + 1, updated)
        if dry_run:
            continue
        db.execute(
            text(
                """
                insert into students_classes (student_id, class_id, semester, count, points)
                values (:student_id, :class_id, :semester, :count, :points)
                on conflict (student_id, class_id, semester) do update set
                    count = excluded.count, points = excluded.points
                """
            ),
            row.model_dump(),
        )
    if dry_run:
        db.rollback()
    else:
        audit.record(
            db, user, "create", "import_class_points", None,
            after={"created": created, "updated": updated},
        )
        db.commit()
    return ImportResult(dry_run=dry_run, created=created, updated=updated)


def import_patients(
    db: Session, user, rows: list[PatientIn], dry_run: bool
) -> ImportResult:
    """Legt Patienten an. Pseudonyme müssen eindeutig sein (in der Datei und
    gegenüber dem Bestand); bei PROJEKT2_REQUIRE_PSEUDONYMS sind Klarnamen
    verboten."""
    existing = set(
        db.execute(
            text("select pseudonym from patients where pseudonym is not null")
        ).scalars()
    )
    errors, seen = [], set()
    for i, row in enumerate(rows):
        problem = pseudonym_policy_problem(row.name, row.pseudonym)
        if problem:
            errors.append(_error(i, problem))
        if row.pseudonym is not None:
            if row.pseudonym in existing:
                errors.append(_error(i, f"Pseudonym schon vergeben: {row.pseudonym}"))
            elif row.pseudonym in seen:
                errors.append(_error(i, f"Pseudonym doppelt in der Datei: {row.pseudonym}"))
            seen.add(row.pseudonym)
    if errors:
        _fail(errors)

    if not dry_run:
        for row in rows:
            db.execute(
                text(
                    "insert into patients (name, pseudonym, age, category) "
                    "values (:name, :pseudonym, :age, :category)"
                ),
                row.model_dump(),
            )
        audit.record(
            db, user, "create", "import_patients", None, after={"created": len(rows)}
        )
        db.commit()
    return ImportResult(dry_run=dry_run, created=len(rows), updated=0)
