"""Tests für Kompetenzmodell, Längsschnitt, Lücken, Empfehlungen, Kohorten,
Matching v3 und den Vorschlags-Ablauf."""

import pytest

from app.services.assignment_service import difficulty_fit
from tests.test_p0 import _competency
from tests.test_v1 import V1, _secured


def _link_competency(client, class_id=0, code="K-1"):
    comp = _competency(client, code)
    response = client.put(
        f"{V1}/classes/{class_id}/competencies", json={"competency_ids": [comp["id"]]}
    )
    assert response.status_code == 200, response.json()
    return comp


def _sql(db_session, statement, **params):
    from sqlalchemy import text

    db_session.execute(text(statement), params)
    db_session.commit()


# --- Kompetenzmodell ---------------------------------------------------------------------


def test_competency_model_is_a_tree_and_shows_catalog_gaps(client):
    comp = _link_competency(client)
    orphan = _competency(client, "K-ORPHAN", category_id=1)
    model = client.get(f"{V1}/competency-model").json()

    assert [c["id"] for c in model["categories"]][:2] == [0, 1]
    # K-1 hat keine Kategorie, steht aber mit seiner Klasse im Modell.
    loose = {c["code"]: c for c in model["competencies_without_category"]}
    assert [cl["id"] for cl in loose["K-1"]["classes"]] == [0]
    assert loose["K-1"]["classes"][0]["min_points"] == 24
    # K-ORPHAN: in Kategorie 1, aber von keiner Klasse geübt.
    category_one = next(c for c in model["categories"] if c["id"] == 1)
    assert [c["code"] for c in category_one["competencies"]] == ["K-ORPHAN"]
    assert model["competencies_without_class"] == [orphan["id"]]
    assert 0 not in [c["id"] for c in model["classes_without_competency"]]
    assert comp["id"] not in model["competencies_without_class"]


def test_competency_model_needs_login(client, db_session, monkeypatch):
    _secured(client, db_session, monkeypatch)
    assert client.get(f"{V1}/competency-model").status_code == 401


# --- Längsschnitt ------------------------------------------------------------------------


def test_timeline_fills_semester_gaps_and_credits_capped_points(client, db_session):
    _sql(db_session, "delete from students_classes where student_id = 4")
    _sql(db_session, "delete from students_categories where student_id = 4")
    _sql(
        db_session,
        "insert into students_classes (student_id, class_id, semester, count, points) values "
        "(4, 0, '2025SoSe', 1, 100), (4, 0, '2026SoSe', 1, 5)",
    )
    timeline = client.get(f"{V1}/students/4/competency-timeline").json()
    semesters = [s["semester"] for s in timeline["semesters"]]
    assert semesters == ["2025SoSe", "2025WiSe", "2026SoSe"]  # Lücke 2025WiSe gefüllt
    first, middle, last = timeline["semesters"]
    assert middle["points"] == 0 and middle["cumulative_points"] == 100
    # Kategorie 0 hat Soll 32: angerechnet wird nie mehr als das.
    assert first["credited_points"] == 32
    assert last["cumulative_points"] == 105 and last["credited_points"] == 32
    assert first["semester_number"] == 1 and last["semester_number"] == 3
    assert first["expected_cumulative_points"] == pytest.approx(
        timeline["required_points"] / timeline["target_semesters"], abs=0.01
    )
    # 32 von 199 Soll nach 3 von 6 Semestern: klar hinter der Kurve.
    assert timeline["trend"]["status"] == "behind"


def test_timeline_of_student_without_data_is_empty(client, db_session):
    _sql(db_session, "delete from students_classes where student_id = 4")
    timeline = client.get(f"{V1}/students/4/competency-timeline").json()
    assert timeline["semesters"] == [] and timeline["trend"] is None


def test_timeline_lists_competencies_in_the_semester_they_were_gained(client, db_session):
    comp = _link_competency(client)
    assert client.put(
        f"{V1}/students/1/competencies/{comp['id']}", json={"semester_achieved": "2026SoSe"}
    ).status_code == 200
    timeline = client.get(f"{V1}/students/1/competency-timeline").json()
    last = timeline["semesters"][-1]
    assert [c["code"] for c in last["competencies_gained"]] == ["K-1"]
    assert last["cumulative_competencies"] == 1


def test_student_scope_and_unknown_student(client, db_session, monkeypatch):
    auth = _secured(client, db_session, monkeypatch)
    own, other = auth["student"], auth["student"]
    for suffix in ("competency-timeline", "gaps"):
        assert client.get(f"{V1}/students/0/{suffix}", headers=own).status_code == 200
        assert client.get(f"{V1}/students/1/{suffix}", headers=other).status_code == 403
        assert client.get(f"{V1}/students/99/{suffix}", headers=auth["teacher"]).status_code == 404


# --- Lücken ------------------------------------------------------------------------------


def test_gaps_list_open_classes_by_relative_deficit(client):
    gaps = client.get(f"{V1}/students/0/gaps").json()
    assert gaps["open_classes"], "Student 0 hat laut Testdaten offene Klassen"
    shares = [c["deficit_share"] for c in gaps["open_classes"]]
    assert shares == sorted(shares, reverse=True)
    for c in gaps["open_classes"]:
        assert c["deficit_points"] > 0 or c["deficit_count"] > 0
    assert 0 <= gaps["overall_progress"] <= 1


def test_gaps_flag_category_imbalance(client, db_session, monkeypatch):
    monkeypatch.setenv("PROJEKT2_IMBALANCE_THRESHOLD", "0.1")
    _sql(db_session, "delete from students_classes where student_id = 4")
    _sql(
        db_session,
        "insert into students_classes (student_id, class_id, semester, count, points) "
        "values (4, 0, '2026SoSe', 5, 100)",  # nur Kategorie 0, voll erfüllt
    )
    gaps = client.get(f"{V1}/students/4/gaps").json()
    by_category = {i["category_id"]: i for i in gaps["imbalance"]}
    assert by_category[0]["direction"] == "over"
    assert by_category[1]["direction"] == "under"
    assert gaps["imbalance"][0]["direction"] == "under"  # schlimmste Lücke zuerst

    # Schwelle über jeder möglichen Abweichung: kein Befund.
    monkeypatch.setenv("PROJEKT2_IMBALANCE_THRESHOLD", "1")
    assert client.get(f"{V1}/students/4/gaps").json()["imbalance"] == []


def test_gaps_report_missing_competencies_with_their_classes(client):
    comp = _link_competency(client)
    missing = client.get(f"{V1}/students/0/gaps").json()["missing_competencies"]
    assert [(m["code"], m["practiced_in_class_ids"]) for m in missing] == [("K-1", [0])]
    assert comp["id"] == missing[0]["id"]


# --- Empfehlungen ------------------------------------------------------------------------


def test_recommendations_are_prioritised_and_carry_evidence(client):
    _link_competency(client)
    recs = client.get(f"{V1}/students/0/recommendations").json()["recommendations"]
    assert recs
    assert [r["priority"] for r in recs] == sorted(r["priority"] for r in recs)
    assert all(r["message"] and r["evidence"] for r in recs)
    types = {r["type"] for r in recs}
    assert "class_gap" in types and "competency_gap" in types
    gap = next(r for r in recs if r["type"] == "class_gap")
    # Patientenvorschläge decken tatsächlich die Klasse ab.
    for suggestion in gap["suggested_patients"]:
        assert suggestion["score"] > 0


def test_recommendations_limit_and_staff_only(client, db_session, monkeypatch):
    assert len(client.get(f"{V1}/students/0/recommendations?limit=1").json()["recommendations"]) <= 1
    auth = _secured(client, db_session, monkeypatch)
    assert client.get(f"{V1}/students/0/recommendations", headers=auth["student"]).status_code == 403
    assert client.get(f"{V1}/students/0/recommendations", headers=auth["teacher"]).status_code == 200


def test_recommendation_for_student_behind_schedule(client, db_session):
    _sql(db_session, "delete from students_classes where student_id = 4")
    _sql(
        db_session,
        "insert into students_classes (student_id, class_id, semester, count, points) values "
        "(4, 0, '2024SoSe', 1, 2), (4, 0, '2026SoSe', 1, 2)",
    )
    recs = client.get(f"{V1}/students/4/recommendations").json()
    assert recs["basis"]["trend"] == "behind"
    assert recs["recommendations"][0]["type"] == "pace" and recs["recommendations"][0]["priority"] == 1


# --- Kohorte -----------------------------------------------------------------------------


def test_cohort_overview_aggregates_without_individuals(client):
    overview = client.get(f"{V1}/cohort/overview").json()
    assert overview["min_group_size"] == 5
    overall = overview["overall"]
    assert overall["students"] == 5 and not overall["suppressed"]
    assert sum(b["students"] for b in overall["progress"]["distribution"]) == 5
    assert "student_id" not in str(overview)


def test_cohort_min_size_can_only_be_raised(client):
    raised = client.get(f"{V1}/cohort/overview?min_group_size=6").json()
    assert raised["overall"]["suppressed"] is True
    assert all(c["suppressed"] for c in raised["cohorts"])
    lowered = client.get(f"{V1}/cohort/overview?min_group_size=2").json()
    assert lowered["min_group_size"] == 5  # Konfiguration ist die Untergrenze


def test_small_cohorts_are_pooled_and_never_leak_by_subtraction(client, db_session, monkeypatch):
    monkeypatch.setenv("PROJEKT2_MIN_COHORT_SIZE", "2")
    _sql(db_session, "update students set enrollment_semester = '2024WiSe' where id in (0, 1, 2)")
    _sql(db_session, "update students set enrollment_semester = '2025WiSe' where id = 3")
    _sql(db_session, "update students set enrollment_semester = '2023WiSe' where id = 4")
    overview = client.get(f"{V1}/cohort/overview").json()
    shown = {c["cohort"]: c for c in overview["cohorts"]}
    assert shown["2024WiSe"]["students"] == 3
    # 2025WiSe und 2023WiSe (je 1) sind zusammen 2: als "sonstige" erlaubt.
    assert shown["sonstige"]["students"] == 2 and not shown["sonstige"]["suppressed"]
    assert "2025WiSe" not in shown and "2023WiSe" not in shown

    _sql(db_session, "update students set enrollment_semester = '2024WiSe' where id = 4")
    overview = client.get(f"{V1}/cohort/overview").json()
    shown = {c["cohort"]: c for c in overview["cohorts"]}
    # Nur noch 1 Student in "sonstige": unterdrückt, und damit auch die Gesamtzeile.
    assert shown["sonstige"]["suppressed"] is True and shown["sonstige"]["students"] is None
    assert overview["overall"]["suppressed"] is True


def test_cohort_overview_is_staff_only(client, db_session, monkeypatch):
    auth = _secured(client, db_session, monkeypatch)
    assert client.get(f"{V1}/cohort/overview", headers=auth["student"]).status_code == 403
    assert client.get(f"{V1}/cohort/overview", headers=auth["teacher"]).status_code == 200


# --- Matching v3 -------------------------------------------------------------------------


def test_difficulty_fit_prefers_cases_matching_the_students_level():
    assert difficulty_fit(None, 0.5) == 1.0
    assert difficulty_fit(1, 0.0) == 1.0 and difficulty_fit(3, 1.0) == 1.0
    assert difficulty_fit(3, 0.0) == 0.5  # schwer für Anfänger: Untergrenze
    assert difficulty_fit(2, 0.0) > difficulty_fit(3, 0.0)
    assert difficulty_fit(2, 0.5) == 1.0


@pytest.mark.parametrize("strategy", ["hungarian", "greedy"])
def test_competency_matching_reports_v3_and_new_competencies(client, strategy):
    _link_competency(client)
    matching = client.get(
        f"{V1}/analysis/patient-matching", params={"scoring": "competency", "strategy": strategy}
    ).json()
    assert matching["algorithm_version"] == "class-match-v3"
    assert matching["strategy"] == strategy
    assert matching["parameters"]["scoring"] == "competency"
    assert all(a["algorithm_version"] == "class-match-v3" for a in matching["assignments"])
    codes = [
        c["code"]
        for a in matching["assignments"]
        for m in a["matched_classes"]
        for c in m["new_competencies"]
    ]
    assert codes and set(codes) == {"K-1"}
    # Jede Kompetenz wird je Student nur einmal belohnt.
    per_student = {}
    for a in matching["assignments"]:
        n = sum(len(m["new_competencies"]) for m in a["matched_classes"])
        per_student[a["student_id"]] = per_student.get(a["student_id"], 0) + n
    assert all(n <= 1 for n in per_student.values())
    used = [a["patient_id"] for a in matching["assignments"]]
    assert len(used) == len(set(used))


def test_class_scoring_stays_default_and_unchanged(client):
    matching = client.get(f"{V1}/analysis/patient-matching").json()
    assert matching["algorithm_version"] == "class-match-v2"
    assert "estimated_minutes" not in matching["assignments"][0]
    assert client.get(f"{V1}/analysis/patient-matching?scoring=x").status_code == 422


def test_minutes_capacity_limits_assignments_per_student(client, db_session):
    # Patient 3 hat 4 Fälle = 240 Minuten, Patient 0 acht Fälle = 480 Minuten.
    _sql(db_session, "update classes set expected_dur_min = 60")
    unlimited = client.get(
        f"{V1}/analysis/patient-matching", params={"scoring": "competency"}
    ).json()
    limited = client.get(
        f"{V1}/analysis/patient-matching",
        params={"scoring": "competency", "max_minutes_per_student": 300},
    ).json()
    minutes = {}
    for a in limited["assignments"]:
        minutes[a["student_id"]] = minutes.get(a["student_id"], 0) + a["estimated_minutes"]
    assert minutes and max(minutes.values()) <= 300
    assert limited["parameters"]["max_minutes_per_student"] == 300
    assert max(
        sum(a["estimated_minutes"] for a in unlimited["assignments"] if a["student_id"] == sid)
        for sid in range(5)
    ) > 300, "ohne Limit wäre es mehr"
    assert len(limited["assignments"]) <= len(unlimited["assignments"])
    # Ein Patient, der allein schon über dem Limit liegt, wird nie zugewiesen.
    tiny = client.get(
        f"{V1}/analysis/patient-matching",
        params={"scoring": "competency", "max_minutes_per_student": 1},
    ).json()
    assert tiny["assignments"] == []


def test_setting_filter_ignores_classes_of_other_settings(client, db_session):
    # Student 4 bekommt eine Lücke in Klasse 2, sonst gäbe es nur Klasse 0 zu füllen.
    _sql(db_session, "delete from students_classes where student_id = 4 and class_id = 2")
    _sql(db_session, "update classes set setting = 'Klinik'")
    _sql(db_session, "update classes set setting = 'Kurs' where id = 0")
    for scoring in ("class", "competency"):
        matching = client.get(
            f"{V1}/analysis/patient-matching", params={"scoring": scoring, "setting": "Klinik"}
        ).json()
        classes = {m["class_id"] for a in matching["assignments"] for m in a["matched_classes"]}
        assert classes and 0 not in classes
        kurs = client.get(
            f"{V1}/analysis/patient-matching", params={"scoring": scoring, "setting": "Kurs"}
        ).json()
        kurs_classes = {m["class_id"] for a in kurs["assignments"] for m in a["matched_classes"]}
        assert kurs_classes <= {0}


def test_existing_assignments_are_respected_by_competency_matching(client):
    assert client.put(f"{V1}/assignments/0", json={"student_id": 3}).status_code == 200
    respected = client.get(
        f"{V1}/analysis/patient-matching", params={"scoring": "competency"}
    ).json()
    ids = [a["patient_id"] for a in respected["assignments"]]
    ids += [u["patient_id"] for u in respected["unmatched_patients"]]
    assert 0 not in ids and respected["excluded_assigned_patients"] == 1

    ignored = client.get(
        f"{V1}/analysis/patient-matching",
        params={"scoring": "competency", "respect_existing": "false"},
    ).json()
    ids = [a["patient_id"] for a in ignored["assignments"]]
    ids += [u["patient_id"] for u in ignored["unmatched_patients"]]
    assert 0 in ids and ignored["excluded_assigned_patients"] == 0


def test_existing_assignment_counts_toward_the_per_student_limit(client):
    _link_competency(client)
    before = client.get(
        f"{V1}/analysis/patient-matching", params={"scoring": "competency", "max_per_student": 1}
    ).json()
    target = before["assignments"][0]
    assert client.put(
        f"{V1}/assignments/{target['patient_id']}", json={"student_id": target["student_id"]}
    ).status_code == 200
    params = {"scoring": "competency", "max_per_student": 1}
    after = client.get(f"{V1}/analysis/patient-matching", params=params).json()
    # Der Student hat sein Limit durch die bestehende Zuordnung schon erreicht.
    assert target["student_id"] not in [a["student_id"] for a in after["assignments"]]
    ignored = client.get(
        f"{V1}/analysis/patient-matching", params={**params, "respect_existing": "false"}
    ).json()
    assert target["student_id"] in [a["student_id"] for a in ignored["assignments"]]


def test_recommendations_v3_skip_patients_of_other_students(client):
    _link_competency(client)
    assert client.put(f"{V1}/assignments/0", json={"student_id": 3}).status_code == 200
    recs = client.get(
        f"{V1}/analysis/students/0/patient-recommendations", params={"scoring": "competency"}
    ).json()
    assert recs and all(r["algorithm_version"] == "class-match-v3" for r in recs)
    assert 0 not in [r["patient_id"] for r in recs]
    own = client.get(
        f"{V1}/analysis/students/3/patient-recommendations",
        params={"scoring": "competency", "limit": 50},
    ).json()
    flagged = [r for r in own if r["patient_id"] == 0]
    assert flagged and flagged[0]["already_assigned"] is True
    assert client.get(f"{V1}/analysis/students/99/patient-recommendations").status_code == 404


# --- Vorschläge speichern, bestätigen, übernehmen -----------------------------------------


def _propose(client, **body):
    response = client.post(f"{V1}/matching-proposals", json=body)
    assert response.status_code == 201, response.json()
    return response.json()


def test_proposal_stores_matching_pairs_with_explanations(client):
    _link_competency(client)
    proposal = _propose(client, semester="2027SoSe", note="Test", max_per_student=2)
    assert proposal["algorithm_version"] == "class-match-v3"
    assert proposal["status"] == "open" and proposal["pending"] == len(proposal["items"]) > 0
    assert proposal["semester"] == "2027SoSe" and proposal["parameters"]["max_per_student"] == 2
    item = proposal["items"][0]
    assert item["status"] == "pending" and item["explanation"] and item["patient"]
    # Nichts wurde zugeordnet.
    assert client.get(f"{V1}/assignments").json() == []

    fetched = client.get(f"{V1}/matching-proposals/{proposal['id']}").json()
    assert [i["id"] for i in fetched["items"]] == [i["id"] for i in proposal["items"]]
    listing = client.get(f"{V1}/matching-proposals").json()
    assert listing[0]["id"] == proposal["id"] and "items" not in listing[0]
    assert client.get(f"{V1}/matching-proposals?status=closed").json() == []
    assert client.get(f"{V1}/matching-proposals?status=zu").status_code == 422
    assert client.get(f"{V1}/matching-proposals/999").status_code == 404


def test_accept_writes_assignment_with_history_and_decision(client):
    proposal = _propose(client, semester="2027SoSe")
    item = proposal["items"][0]
    url = f"{V1}/matching-proposals/{proposal['id']}/items/{item['id']}"
    accepted = client.post(f"{url}/accept", json={"note": "passt"})
    assert accepted.status_code == 200, accepted.json()
    assert accepted.json()["status"] == "accepted" and accepted.json()["decision_note"] == "passt"

    assignment = next(
        a for a in client.get(f"{V1}/assignments").json() if a["patient_id"] == item["patient_id"]
    )
    assert assignment["student_id"] == item["student_id"]
    assert assignment["semester"] == "2027SoSe"
    assert f"Vorschlag #{proposal['id']}" in assignment["note"]

    assert client.post(f"{url}/accept").status_code == 409  # schon entschieden
    assert client.post(f"{url}/reject").status_code == 409
    detail = client.get(f"{V1}/matching-proposals/{proposal['id']}").json()
    assert detail["accepted"] == 1 and detail["pending"] == len(detail["items"]) - 1

    audit_rows = client.get(f"{V1}/audit-log", params={"entity": "assignment"}).json()
    assert any(str(item["patient_id"]) == str(row["entity_id"]) for row in audit_rows)


def test_reject_leaves_assignments_untouched(client):
    proposal = _propose(client)
    item = proposal["items"][0]
    url = f"{V1}/matching-proposals/{proposal['id']}/items/{item['id']}/reject"
    rejected = client.post(url, json={"note": "falscher Zeitpunkt"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert client.get(f"{V1}/assignments").json() == []
    assert client.get(f"{V1}/matching-proposals/{proposal['id']}?status=rejected").json()[
        "items"
    ][0]["id"] == item["id"]
    assert client.post(f"{url[:-6]}accept").status_code == 409


def test_accept_conflicts_when_patient_was_assigned_meanwhile(client):
    proposal = _propose(client)
    item = proposal["items"][0]
    other = (item["student_id"] + 1) % 5
    assert client.put(f"{V1}/assignments/{item['patient_id']}", json={"student_id": other}).status_code == 200
    url = f"{V1}/matching-proposals/{proposal['id']}/items/{item['id']}/accept"
    conflict = client.post(url)
    assert conflict.status_code == 409 and "zugeordnet" in conflict.json()["detail"]
    assert client.get(f"{V1}/matching-proposals/{proposal['id']}").json()["items"][0]["status"] == "pending"

    forced = client.post(url, json={"overwrite": True})
    assert forced.status_code == 200
    history = client.get(f"{V1}/assignments/{item['patient_id']}/history").json()
    assert [h["student_id"] for h in history] == [other]  # alter Stand archiviert
    current = [a for a in client.get(f"{V1}/assignments").json() if a["patient_id"] == item["patient_id"]]
    assert current[0]["student_id"] == item["student_id"]


def test_accept_is_a_noop_when_assignment_already_matches(client):
    proposal = _propose(client)
    item = proposal["items"][0]
    assert client.put(
        f"{V1}/assignments/{item['patient_id']}", json={"student_id": item["student_id"]}
    ).status_code == 200
    url = f"{V1}/matching-proposals/{proposal['id']}/items/{item['id']}/accept"
    assert client.post(url).status_code == 200
    assert client.get(f"{V1}/assignments/{item['patient_id']}/history").json() == []


def test_apply_accepts_all_open_pairs_and_skips_conflicts(client):
    _link_competency(client)  # jeder Student hat dann einen Grund für einen Patienten
    proposal = _propose(client)
    items = proposal["items"]
    assert len(items) >= 3
    blocked = items[0]
    other = (blocked["student_id"] + 1) % 5
    client.put(f"{V1}/assignments/{blocked['patient_id']}", json={"student_id": other})
    client.post(f"{V1}/matching-proposals/{proposal['id']}/items/{items[1]['id']}/reject")

    result = client.post(f"{V1}/matching-proposals/{proposal['id']}/apply", json={"semester": "2027WiSe"})
    assert result.status_code == 200, result.json()
    body = result.json()
    assert [s["item_id"] for s in body["skipped"]] == [blocked["id"]]
    assert {a["id"] for a in body["applied"]} == {i["id"] for i in items[2:]}
    assigned = {a["patient_id"]: a for a in client.get(f"{V1}/assignments").json()}
    for i in items[2:]:
        assert assigned[i["patient_id"]]["student_id"] == i["student_id"]
        assert assigned[i["patient_id"]]["semester"] == "2027WiSe"
    assert assigned[blocked["patient_id"]]["student_id"] == other
    assert items[1]["patient_id"] not in assigned  # abgelehnt

    detail = client.get(f"{V1}/matching-proposals/{proposal['id']}").json()
    assert detail["pending"] == 1 and detail["status"] == "open"
    forced = client.post(
        f"{V1}/matching-proposals/{proposal['id']}/apply", json={"overwrite": True}
    ).json()
    assert [a["id"] for a in forced["applied"]] == [blocked["id"]] and forced["skipped"] == []
    assert client.get(f"{V1}/matching-proposals/{proposal['id']}").json()["status"] == "closed"


def test_apply_with_item_ids_and_validation(client):
    proposal = _propose(client)
    first, second = proposal["items"][0], proposal["items"][1]
    url = f"{V1}/matching-proposals/{proposal['id']}/apply"
    assert client.post(url, json={"item_ids": [999]}).status_code == 422
    result = client.post(url, json={"item_ids": [second["id"]]}).json()
    assert [a["id"] for a in result["applied"]] == [second["id"]]
    assert client.post(url, json={"item_ids": [second["id"]]}).status_code == 422  # nicht mehr offen
    assert first["patient_id"] not in [a["patient_id"] for a in client.get(f"{V1}/assignments").json()]
    assert client.post(f"{V1}/matching-proposals/999/apply").status_code == 404


def test_delete_proposal_keeps_applied_assignments(client):
    proposal = _propose(client)
    client.post(f"{V1}/matching-proposals/{proposal['id']}/apply")
    assigned = len(client.get(f"{V1}/assignments").json())
    assert assigned > 0
    assert client.delete(f"{V1}/matching-proposals/{proposal['id']}").status_code == 204
    assert client.get(f"{V1}/matching-proposals/{proposal['id']}").status_code == 404
    assert len(client.get(f"{V1}/assignments").json()) == assigned
    assert client.delete(f"{V1}/matching-proposals/{proposal['id']}").status_code == 404


def test_proposal_permissions(client, db_session, monkeypatch):
    auth = _secured(client, db_session, monkeypatch)
    assert client.post(f"{V1}/matching-proposals", json={}, headers=auth["student"]).status_code == 403
    created = client.post(f"{V1}/matching-proposals", json={}, headers=auth["teacher"])
    assert created.status_code == 201
    proposal = created.json()
    item = proposal["items"][0]
    base = f"{V1}/matching-proposals/{proposal['id']}"
    # Lehrende lesen und schlagen vor, entscheiden dürfen nur Admins.
    assert client.get(base, headers=auth["teacher"]).status_code == 200
    for path in (f"/items/{item['id']}/accept", f"/items/{item['id']}/reject", "/apply"):
        assert client.post(base + path, headers=auth["teacher"]).status_code == 403
    assert client.delete(base, headers=auth["teacher"]).status_code == 403
    assert client.get(base, headers=auth["student"]).status_code == 403
    assert client.post(f"{base}/items/{item['id']}/accept", headers=auth["admin"]).status_code == 200


def test_proposal_validates_input(client):
    for body in (
        {"strategy": "zufall"},
        {"scoring": "x"},
        {"max_per_student": 0},
        {"max_minutes_per_student": -5},
        {"semester": "2027"},
    ):
        assert client.post(f"{V1}/matching-proposals", json=body).status_code == 422
    assert client.post(f"{V1}/matching-proposals", json={}).status_code == 201


def test_new_endpoints_exist_only_under_v1(client):
    for path in ("/competency-model", "/cohort/overview", "/matching-proposals"):
        assert client.get(path).status_code == 404
