"""Matching-Logik: welche Patienten würden welchem Studenten am meisten
helfen, ihre offenen Anforderungen aus dem Leistungskatalog zu erfüllen.

Basis ist classes.min_points / min_count vs. die Summe aus students_classes
über ALLE Semester (nicht pro Semester).

Zwei Bewertungen (scoring): "class" (v1/v2) zählt nur Klassen-Lücken;
"competency" (v3) addiert einen Bonus je noch fehlender Kompetenz, gewichtet
die Klassen-Beiträge mit der Passung von Schwierigkeit zum Fortschritt des
Studenten, berücksichtigt Setting-Filter, Minuten-Kapazität und bereits
bestehende Zuordnungen.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from .hungarian import solve_max

# Kennung von Score-Logik + Zuordnungsverfahren, damit Empfehlungen sich
# später zuordnen lassen. v1: Score je Klasse, greedy. v2: derselbe Score,
# Zuordnung per Hungarian-Algorithmus. v3: Kompetenz-Score (beide Verfahren).
ALGORITHM_VERSION = "class-match-v1"
HUNGARIAN_VERSION = "class-match-v2"
COMPETENCY_VERSION = "class-match-v3"
STRATEGIES = ("hungarian", "greedy")
SCORINGS = ("class", "competency")

# v3-Gewichte: Bonus je neu erreichbarer Kompetenz (in "Punkte"), und wie stark
# eine Abweichung der Fallschwierigkeit vom Zielwert den Beitrag mindert
# (je Schwierigkeitsstufe Abstand; Untergrenze 0.5).
COMPETENCY_BONUS = 2.0
DIFFICULTY_PENALTY = 0.25
MIN_DIFFICULTY_FIT = 0.5


@dataclass
class ClassDeficit:
    class_id: int
    class_name: str
    category: str
    min_points: float | None
    min_count: int | None
    achieved_points: float
    achieved_count: int
    deficit_points: float
    deficit_count: int


@dataclass
class PatientContribution:
    patient_id: int
    patient_name: str
    class_id: int
    avg_points: float
    case_count: int
    # Nur v3: mittlere Schwierigkeit (Fall, sonst Klasse; None = unbekannt)
    # und Summe der erwarteten Minuten (unbekannt zählt 0).
    avg_difficulty: float | None = None
    total_minutes: float = 0.0


@dataclass
class StudentContext:
    """Nur v3: Stand eines Studenten, der sich während des Matchings ändert."""

    level: float  # Fortschritt 0..1 (Soll-Erfüllung über alle Klassen)
    missing_competencies: set[int]
    minutes_used: float = 0.0


@dataclass
class MatchCatalog:
    """Nur v3: Kompetenz- und Klassenstammdaten für Score und Erklärung."""

    class_competencies: dict[int, list[int]]
    competency_codes: dict[int, str]
    class_labels: dict[int, tuple[str, str]]  # class_id -> (Klasse, Kategorie)


def find_missing_classes(student_id: int, db: Session) -> list[ClassDeficit]:
    """Alle Klassen, bei denen der Student sein Punkte- oder Anzahl-Soll,
    kumuliert über alle Semester, noch nicht erreicht hat. Klassen ohne
    definiertes Soll (min_points und min_count beide NULL) werden nie als
    fehlend gewertet, da es dafür schlicht keine Vorgabe gibt."""
    rows = (
        db.execute(
            text("""
            select
                cl.id as class_id,
                cl.name as class_name,
                c.name as category,
                cl.min_points,
                cl.min_count,
                coalesce(sum(sc.points), 0) as achieved_points,
                coalesce(sum(sc.count), 0) as achieved_count
            from classes as cl
            join categories as c on cl.category_id = c.id
            left join students_classes as sc
                on sc.class_id = cl.id and sc.student_id = :student_id
            group by cl.id
            """),
            {"student_id": student_id},
        )
        .mappings()
        .all()
    )

    deficits = []
    for r in rows:
        min_points = r["min_points"]
        min_count = r["min_count"]
        deficit_points = (
            max(0.0, float(min_points) - r["achieved_points"])
            if min_points is not None
            else 0.0
        )
        deficit_count = (
            max(0, int(min_count) - r["achieved_count"]) if min_count is not None else 0
        )

        if deficit_points > 0 or deficit_count > 0:
            deficits.append(
                ClassDeficit(
                    class_id=r["class_id"],
                    class_name=r["class_name"],
                    category=r["category"],
                    min_points=min_points,
                    min_count=min_count,
                    achieved_points=r["achieved_points"],
                    achieved_count=r["achieved_count"],
                    deficit_points=deficit_points,
                    deficit_count=deficit_count,
                )
            )
    return deficits


def get_patient_contributions(
    db: Session, setting: str | None = None
) -> list[PatientContribution]:
    """Was jeder Patient je Klasse an Punkten/Fällen beisteuern könnte:
    Durchschnitt aus (min_points+max_points)/2 je patient_cases-Zeile, Anzahl
    der Fälle, mittlere Schwierigkeit und Minuten, gruppiert nach Patient x
    Klasse. setting filtert auf Klassen dieses Settings (Klassen ohne Setting
    bleiben, sie sind nicht eingeschränkt)."""
    rows = db.execute(
        text("""
            select
                p.id as patient_id,
                coalesce(p.pseudonym, p.name) as patient_name,
                pc.class_id,
                avg((pc.min_points + pc.max_points) / 2.0) as avg_points,
                count(*) as case_count,
                avg(coalesce(pc.difficulty, cl.difficulty)) as avg_difficulty,
                sum(coalesce(pc.expected_dur_min, cl.expected_dur_min, 0)) as total_minutes
            from patient_cases as pc
            join patients as p on pc.patient_id = p.id
            join classes as cl on pc.class_id = cl.id
            where (:setting is null or cl.setting is null or cl.setting = :setting)
            group by p.id, pc.class_id
            """),
        {"setting": setting},
    ).mappings().all()
    return [
        PatientContribution(
            patient_id=r["patient_id"],
            patient_name=r["patient_name"],
            class_id=r["class_id"],
            avg_points=r["avg_points"] or 0.0,
            case_count=r["case_count"],
            avg_difficulty=r["avg_difficulty"],
            total_minutes=float(r["total_minutes"] or 0),
        )
        for r in rows
    ]


def difficulty_fit(difficulty: float | None, level: float) -> float:
    """Faktor 0.5..1: Zielschwierigkeit wächst mit dem Fortschritt linear von
    1 (leicht, Level 0) bis 3 (schwer, Level 1). Unbekannte Schwierigkeit
    wird weder belohnt noch bestraft."""
    if difficulty is None:
        return 1.0
    target = 1.0 + 2.0 * min(1.0, max(0.0, level))
    return max(MIN_DIFFICULTY_FIT, 1.0 - DIFFICULTY_PENALTY * abs(difficulty - target))


def score_patient_for_deficits(
    contributions: list[PatientContribution],
    deficits: list[ClassDeficit],
    context: StudentContext | None = None,
    catalog: MatchCatalog | None = None,
) -> tuple[float, list[dict]]:
    """Score = gedeckelte Punkte + gedeckelte Fallanzahl, die der Patient zu
    den offenen Klassen des Studenten beitragen könnte. Deckelung (min mit
    dem verbleibenden Defizit) verhindert, dass ein Patient nur wegen eines
    einzigen, stark überschüssigen Falls hoch bewertet wird - Patienten, die
    mehrere Lücken gleichzeitig schließen, werden dadurch bevorzugt.

    Mit context und catalog (v3): Klassen-Beitrag x Schwierigkeits-Passung,
    dazu COMPETENCY_BONUS je fehlender Kompetenz, die die Klasse übt (je
    Patient einmal), auch wenn das Klassen-Soll schon erfüllt ist."""
    deficit_by_class = {d.class_id: d for d in deficits}
    matched_classes = []
    score = 0.0
    granted: set[int] = set()

    for contrib in contributions:
        deficit = deficit_by_class.get(contrib.class_id)
        new_competencies: list[int] = []
        if context is not None and catalog is not None:
            new_competencies = [
                c
                for c in catalog.class_competencies.get(contrib.class_id, [])
                if c in context.missing_competencies and c not in granted
            ]
        if deficit is None and not new_competencies:
            continue

        covered_points = 0.0
        covered_count = 0
        if deficit is not None:
            if deficit.deficit_points > 0:
                covered_points = min(
                    contrib.avg_points * contrib.case_count, deficit.deficit_points
                )
            if deficit.deficit_count > 0:
                covered_count = min(contrib.case_count, deficit.deficit_count)

        if covered_points <= 0 and covered_count <= 0 and not new_competencies:
            continue

        base = covered_points + covered_count
        fit = 1.0
        if context is not None:
            fit = difficulty_fit(contrib.avg_difficulty, context.level)
        granted.update(new_competencies)
        score += base * fit + COMPETENCY_BONUS * len(new_competencies)

        if deficit is not None:
            name, category = deficit.class_name, deficit.category
        elif catalog is not None:
            name, category = catalog.class_labels.get(contrib.class_id, ("?", "?"))
        else:
            name, category = "?", "?"
        entry = {
            "class_id": contrib.class_id,
            "class_name": name,
            "category": category,
            "covered_points": round(covered_points, 2),
            "covered_count": covered_count,
            "available_cases": contrib.case_count,
            # Erklärung: wie groß die Lücke VOR diesem Patienten war.
            "deficit_points_before": round(deficit.deficit_points, 2) if deficit else 0.0,
            "deficit_count_before": deficit.deficit_count if deficit else 0,
        }
        if context is not None and catalog is not None:
            entry["difficulty"] = (
                round(contrib.avg_difficulty, 2) if contrib.avg_difficulty is not None else None
            )
            entry["difficulty_fit"] = round(fit, 2)
            entry["new_competencies"] = [
                {"id": c, "code": catalog.competency_codes.get(c, str(c))}
                for c in new_competencies
            ]
        matched_classes.append(entry)

    return score, matched_classes


def class_progress_levels(db: Session) -> dict[int, float]:
    """Je Student: erfüllter Anteil des Punkte-Solls über alle Klassen mit
    min_points (je Klasse bei 100 % gedeckelt), 0..1."""
    rows = db.execute(text("""
        select s.id as student_id, cl.min_points,
               coalesce(sum(sc.points), 0) as achieved
        from students as s
        cross join classes as cl
        left join students_classes as sc
            on sc.student_id = s.id and sc.class_id = cl.id
        where cl.min_points is not null and cl.min_points > 0
        group by s.id, cl.id
        """)).mappings().all()
    required: dict[int, float] = {}
    achieved: dict[int, float] = {}
    for r in rows:
        sid = r["student_id"]
        required[sid] = required.get(sid, 0.0) + float(r["min_points"])
        achieved[sid] = achieved.get(sid, 0.0) + min(float(r["achieved"]), float(r["min_points"]))
    levels = {sid: 0.0 for sid in db.execute(text("select id from students")).scalars()}
    for sid, total in required.items():
        levels[sid] = achieved[sid] / total if total else 0.0
    return levels


def _load_catalog(db: Session) -> MatchCatalog:
    class_competencies: dict[int, list[int]] = {}
    for r in db.execute(
        text("select class_id, competency_id from class_competencies order by class_id, competency_id")
    ):
        class_competencies.setdefault(r[0], []).append(r[1])
    codes = {r[0]: r[1] for r in db.execute(text("select id, code from competencies"))}
    labels = {
        r[0]: (r[1], r[2])
        for r in db.execute(
            text(
                "select cl.id, cl.name, c.name from classes as cl "
                "join categories as c on cl.category_id = c.id"
            )
        )
    }
    return MatchCatalog(class_competencies, codes, labels)


def _load_contexts(db: Session, student_ids: list[int]) -> dict[int, StudentContext]:
    levels = class_progress_levels(db)
    missing: dict[int, set[int]] = {sid: set() for sid in student_ids}
    rows = db.execute(text("""
        select s.id, cc.competency_id
        from students as s
        cross join (select distinct competency_id from class_competencies) as cc
        where not exists (
            select 1 from student_competencies as sc
            where sc.student_id = s.id and sc.competency_id = cc.competency_id
        )
        """))
    for sid, comp in rows:
        if sid in missing:
            missing[sid].add(comp)
    return {
        sid: StudentContext(level=levels.get(sid, 0.0), missing_competencies=missing[sid])
        for sid in student_ids
    }


@dataclass
class MatchInputs:
    deficits: dict[int, list[ClassDeficit]]
    contributions: dict[int, list[PatientContribution]]
    patient_names: dict[int, str]
    assigned_count: dict[int, int]
    minutes: dict[int, float]
    contexts: dict[int, StudentContext] | None = None  # None = scoring "class"
    catalog: MatchCatalog | None = None
    max_minutes: float | None = None
    excluded_assigned: int = 0

    def eligible(self, student_id: int, max_per_student: int | None) -> bool:
        if max_per_student is not None and self.assigned_count[student_id] >= max_per_student:
            return False
        if self.max_minutes is not None and self.contexts is not None:
            if self.contexts[student_id].minutes_used >= self.max_minutes:
                return False
        if self.deficits[student_id]:
            return True
        return bool(self.contexts and self.contexts[student_id].missing_competencies)

    def pair_score(self, student_id: int, patient_id: int) -> tuple[float, list[dict]]:
        ctx = self.contexts[student_id] if self.contexts is not None else None
        if (
            ctx is not None
            and self.max_minutes is not None
            and ctx.minutes_used + self.minutes[patient_id] > self.max_minutes
        ):
            return 0.0, []
        return score_patient_for_deficits(
            self.contributions[patient_id], self.deficits[student_id], ctx, self.catalog
        )

    def apply(self, student_id: int, patient_id: int, matched: list[dict]) -> None:
        """Bucht die Zuordnung: Lücken, Kompetenzen, Minuten, Anzahl."""
        self.deficits[student_id] = _reduce_deficits(self.deficits[student_id], matched)
        self.assigned_count[student_id] += 1
        if self.contexts is not None:
            ctx = self.contexts[student_id]
            ctx.minutes_used += self.minutes[patient_id]
            for m in matched:
                for comp in m.get("new_competencies", []):
                    ctx.missing_competencies.discard(comp["id"])


def _load_matching_inputs(
    db: Session,
    scoring: str = "class",
    setting: str | None = None,
    max_minutes: float | None = None,
    respect_existing: bool = True,
    student_ids: list[int] | None = None,
) -> MatchInputs:
    all_students = db.execute(text("select id from students order by id")).scalars().all()
    ids = all_students if student_ids is None else [s for s in all_students if s in student_ids]
    contributions: dict[int, list[PatientContribution]] = {}
    names: dict[int, str] = {}
    for c in get_patient_contributions(db, setting):
        contributions.setdefault(c.patient_id, []).append(c)
        names[c.patient_id] = c.patient_name
    inputs = MatchInputs(
        deficits={sid: find_missing_classes(sid, db) for sid in ids},
        contributions=contributions,
        patient_names=names,
        assigned_count={sid: 0 for sid in ids},
        minutes={pid: sum(c.total_minutes for c in cs) for pid, cs in contributions.items()},
        max_minutes=max_minutes,
    )
    if scoring == "competency":
        inputs.contexts = _load_contexts(db, ids)
        inputs.catalog = _load_catalog(db)
        if respect_existing:
            _book_existing_assignments(db, inputs)
    return inputs


def _book_existing_assignments(db: Session, inputs: MatchInputs) -> None:
    """Bereits zugeordnete Patienten stehen nicht mehr zur Verfügung; ihr
    Beitrag mindert die Lücken des Studenten und zählt für seine Kapazität."""
    rows = db.execute(text("select patient_id, student_id from patient_assignments")).all()
    for patient_id, student_id in rows:
        if patient_id not in inputs.contributions:
            continue
        if student_id in inputs.deficits:
            _, matched = inputs.pair_score(student_id, patient_id)
            inputs.apply(student_id, patient_id, matched)
        del inputs.contributions[patient_id]
        inputs.excluded_assigned += 1


def rank_patients_for_student(
    student_id: int,
    db: Session,
    limit: int = 5,
    scoring: str = "class",
    setting: str | None = None,
) -> list[dict]:
    """Für einen Studenten: Patienten sortiert nach Nutzen für die offenen
    Anforderungen. Genau das `suggest_patient_assignment` aus dem Outline.
    Nicht-exklusiv; mit scoring=competency (v3) fehlen Patienten, die schon
    einem ANDEREN Studenten zugeordnet sind."""
    if scoring == "competency":
        return _rank_v3(student_id, db, limit, setting)
    deficits = find_missing_classes(student_id, db)
    if not deficits:
        return []

    all_contributions = get_patient_contributions(db, setting)
    by_patient: dict[int, list[PatientContribution]] = {}
    names: dict[int, str] = {}
    for c in all_contributions:
        by_patient.setdefault(c.patient_id, []).append(c)
        names[c.patient_id] = c.patient_name

    results = []
    for patient_id, contributions in by_patient.items():
        score, matched_classes = score_patient_for_deficits(contributions, deficits)
        if score <= 0:
            continue
        results.append(
            {
                "patient_id": patient_id,
                "patient_name": names[patient_id],
                "score": round(score, 2),
                "algorithm_version": ALGORITHM_VERSION,
                "matched_classes": matched_classes,
            }
        )

    results.sort(key=lambda r: r["score"], reverse=True)
    return results[:limit]


def _rank_v3(student_id: int, db: Session, limit: int, setting: str | None) -> list[dict]:
    inputs = _load_matching_inputs(
        db, "competency", setting, respect_existing=False, student_ids=[student_id]
    )
    if student_id not in inputs.deficits:
        return []
    taken = {
        pid: sid
        for pid, sid in db.execute(text("select patient_id, student_id from patient_assignments"))
    }
    results = []
    for pid in inputs.contributions:
        if taken.get(pid, student_id) != student_id:
            continue
        score, matched = inputs.pair_score(student_id, pid)
        if score <= 0:
            continue
        results.append(
            {
                "patient_id": pid,
                "patient_name": inputs.patient_names[pid],
                "score": round(score, 2),
                "algorithm_version": COMPETENCY_VERSION,
                "already_assigned": pid in taken,
                "estimated_minutes": inputs.minutes[pid],
                "matched_classes": matched,
            }
        )
    results.sort(key=lambda r: (-r["score"], r["patient_id"]))
    return results[:limit]


def suggest_global_matching(
    db: Session,
    strategy: str = "hungarian",
    max_per_student: int | None = None,
    scoring: str = "class",
    setting: str | None = None,
    max_minutes_per_student: float | None = None,
    respect_existing: bool = True,
) -> dict:
    """Gesamtzuordnung aller Patienten zu Studenten.

    strategy "hungarian" (Standard): rundenweise optimal, siehe
    suggest_global_matching_hungarian. strategy "greedy": das frühere
    Verfahren, nur noch zum Vergleich. scoring "competency" (v3) siehe
    Modul-Doku; setting, max_minutes_per_student und respect_existing wirken
    nur dort (setting auch bei "class")."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unbekannte strategy: {strategy}")
    if scoring not in SCORINGS:
        raise ValueError(f"Unbekanntes scoring: {scoring}")
    inputs = _load_matching_inputs(
        db,
        scoring,
        setting,
        max_minutes_per_student if scoring == "competency" else None,
        respect_existing,
    )
    if strategy == "greedy":
        result = _run_greedy(inputs, max_per_student, scoring)
    else:
        result = _run_hungarian(inputs, max_per_student, scoring)
    result["parameters"] = {
        "scoring": scoring,
        "setting": setting,
        "max_per_student": max_per_student,
        "max_minutes_per_student": inputs.max_minutes,
        "respect_existing": respect_existing if scoring == "competency" else None,
    }
    if scoring == "competency":
        result["excluded_assigned_patients"] = inputs.excluded_assigned
    return result


def _reduce_deficits(deficits: list[ClassDeficit], matched_classes: list[dict]):
    """Zieht ab, was der zugewiesene Patient abdeckt; erledigte Lücken fallen weg."""
    by_class = {d.class_id: d for d in deficits}
    for m in matched_classes:
        d = by_class.get(m["class_id"])
        if d:
            d.deficit_points = max(0.0, d.deficit_points - m["covered_points"])
            d.deficit_count = max(0, d.deficit_count - m["covered_count"])
    return [d for d in deficits if d.deficit_points > 0 or d.deficit_count > 0]


def _assignment_entry(
    inputs: MatchInputs, sid: int, pid: int, score: float, matched: list[dict],
    version: str, extra: dict,
) -> dict:
    entry = {
        "student_id": sid,
        "patient_id": pid,
        "patient_name": inputs.patient_names[pid],
        "score": round(score, 2),
        "algorithm_version": version,
        **extra,
        "matched_classes": matched,
    }
    if inputs.contexts is not None:
        entry["estimated_minutes"] = inputs.minutes[pid]
    return entry


def _result(inputs: MatchInputs, assignments: list[dict], unassigned, version: str, strategy: str):
    return {
        "algorithm_version": version,
        "strategy": strategy,
        "total_score": round(sum(a["score"] for a in assignments), 2),
        "assignments": assignments,
        "unmatched_patients": [
            {"patient_id": pid, "patient_name": inputs.patient_names[pid]}
            for pid in sorted(unassigned)
        ],
    }


def _run_hungarian(inputs: MatchInputs, max_per_student: int | None, scoring: str) -> dict:
    """Optimale Zuordnung per Hungarian-Algorithmus, rundenweise.

    Jede Runde: Matrix Student x freier Patient (Score aus
    score_patient_for_deficits), maximale Summe über alle Paare - anders als
    Greedy, das sich am besten Einzelpaar verbaut. Da es mehr Patienten als
    Studierende geben kann, läuft danach eine weitere Runde mit den
    reduzierten Defiziten und den übrigen Patienten, bis kein Paar mehr einen
    positiven Score hat. max_per_student begrenzt Zuweisungen je Student über
    alle Runden (None = unbegrenzt); die Runde steht als "round" dabei.

    Grenze: jede Runde ist optimal, die Abfolge der Runden nicht zwingend."""
    version = COMPETENCY_VERSION if scoring == "competency" else HUNGARIAN_VERSION
    unassigned = set(inputs.contributions)
    assignments: list[dict] = []
    round_no = 0

    while unassigned:
        students = [s for s in inputs.deficits if inputs.eligible(s, max_per_student)]
        patients = sorted(unassigned)
        if not students or not patients:
            break
        matrix, details = [], {}
        for r, sid in enumerate(students):
            row = []
            for c, pid in enumerate(patients):
                score, matched = inputs.pair_score(sid, pid)
                row.append(score)
                details[(r, c)] = matched
            matrix.append(row)
        pairs = solve_max(matrix)
        if not pairs:
            break
        round_no += 1
        for r, c in pairs:
            sid, pid, matched = students[r], patients[c], details[(r, c)]
            assignments.append(
                _assignment_entry(
                    inputs, sid, pid, matrix[r][c], matched, version, {"round": round_no}
                )
            )
            unassigned.discard(pid)
            inputs.apply(sid, pid, matched)

    return _result(inputs, assignments, unassigned, version, "hungarian")


def _run_greedy(inputs: MatchInputs, max_per_student: int | None, scoring: str) -> dict:
    """Früheres Verfahren (greedy, nicht global optimal): in jedem Schritt wird
    das aktuell beste (Student, Patient)-Paar zugewiesen; danach werden die
    Defizite des Studenten um das reduziert, was der Patient abdeckt, und der
    Patient steht nicht mehr zur Verfügung."""
    version = COMPETENCY_VERSION if scoring == "competency" else ALGORITHM_VERSION
    unassigned = set(inputs.contributions)
    assignments: list[dict] = []

    while unassigned:
        best = None  # (score, student_id, patient_id, matched_classes)
        for sid in inputs.deficits:
            if not inputs.eligible(sid, max_per_student):
                continue
            for pid in unassigned:
                score, matched = inputs.pair_score(sid, pid)
                if score <= 0:
                    continue
                if best is None or score > best[0]:
                    best = (score, sid, pid, matched)

        if best is None:
            break  # keine verbleibende Zuordnung bringt noch Nutzen

        score, sid, pid, matched = best
        assignments.append(_assignment_entry(inputs, sid, pid, score, matched, version, {}))
        unassigned.remove(pid)
        inputs.apply(sid, pid, matched)

    return _result(inputs, assignments, unassigned, version, "greedy")


# Frühere Namen, damit Aufrufer (und Tests) nicht brechen.
def suggest_global_matching_hungarian(db: Session, max_per_student: int | None = None) -> dict:
    return suggest_global_matching(db, "hungarian", max_per_student)


def suggest_global_matching_greedy(db: Session, max_per_student: int | None = None) -> dict:
    return suggest_global_matching(db, "greedy", max_per_student)
