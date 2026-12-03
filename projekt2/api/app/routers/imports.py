"""Massenimport (Admin). CSV-Dateien lädt `python -m app.cli import-csv` hoch;
diese Endpunkte nehmen dieselben Zeilen als JSON, z.B. aus einem Upload der UI."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..database import get_db
from ..schemas import ClassPointsImport, ImportResult, PatientsImport
from ..security import User, admin_only
from ..services import importer

router = APIRouter(prefix="/import", tags=["import"])


@router.post("/class-points", response_model=ImportResult)
def import_class_points(
    payload: ClassPointsImport,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Leistungspunkte je Student, Klasse und Semester (ersetzt vorhandene
    Zeilen). Mit dry_run=true wird nur geprüft und gezählt. Bei Fehlern 422
    mit errors je Zeile und ohne jede Änderung."""
    return importer.import_class_points(db, user, payload.rows, payload.dry_run)


@router.post("/patients", response_model=ImportResult)
def import_patients(
    payload: PatientsImport,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Patienten anlegen (Pseudonym, Alter, Kategorie). dry_run und Fehler wie
    bei class-points."""
    return importer.import_patients(db, user, payload.rows, payload.dry_run)
