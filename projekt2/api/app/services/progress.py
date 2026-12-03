"""Aus Rohdaten abgeleiteter Lernstand.

Zwei Ableitungen, beide aus Behandlungen als Ereignissen:

1. Klassenpunkte: jede Behandlung zählt 1 Fall und `points` Punkte zu
   students_classes (Student x Klasse x Semester). apply_case() bucht eine
   Behandlung ein (sign=+1) oder zurück (sign=-1); Korrekturen buchen die alte
   Version zurück und die neue ein. Importierte Zeilen bleiben unberührt, die
   Behandlungen kommen nur oben drauf. Es gibt KEINE Rückrechnung für
   Behandlungen, die vor dieser Funktion erfasst wurden.

2. Erworbene Kompetenzen (student_competencies): eine Behandlung gilt als
   bestanden, wenn alle Bewertungskriterien ihrer Klasse bewertet sind und der
   gewichtete Punkteanteil die Schwelle erreicht
   (config.competency_threshold). Dann erwirbt der Student alle Kompetenzen der
   Klasse (class_competencies). Dazu zählen bestandene OSCE-Stationen mit
   Kompetenzbezug. rederive_competencies() berechnet diese Zeilen für einen
   Studenten komplett neu; manuell eingetragene Kompetenzen bleiben stehen.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import config

DERIVED_EVIDENCE = ("treatment_case", "osce")


def default_points(db: Session, patient_case_id: int | None) -> float:
    """Mittelwert aus min/max_points des geplanten Falls, sonst 0."""
    if patient_case_id is None:
        return 0.0
    row = db.execute(
        text("select min_points, max_points from patient_cases where id = :id"),
        {"id": patient_case_id},
    ).first()
    if row is None or row[0] is None or row[1] is None:
        return 0.0
    return (float(row[0]) + float(row[1])) / 2


def apply_case(db: Session, case, sign: int) -> None:
    """Bucht eine Behandlung (Mapping mit student_id, class_id, semester,
    points) auf students_classes. sign: +1 einbuchen, -1 zurückbuchen. Fehlen
    class_id oder student_id, passiert nichts."""
    if case["student_id"] is None or case["class_id"] is None:
        return
    key = {
        "student_id": case["student_id"],
        "class_id": case["class_id"],
        "semester": case["semester"],
    }
    points = float(case["points"] or 0) * sign
    db.execute(
        text(
            """
            insert into students_classes (student_id, class_id, semester, count, points)
            values (:student_id, :class_id, :semester, :count, :points)
            on conflict (student_id, class_id, semester) do update set
                count = max(0, count + excluded.count),
                points = max(0, points + excluded.points)
            """
        ),
        {**key, "count": sign, "points": max(points, 0) if sign > 0 else points},
    )
    # Eine durch Zurückbuchen leere Zeile entfernen.
    db.execute(
        text(
            """
            delete from students_classes
            where student_id = :student_id and class_id = :class_id
              and semester = :semester and count <= 0 and points <= 0
            """
        ),
        key,
    )


def case_score(db: Session, case_id: int, class_id: int | None) -> dict:
    """Bewertungsstand einer Behandlung: Kriterien gesamt/bewertet, gewichteter
    Punkteanteil (0 bis 1 oder None) und ob die Behandlung bestanden ist."""
    threshold = config.competency_threshold()
    if class_id is None:
        criteria = []
    else:
        criteria = (
            db.execute(
                text(
                    "select id, max_points, weight from assessment_criteria "
                    "where class_id = :c"
                ),
                {"c": class_id},
            )
            .mappings()
            .all()
        )
    given = {
        row["criterion_id"]: row["points_achieved"]
        for row in db.execute(
            text(
                "select criterion_id, points_achieved from case_assessments "
                "where treatment_case_id = :id"
            ),
            {"id": case_id},
        )
        .mappings()
        .all()
    }
    assessed = [c for c in criteria if c["id"] in given]
    complete = bool(criteria) and len(assessed) == len(criteria)

    weighted_max = sum(float(c["max_points"] or 0) * float(c["weight"] or 1) for c in assessed)
    weighted_got = sum(
        min(float(given[c["id"]] or 0), float(c["max_points"] or 0)) * float(c["weight"] or 1)
        for c in assessed
    )
    score = weighted_got / weighted_max if weighted_max > 0 else None
    return {
        "criteria_total": len(criteria),
        "criteria_assessed": len(assessed),
        "complete": complete,
        "score": score,
        "threshold": threshold,
        "passed": complete and score is not None and score >= threshold,
    }


def rederive_competencies(db: Session, student_id: int) -> int:
    """Berechnet die aus Behandlungen und OSCE abgeleiteten Kompetenzen eines
    Studenten neu (kein Commit) und gibt ihre Anzahl zurück."""
    db.execute(
        text(
            "delete from student_competencies where student_id = :s "
            "and evidence_type in ('treatment_case', 'osce')"
        ),
        {"s": student_id},
    )
    granted = 0

    cases = (
        db.execute(
            text(
                """
                select id, class_id, semester from treatment_cases
                where student_id = :s and deleted_at is null and class_id is not null
                order by semester, treatment_date, id
                """
            ),
            {"s": student_id},
        )
        .mappings()
        .all()
    )
    for case in cases:
        if not case_score(db, case["id"], case["class_id"])["passed"]:
            continue
        result = db.execute(
            text(
                """
                insert or ignore into student_competencies
                    (student_id, competency_id, semester_achieved,
                     evidence_type, treatment_cases_id)
                select :s, cc.competency_id, :semester, 'treatment_case', :case_id
                from class_competencies as cc where cc.class_id = :class_id
                """
            ),
            {
                "s": student_id,
                "semester": case["semester"],
                "case_id": case["id"],
                "class_id": case["class_id"],
            },
        )
        granted += max(result.rowcount, 0)

    result = db.execute(
        text(
            """
            insert or ignore into student_competencies
                (student_id, competency_id, semester_achieved,
                 evidence_type, student_osce_results_id)
            select r.student_id, st.competency_id, e.semester, 'osce', r.id
            from student_osce_results as r
            join osce_stations as st on r.station_id = st.id
            join osce_exams as e on st.exam_id = e.id
            where r.student_id = :s and r.passed = 1 and st.competency_id is not null
            order by e.semester, r.id
            """
        ),
        {"s": student_id},
    )
    granted += max(result.rowcount, 0)
    return granted
