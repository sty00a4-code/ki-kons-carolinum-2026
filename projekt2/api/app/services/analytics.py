"""Auswertungen auf dem Kompetenzmodell: Katalog, Längsschnitt, Lücken,
Lernempfehlungen und Kohortenübersicht. Reine Lese-Logik, regelbasiert und
deterministisch (keine KI); das Ergebnis ist Eingabe für die KI-Analyse und
für die Oberfläche.

Fortschritt = Punkte-Soll-Erfüllung, je Kategorie bei 100 % gedeckelt, damit
Überschuss in einer Kategorie Lücken in einer anderen nicht verdeckt.
"""

from statistics import mean, median

from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import config
from ..semester import next_semester, semester_index
from . import assignment_service

# Abweichung der Ist- von der Soll-Kurve (Anteil des Solls), ab der ein
# Student als vor/hinter dem Plan gilt.
PACE_TOLERANCE = 0.10


# --- Kompetenzmodell -------------------------------------------------------------------


def competency_model(db: Session) -> dict:
    """Katalog als Baum: Kategorie -> Kompetenz -> Klassen, die sie üben.
    Kompetenzen ohne Kategorie und Klassen ohne Kompetenz stehen gesondert,
    damit Lücken im Katalog selbst sichtbar sind."""
    categories = {
        r["id"]: {"id": r["id"], "name": r["name"], "min_points": r["min_points"], "competencies": []}
        for r in db.execute(text("select id, name, min_points from categories order by id")).mappings()
    }
    classes = {
        r["id"]: dict(r)
        for r in db.execute(
            text(
                """
                select cl.id, cl.name, cl.category_id, cl.min_count, cl.min_points,
                       cl.difficulty, cl.expected_dur_min, cl.setting,
                       (select count(*) from assessment_criteria ac where ac.class_id = cl.id)
                           as criteria_count
                from classes as cl order by cl.id
                """
            )
        ).mappings()
    }
    classes_of: dict[int, list[int]] = {}
    for r in db.execute(text("select class_id, competency_id from class_competencies order by class_id")):
        classes_of.setdefault(r[1], []).append(r[0])

    uncategorized = []
    for r in db.execute(
        text("select id, code, name, descr, category_id from competencies order by code")
    ).mappings():
        item = {
            "id": r["id"],
            "code": r["code"],
            "name": r["name"],
            "descr": r["descr"],
            "classes": [classes[c] for c in classes_of.get(r["id"], []) if c in classes],
        }
        target = categories.get(r["category_id"])
        (target["competencies"] if target else uncategorized).append(item)

    all_competency_classes = {c for cs in classes_of.values() for c in cs}
    return {
        "categories": list(categories.values()),
        "competencies_without_category": uncategorized,
        "classes_without_competency": [
            {"id": c["id"], "name": c["name"]}
            for c in classes.values()
            if c["id"] not in all_competency_classes
        ],
        "competencies_without_class": [
            r[0]
            for r in db.execute(text("select id from competencies order by id"))
            if r[0] not in classes_of
        ],
    }


# --- Fortschritt, gemeinsam für Längsschnitt/Lücken/Kohorte ------------------------------


def _category_requirements(db: Session) -> dict[int, dict]:
    """Soll je Kategorie: categories.min_points, sonst Summe der Klassen-Soll."""
    rows = db.execute(
        text(
            """
            select c.id, c.name, c.min_points,
                   coalesce((select sum(cl.min_points) from classes cl
                             where cl.category_id = c.id), 0) as class_points
            from categories as c order by c.id
            """
        )
    ).mappings()
    result = {}
    for r in rows:
        required = r["min_points"] if r["min_points"] is not None else r["class_points"]
        result[r["id"]] = {"id": r["id"], "name": r["name"], "required": float(required or 0)}
    return result


def _points_by_student_category(db: Session) -> dict[tuple[int, int], float]:
    """(Student, Kategorie) -> Punkte aus Klassen plus direkt gutgeschriebene."""
    totals: dict[tuple[int, int], float] = {}
    for sid, cid, pts in db.execute(
        text(
            """
            select sc.student_id, cl.category_id, coalesce(sum(sc.points), 0)
            from students_classes sc join classes cl on sc.class_id = cl.id
            group by sc.student_id, cl.category_id
            """
        )
    ):
        totals[(sid, cid)] = totals.get((sid, cid), 0.0) + float(pts)
    for sid, cid, pts in db.execute(
        text(
            "select student_id, category_id, coalesce(sum(points), 0) "
            "from students_categories group by student_id, category_id"
        )
    ):
        totals[(sid, cid)] = totals.get((sid, cid), 0.0) + float(pts)
    return totals


def _student_progress(
    requirements: dict[int, dict], points: dict[tuple[int, int], float], student_id: int
) -> tuple[list[dict], float | None]:
    """Je Kategorie mit Soll: erreicht, Fortschritt (0..1, gedeckelt); dazu der
    Gesamtfortschritt (gedeckelte Punkte / Soll) oder None ohne jedes Soll."""
    rows, capped_sum, required_sum = [], 0.0, 0.0
    for cat in requirements.values():
        if cat["required"] <= 0:
            continue
        achieved = points.get((student_id, cat["id"]), 0.0)
        capped = min(achieved, cat["required"])
        capped_sum += capped
        required_sum += cat["required"]
        rows.append(
            {
                "category_id": cat["id"],
                "category": cat["name"],
                "required": cat["required"],
                "achieved": round(achieved, 2),
                "progress": round(capped / cat["required"], 4),
            }
        )
    return rows, (capped_sum / required_sum if required_sum else None)


# --- Längsschnitt -------------------------------------------------------------------------


def competency_timeline(db: Session, student_id: int) -> dict:
    """Verlauf je Semester vom ersten Aktivitätssemester bis zum letzten (ohne
    Lücken): Punkte, kumuliert, Soll-Kurve und erworbene Kompetenzen.

    Soll-Kurve (Annahme, per PROJEKT2_TARGET_SEMESTERS einstellbar): das
    Gesamtsoll wird linear über target_semesters Semester ab dem ersten
    Aktivitätssemester verteilt. Verglichen werden die ANGERECHNETEN Punkte
    (je Kategorie auf das Soll gedeckelt, credited_points), sonst würde
    Überschuss in einer Kategorie Rückstand in einer anderen verdecken.
    Trend: Abweichung im letzten Semester in Anteilen des Gesamtsolls
    (PACE_TOLERANCE)."""
    requirements = _category_requirements(db)
    per_cell: dict[tuple[str, int], float] = {}  # (Semester, Kategorie) -> Punkte
    for sem, cid, pts in db.execute(
        text(
            """
            select sc.semester, cl.category_id, coalesce(sum(sc.points), 0)
            from students_classes sc join classes cl on sc.class_id = cl.id
            where sc.student_id = :s and sc.semester is not null
            group by sc.semester, cl.category_id
            """
        ),
        {"s": student_id},
    ):
        per_cell[(sem, cid)] = per_cell.get((sem, cid), 0.0) + float(pts)
    for sem, cid, pts in db.execute(
        text(
            "select semester, category_id, coalesce(sum(points), 0) from students_categories "
            "where student_id = :s and semester is not null group by semester, category_id"
        ),
        {"s": student_id},
    ):
        per_cell[(sem, cid)] = per_cell.get((sem, cid), 0.0) + float(pts)

    gained: dict[str, list[dict]] = {}
    for r in db.execute(
        text(
            """
            select sc.semester_achieved as semester, comp.id, comp.code, comp.name,
                   sc.evidence_type
            from student_competencies sc join competencies comp on sc.competency_id = comp.id
            where sc.student_id = :s and sc.semester_achieved is not null
            order by comp.code
            """
        ),
        {"s": student_id},
    ).mappings():
        gained.setdefault(r["semester"], []).append(
            {k: r[k] for k in ("id", "code", "name", "evidence_type")}
        )

    total_competencies = db.execute(text("select count(*) from competencies")).scalar() or 0
    required_total = sum(c["required"] for c in requirements.values())
    target = config.target_semesters()

    active = sorted({s for s, _ in per_cell} | set(gained), key=semester_index)
    result = {
        "student_id": student_id,
        "required_points": required_total,
        "total_competencies": total_competencies,
        "target_semesters": target,
        "semesters": [],
        "trend": None,
    }
    if not active:
        return result

    semester = active[0]
    cumulative_by_category: dict[int, float] = {}
    cumulative_comps, index, raw_total = 0, 0, 0.0
    while semester_index(semester) <= semester_index(active[-1]):
        index += 1
        points = 0.0
        for (sem, cid), pts in per_cell.items():
            if sem == semester:
                points += pts
                cumulative_by_category[cid] = cumulative_by_category.get(cid, 0.0) + pts
        raw_total += points
        credited = sum(
            min(total, requirements[cid]["required"])
            for cid, total in cumulative_by_category.items()
            if cid in requirements
        )
        new = gained.get(semester, [])
        cumulative_comps += len(new)
        expected = required_total * min(1.0, index / target)
        result["semesters"].append(
            {
                "semester": semester,
                "semester_number": index,
                "points": round(points, 2),
                "cumulative_points": round(raw_total, 2),
                "credited_points": round(credited, 2),
                "expected_cumulative_points": round(expected, 2),
                "deviation_points": round(credited - expected, 2),
                "competencies_gained": new,
                "cumulative_competencies": cumulative_comps,
            }
        )
        semester = next_semester(semester)

    last = result["semesters"][-1]
    deviation = (last["deviation_points"] / required_total) if required_total else 0.0
    result["trend"] = {
        "status": (
            "ahead" if deviation > PACE_TOLERANCE
            else "behind" if deviation < -PACE_TOLERANCE
            else "on_track"
        ),
        "deviation_share": round(deviation, 4),
        "tolerance": PACE_TOLERANCE,
    }
    return result


# --- Lücken -------------------------------------------------------------------------------


def gap_analysis(db: Session, student_id: int) -> dict:
    """Offene Anforderungen (Klassen), fehlende Kompetenzen und Ungleichgewicht
    zwischen Kategorien. Ungleichgewicht: Fortschritt der Kategorie weicht um
    mindestens PROJEKT2_IMBALANCE_THRESHOLD (Anteil) vom Gesamtfortschritt ab;
    "under" = hinterher, "over" = deutlich voraus."""
    requirements = _category_requirements(db)
    points = _points_by_student_category(db)
    categories, overall = _student_progress(requirements, points, student_id)
    threshold = config.imbalance_threshold()

    imbalance = []
    if overall is not None:
        for cat in categories:
            deviation = cat["progress"] - overall
            if abs(deviation) >= threshold:
                imbalance.append(
                    {
                        "category_id": cat["category_id"],
                        "category": cat["category"],
                        "progress": cat["progress"],
                        "overall_progress": round(overall, 4),
                        "deviation": round(deviation, 4),
                        "direction": "under" if deviation < 0 else "over",
                    }
                )
        imbalance.sort(key=lambda i: i["deviation"])

    classes = []
    for d in assignment_service.find_missing_classes(student_id, db):
        shares = []
        if d.min_points:
            shares.append(d.deficit_points / float(d.min_points))
        if d.min_count:
            shares.append(d.deficit_count / int(d.min_count))
        classes.append(
            {
                "class_id": d.class_id,
                "class": d.class_name,
                "category": d.category,
                "min_points": d.min_points,
                "achieved_points": round(d.achieved_points, 2),
                "deficit_points": round(d.deficit_points, 2),
                "min_count": d.min_count,
                "achieved_count": d.achieved_count,
                "deficit_count": d.deficit_count,
                "deficit_share": round(max(shares) if shares else 0.0, 4),
            }
        )
    classes.sort(key=lambda c: (-c["deficit_share"], c["class_id"]))

    missing = []
    for r in db.execute(
        text(
            """
            select comp.id, comp.code, comp.name,
                   group_concat(cc.class_id) as class_ids
            from competencies as comp
            left join class_competencies as cc on cc.competency_id = comp.id
            where not exists (
                select 1 from student_competencies sc
                where sc.student_id = :s and sc.competency_id = comp.id
            )
            group by comp.id order by comp.code
            """
        ),
        {"s": student_id},
    ).mappings():
        ids = [int(x) for x in r["class_ids"].split(",")] if r["class_ids"] else []
        missing.append(
            {"id": r["id"], "code": r["code"], "name": r["name"], "practiced_in_class_ids": ids}
        )

    total_competencies = db.execute(text("select count(*) from competencies")).scalar() or 0
    return {
        "student_id": student_id,
        "overall_progress": round(overall, 4) if overall is not None else None,
        "imbalance_threshold": threshold,
        "categories": categories,
        "imbalance": imbalance,
        "open_classes": classes,
        "missing_competencies": missing,
        "competencies_achieved": total_competencies - len(missing),
        "competencies_total": total_competencies,
    }


# --- Lernempfehlungen ---------------------------------------------------------------------

# Priorität 1 = zuerst ansprechen.
_MAX_REASONS = 3


def recommendations(db: Session, student_id: int, limit: int = 10) -> dict:
    """Regelbasierte Hinweise für Lehrende, nach Priorität sortiert. Jeder
    Eintrag nennt Typ, Priorität, einen Satz Klartext und die Belege (Zahlen),
    aus denen er folgt - nachvollziehbar statt Black Box.

    Regeln: pace (hinter der Soll-Kurve), imbalance (Kategorie hinter dem
    Gesamtfortschritt), class_gap (größte offene Klassen, mit Patientenvorschlägen
    aus dem Matching), competency_gap (nie nachgewiesene Kompetenz)."""
    gaps = gap_analysis(db, student_id)
    timeline = competency_timeline(db, student_id)
    items: list[dict] = []

    trend = timeline["trend"]
    if trend and trend["status"] == "behind":
        items.append(
            {
                "type": "pace",
                "priority": 1,
                "message": (
                    "Liegt hinter der Soll-Kurve: "
                    f"{abs(trend['deviation_share']) * 100:.0f} % des Gesamtsolls fehlen "
                    "gegenüber dem Plan."
                ),
                "evidence": {
                    "deviation_share": trend["deviation_share"],
                    "last_semester": timeline["semesters"][-1]["semester"],
                },
            }
        )

    for entry in gaps["imbalance"]:
        if entry["direction"] != "under":
            continue
        items.append(
            {
                "type": "imbalance",
                "priority": 2,
                "message": (
                    f"Kategorie {entry['category']} liegt mit {entry['progress'] * 100:.0f} % "
                    f"deutlich unter dem Gesamtfortschritt ({entry['overall_progress'] * 100:.0f} %)."
                ),
                "evidence": entry,
            }
        )

    open_classes = gaps["open_classes"][:_MAX_REASONS]
    if open_classes:
        suggestions = assignment_service.rank_patients_for_student(
            student_id, db, limit=3, scoring="competency"
        )
    else:
        suggestions = []
    for c in open_classes:
        items.append(
            {
                "type": "class_gap",
                "priority": 2 if c["deficit_share"] >= 0.5 else 3,
                "message": (
                    f"Klasse {c['class']} ({c['category']}): "
                    f"{c['deficit_share'] * 100:.0f} % des Solls offen."
                ),
                "evidence": c,
                "suggested_patients": [
                    {"patient_id": s["patient_id"], "patient_name": s["patient_name"], "score": s["score"]}
                    for s in suggestions
                    if any(m["class_id"] == c["class_id"] for m in s["matched_classes"])
                ],
            }
        )

    reachable = [m for m in gaps["missing_competencies"] if m["practiced_in_class_ids"]]
    for m in reachable[:_MAX_REASONS]:
        items.append(
            {
                "type": "competency_gap",
                "priority": 3,
                "message": f"Kompetenz {m['code']} ({m['name']}) ist noch nicht nachgewiesen.",
                "evidence": m,
            }
        )
    unreachable = [m for m in gaps["missing_competencies"] if not m["practiced_in_class_ids"]]
    if unreachable:
        items.append(
            {
                "type": "catalog_gap",
                "priority": 3,
                "message": (
                    f"{len(unreachable)} fehlende Kompetenz(en) werden von keiner Klasse geübt "
                    "(Katalog prüfen, z. B. nur per OSCE oder manuell nachweisbar)."
                ),
                "evidence": {"competency_codes": [m["code"] for m in unreachable]},
            }
        )

    items.sort(key=lambda i: i["priority"])
    return {
        "student_id": student_id,
        "recommendations": items[:limit],
        "basis": {
            "overall_progress": gaps["overall_progress"],
            "trend": trend["status"] if trend else None,
        },
    }


# --- Kohorte ------------------------------------------------------------------------------

_BUCKETS = (("0-25", 0.0, 0.25), ("25-50", 0.25, 0.5), ("50-75", 0.5, 0.75), ("75-100", 0.75, 1.01))


def cohort_overview(db: Session, min_group_size: int | None = None) -> dict:
    """Aggregierte Übersicht je Kohorte (= Immatrikulationssemester). Gruppen
    unter der Mindestgröße werden nicht einzeln ausgewiesen (siehe unten),
    damit sich keine Einzelperson ableiten lässt. Die Mindestgröße
    (PROJEKT2_MIN_COHORT_SIZE) kann per Parameter nur erhöht werden."""
    floor = config.min_cohort_size()
    minimum = max(floor, min_group_size or 0)
    requirements = _category_requirements(db)
    points = _points_by_student_category(db)
    classes = db.execute(text("select id, name from classes order by id")).mappings().all()

    students = db.execute(
        text("select id, enrollment_semester from students order by id")
    ).mappings().all()
    groups: dict[str | None, list[int]] = {}
    for s in students:
        groups.setdefault(s["enrollment_semester"], []).append(s["id"])

    achieved = {}
    for sid, cid, pts in db.execute(
        text(
            "select student_id, class_id, coalesce(sum(points),0) "
            "from students_classes group by student_id, class_id"
        )
    ):
        achieved[(sid, cid)] = float(pts)
    counts = {}
    for sid, cid, cnt in db.execute(
        text(
            "select student_id, class_id, coalesce(sum(count),0) "
            "from students_classes group by student_id, class_id"
        )
    ):
        counts[(sid, cid)] = int(cnt)
    class_rules = {
        r["id"]: (r["min_points"], r["min_count"])
        for r in db.execute(text("select id, min_points, min_count from classes")).mappings()
    }
    competency_counts = {
        r[0]: r[1]
        for r in db.execute(
            text("select student_id, count(*) from student_competencies group by student_id")
        )
    }
    total_competencies = db.execute(text("select count(*) from competencies")).scalar() or 0

    def stats(ids: list[int]) -> dict:
        progress = []
        by_category: dict[int, list[float]] = {}
        for sid in ids:
            cats, overall = _student_progress(requirements, points, sid)
            if overall is not None:
                progress.append(overall)
            for c in cats:
                by_category.setdefault(c["category_id"], []).append(c["progress"])
        open_share = []
        for cl in classes:
            min_points, min_count = class_rules[cl["id"]]
            if min_points is None and min_count is None:
                continue
            open_n = sum(
                1
                for sid in ids
                if (min_points is not None and achieved.get((sid, cl["id"]), 0.0) < float(min_points))
                or (min_count is not None and counts.get((sid, cl["id"]), 0) < int(min_count))
            )
            open_share.append(
                {"class_id": cl["id"], "class": cl["name"], "open_share": round(open_n / len(ids), 4)}
            )
        open_share.sort(key=lambda c: (-c["open_share"], c["class_id"]))
        comps = [competency_counts.get(sid, 0) for sid in ids]
        return {
            "students": len(ids),
            "progress": (
                {
                    "mean": round(mean(progress), 4),
                    "median": round(median(progress), 4),
                    "min": round(min(progress), 4),
                    "max": round(max(progress), 4),
                    "distribution": [
                        {"bucket": label, "students": sum(1 for p in progress if lo <= p < hi)}
                        for label, lo, hi in _BUCKETS
                    ],
                }
                if progress
                else None
            ),
            "category_progress_mean": [
                {
                    "category_id": cid,
                    "category": requirements[cid]["name"],
                    "mean_progress": round(mean(values), 4),
                }
                for cid, values in sorted(by_category.items())
            ],
            "most_open_classes": open_share[:5],
            "competencies": {
                "total": total_competencies,
                "mean_achieved": round(mean(comps), 2) if comps else 0,
            },
        }

    # Kleine Kohorten werden zu "sonstige" zusammengefasst. Wäre auch diese
    # Gruppe zu klein, entfällt zusätzlich die Gesamtzeile: Gesamt minus
    # ausgewiesene Kohorten würde sonst die kleine Gruppe verraten.
    cohorts, small = [], []
    for semester in sorted(groups, key=lambda s: (s is None, semester_index(s) if s else 0)):
        ids = groups[semester]
        if len(ids) >= minimum:
            cohorts.append({"cohort": semester, "suppressed": False, **stats(ids)})
        else:
            small.extend(ids)
    overall_ok = True
    if small:
        if len(small) >= minimum:
            cohorts.append({"cohort": "sonstige", "suppressed": False, **stats(small)})
        else:
            cohorts.append({"cohort": "sonstige", "suppressed": True, "students": None})
            overall_ok = False

    everyone = [s["id"] for s in students]
    return {
        "min_group_size": minimum,
        "overall": (
            {"suppressed": False, **stats(everyone)}
            if overall_ok and len(everyone) >= minimum
            else {"suppressed": True, "students": None}
        ),
        "cohorts": cohorts,
    }
