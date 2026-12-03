"""Kommandozeile für Betrieb und Einrichtung.

    python -m app.cli migrate                      ausstehende Migrationen anwenden
    python -m app.cli status                       Migrationsstand und Benutzerzahl
    python -m app.cli create-user NAME ROLE [--student-id N] [--password-stdin]
    python -m app.cli list-users
    python -m app.cli import-csv class-points|patients DATEI [--dry-run]
    python -m app.cli pseudonymize-patients --mapping-out DATEI

CSV-Köpfe: class-points: student_id,class_id,semester,count,points;
patients: pseudonym,age,category (optional name). Trennzeichen , oder ;

Das Passwort wird abgefragt (nie als Argument, sonst steht es in der
Shell-Historie). Für Skripte: --password-stdin liest es aus der Standardeingabe.
Den ersten Admin legt man hiermit an, bevor man PROJEKT2_JWT_SECRET setzt.
"""

import argparse
import csv
import getpass
import sys
from pathlib import Path
from types import SimpleNamespace

from pydantic import ValidationError
from fastapi import HTTPException
from sqlalchemy import text

from sqlalchemy.exc import IntegrityError

from . import database
from .migrations import MIGRATIONS, current_version, migrate, pending_migrations
from .repositories import users as users_repo
from .security import ROLES


def _cmd_migrate(_args) -> int:
    applied = migrate(database.engine)
    if not applied:
        print("Datenbank ist aktuell.")
    for m in applied:
        print(f"Migration {m.version} angewendet: {m.name}")
    return 0


def _cmd_status(_args) -> int:
    print(f"Datenbank: {database.DB_PATH}")
    print(f"Stand: Migration {current_version(database.engine)} von {MIGRATIONS[-1].version}")
    for m in pending_migrations(database.engine):
        print(f"  ausstehend: {m.version} {m.name}")
    return 0


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Passwort (mind. 10 Zeichen): ")
    if first != getpass.getpass("Passwort wiederholen: "):
        raise SystemExit("Passwörter stimmen nicht überein.")
    return first


def _cmd_create_user(args) -> int:
    migrate(database.engine)  # sicherstellen, dass die users-Tabelle existiert
    if args.role == "student" and args.student_id is None:
        raise SystemExit("Rolle student braucht --student-id.")
    if args.role != "student" and args.student_id is not None:
        raise SystemExit("--student-id gibt es nur für die Rolle student.")
    password = _read_password(args.password_stdin)
    if len(password) < 10:
        raise SystemExit("Das Passwort ist zu kurz (mindestens 10 Zeichen).")
    with database.SessionLocal() as db:
        if args.student_id is not None and not users_repo.student_exists(
            db, args.student_id
        ):
            raise SystemExit(f"Unbekannte student_id: {args.student_id}")
        if args.student_id is not None and users_repo.student_account_id(
            db, args.student_id
        ):
            raise SystemExit(f"student_id {args.student_id} hat schon ein Konto.")
        try:
            user_id = users_repo.create_user(
                db, args.username, password, args.role, args.student_id
            )
            db.commit()
        except IntegrityError:
            raise SystemExit(f"Benutzername schon vergeben: {args.username}") from None
    print(f"Benutzer {args.username} ({args.role}) angelegt, id {user_id}.")
    return 0


def _cmd_list_users(_args) -> int:
    with database.SessionLocal() as db:
        for row in users_repo.list_users(db, limit=1000, offset=0):
            state = "aktiv" if row["active"] else "gesperrt"
            link = f" student_id={row['student_id']}" if row["student_id"] is not None else ""
            print(f"{row['id']:>4}  {row['username']:<24} {row['role']:<8} {state}{link}")
    return 0


_CLI_USER = SimpleNamespace(id=0, username="cli", role="admin")


def _read_csv(path: str) -> list[dict]:
    raw = Path(path).read_text(encoding="utf-8-sig")
    dialect = csv.Sniffer().sniff(raw.splitlines()[0], delimiters=",;")
    rows = []
    for record in csv.DictReader(raw.splitlines(), dialect=dialect):
        # Leere Zellen weglassen, damit die Standardwerte des Modells gelten.
        rows.append({k.strip(): v.strip() for k, v in record.items() if v and v.strip()})
    return rows


def _cmd_import_csv(args) -> int:
    from .schemas import ClassPointsRow, PatientIn
    from .services import importer

    migrate(database.engine)
    model = ClassPointsRow if args.kind == "class-points" else PatientIn
    rows = []
    for number, record in enumerate(_read_csv(args.file), start=2):  # Zeile 1 = Kopf
        try:
            rows.append(model.model_validate(record))
        except ValidationError as error:
            raise SystemExit(f"Zeile {number}: {error.errors()[0]['msg']}") from None
    run = importer.import_class_points if args.kind == "class-points" else importer.import_patients
    with database.SessionLocal() as db:
        try:
            result = run(db, _CLI_USER, rows, args.dry_run)
        except HTTPException as error:
            for item in error.detail["errors"]:
                print(f"  {item['field']}: {item['message']}")
            raise SystemExit(error.detail["message"]) from None
    mode = "geprüft (nichts geschrieben)" if result.dry_run else "geschrieben"
    print(f"{result.created} neu, {result.updated} aktualisiert, {mode}.")
    return 0


def _cmd_pseudonymize_patients(args) -> int:
    """Ersetzt Klarnamen durch Pseudonyme (P-0001, ...) und schreibt die
    Zuordnung id,pseudonym,name in eine Datei, die getrennt von der
    Datenbank aufbewahrt werden muss. Danach steht kein Name mehr in der DB."""
    migrate(database.engine)
    with database.SessionLocal() as db:
        rows = db.execute(
            text("select id, pseudonym, name from patients where name is not null order by id")
        ).mappings().all()
        mapping = []
        for row in rows:
            pseudonym = row["pseudonym"] or f"P-{row['id']:04d}"
            mapping.append((row["id"], pseudonym, row["name"]))
        if not mapping:
            print("Keine Patienten mit Klarnamen.")
            return 0
        with open(args.mapping_out, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["id", "pseudonym", "name"])
            writer.writerows(mapping)
        try:
            for pid, pseudonym, _name in mapping:
                db.execute(
                    text("update patients set pseudonym = :p, name = null where id = :id"),
                    {"p": pseudonym, "id": pid},
                )
            from . import audit

            audit.record(
                db, _CLI_USER, "update", "patients", None,
                after={"pseudonymized": len(mapping)},
            )
            db.commit()
        except Exception as error:
            db.rollback()
            raise SystemExit(f"Abgebrochen, nichts geändert: {error}") from None
    print(f"{len(mapping)} Patienten pseudonymisiert; Zuordnung in {args.mapping_out}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate").set_defaults(func=_cmd_migrate)
    sub.add_parser("status").set_defaults(func=_cmd_status)
    sub.add_parser("list-users").set_defaults(func=_cmd_list_users)
    create = sub.add_parser("create-user")
    create.add_argument("username")
    create.add_argument("role", choices=ROLES)
    create.add_argument("--student-id", type=int)
    create.add_argument("--password-stdin", action="store_true")
    create.set_defaults(func=_cmd_create_user)
    importer_cmd = sub.add_parser("import-csv")
    importer_cmd.add_argument("kind", choices=("class-points", "patients"))
    importer_cmd.add_argument("file")
    importer_cmd.add_argument("--dry-run", action="store_true")
    importer_cmd.set_defaults(func=_cmd_import_csv)
    pseudo = sub.add_parser("pseudonymize-patients")
    pseudo.add_argument("--mapping-out", required=True)
    pseudo.set_defaults(func=_cmd_pseudonymize_patients)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
