"""Tests für Punkte-Sync, Kompetenzkatalog, Bewertung, Import und Datenschutz."""

import csv

import pytest

from tests.test_v1 import V1, _login, _make_user, _secured

STUDENT, CLASS = 1, 0


def _class_row(client, student=STUDENT, class_name=None, semester="2027SoSe"):
    rows = client.get(
        f"{V1}/students/{student}/class-progress", params={"semester": semester}
    ).json()
    return rows[0] if rows else None


def _case(client, **extra):
    body = {"student_id": STUDENT, "class_id": CLASS, "semester": "2027SoSe", **extra}
    response = client.post(f"{V1}/treatment-cases", json=body)
    assert response.status_code == 201, response.json()
    return response.json()


def _competency(client, code="K-1", **extra):
    response = client.post(
        f"{V1}/competencies", json={"code": code, "name": f"Kompetenz {code}", **extra}
    )
    assert response.status_code == 201, response.json()
    return response.json()


def _graded_setup(client):
    """Klasse CLASS mit Kompetenz und zwei Kriterien (je 10 Punkte)."""
    comp = _competency(client)
    assert client.put(
        f"{V1}/classes/{CLASS}/competencies", json={"competency_ids": [comp["id"]]}
    ).status_code == 200
    k1 = client.post(
        f"{V1}/classes/{CLASS}/criteria", json={"criterion": "Technik", "max_points": 10}
    ).json()
    k2 = client.post(
        f"{V1}/classes/{CLASS}/criteria", json={"criterion": "Hygiene", "max_points": 10}
    ).json()
    return comp, k1, k2


# --- Punkte aus Behandlungen ----------------------------------------------------------


def test_treatment_points_flow_into_class_points(client):
    case = _case(client, points=4)
    assert case["points"] == 4
    row = _class_row(client)
    assert row["total_points"] == 4 and row["total_count"] == 1

    client.patch(f"{V1}/treatment-cases/{case['id']}", json={"points": 6})
    assert _class_row(client)["total_points"] == 6

    client.patch(f"{V1}/treatment-cases/{case['id']}", json={"semester": "2027WiSe"})
    assert _class_row(client) is None
    assert _class_row(client, semester="2027WiSe")["total_points"] == 6

    assert client.delete(f"{V1}/treatment-cases/{case['id']}").status_code == 204
    assert _class_row(client, semester="2027WiSe") is None


def test_default_points_come_from_planned_case(client):
    planned = _planned_case_with_points(client)
    case = _case(client, patient_case_id=planned["id"])
    expected = (planned["min_points"] + planned["max_points"]) / 2
    assert case["points"] == pytest.approx(expected)


def _planned_case_with_points(client):
    for patient in range(10):
        for case in client.get(f"{V1}/patients/{patient}/cases").json():
            if case["min_points"] is not None and case["max_points"] is not None:
                return case
    raise AssertionError("Testdaten: kein geplanter Fall mit Punkten")


def test_second_treatment_adds_up_and_manual_import_stays(client):
    client.post(
        f"{V1}/import/class-points",
        json={"rows": [{"student_id": STUDENT, "class_id": CLASS, "semester": "2027SoSe", "count": 2, "points": 10}]},
    )
    _case(client, points=3)
    row = _class_row(client)
    assert row["total_points"] == 13 and row["total_count"] == 3


# --- Kompetenzkatalog -----------------------------------------------------------------


def test_competency_catalog_crud(client):
    comp = _competency(client, category_id=0)
    assert comp["category"]
    dup = client.post(f"{V1}/competencies", json={"code": "K-1", "name": "x"})
    assert dup.status_code == 409
    bad_cat = client.post(
        f"{V1}/competencies", json={"code": "K-2", "name": "x", "category_id": 999}
    )
    assert bad_cat.status_code == 422

    linked = client.put(
        f"{V1}/classes/{CLASS}/competencies", json={"competency_ids": [comp["id"]]}
    )
    assert linked.status_code == 200 and linked.json()[0]["id"] == comp["id"]
    assert client.get(f"{V1}/competencies", params={"class_id": CLASS}).json()[0]["class_ids"] == [CLASS]
    unknown = client.put(f"{V1}/classes/{CLASS}/competencies", json={"competency_ids": [999]})
    assert unknown.status_code == 422

    renamed = client.patch(f"{V1}/competencies/{comp['id']}", json={"name": "Neu"})
    assert renamed.json()["name"] == "Neu"
    assert client.delete(f"{V1}/competencies/{comp['id']}").status_code == 204
    assert client.get(f"{V1}/competencies/{comp['id']}").status_code == 404
    assert client.get(f"{V1}/classes/{CLASS}/competencies").json() == []


def test_criteria_crud_and_delete_guard(client):
    _, k1, _k2 = _graded_setup(client)
    case = _case(client)
    client.put(f"{V1}/treatment-cases/{case['id']}/assessments/{k1['id']}", json={"points_achieved": 5})
    assert client.delete(f"{V1}/criteria/{k1['id']}").status_code == 409
    assert client.patch(f"{V1}/criteria/{k1['id']}", json={"weight": 2}).json()["weight"] == 2
    assert client.patch(f"{V1}/criteria/{k1['id']}", json={"weight": None}).status_code == 422


# --- Bewertung und erworbene Kompetenzen ----------------------------------------------


def test_assessment_grants_and_revokes_competency(client):
    comp, k1, k2 = _graded_setup(client)
    case = _case(client)
    url = f"{V1}/treatment-cases/{case['id']}/assessments"

    first = client.put(f"{url}/{k1['id']}", json={"points_achieved": 9}).json()
    assert first["criteria_assessed"] == 1 and not first["complete"] and not first["passed"]
    assert client.get(f"{V1}/students/{STUDENT}/competencies").json() == []

    done = client.put(f"{url}/{k2['id']}", json={"points_achieved": 8}).json()
    assert done["complete"] and done["passed"] and done["score_pct"] == 85.0
    acquired = client.get(f"{V1}/students/{STUDENT}/competencies").json()
    assert [c["competency_id"] for c in acquired] == [comp["id"]]
    assert acquired[0]["evidence_type"] == "treatment_case"
    assert acquired[0]["treatment_case_id"] == case["id"]
    assert acquired[0]["semester_achieved"] == "2027SoSe"

    lowered = client.put(f"{url}/{k2['id']}", json={"points_achieved": 2}).json()
    assert lowered["score_pct"] == 55.0 and not lowered["passed"]
    assert client.get(f"{V1}/students/{STUDENT}/competencies").json() == []

    assert client.put(f"{url}/{k2['id']}", json={"points_achieved": 11}).status_code == 422
    other = client.post(
        f"{V1}/classes/1/criteria", json={"criterion": "Fremd", "max_points": 5}
    ).json()
    assert client.put(f"{url}/{other['id']}", json={"points_achieved": 1}).status_code == 422


def test_bulk_assessment_weights_and_delete(client):
    comp, k1, k2 = _graded_setup(client)
    client.patch(f"{V1}/criteria/{k1['id']}", json={"weight": 3})
    case = _case(client)
    url = f"{V1}/treatment-cases/{case['id']}/assessments"
    summary = client.put(
        url,
        json={"items": [
            {"criterion_id": k1["id"], "points_achieved": 10},
            {"criterion_id": k2["id"], "points_achieved": 0},
        ]},
    ).json()
    assert summary["score_pct"] == 75.0 and summary["passed"]  # (30+0)/(30+10)

    assert client.delete(f"{url}/{k2['id']}").status_code == 204
    assert client.delete(f"{url}/{k2['id']}").status_code == 404
    assert client.get(url).json()["complete"] is False
    assert client.get(f"{V1}/students/{STUDENT}/competencies").json() == []


def test_case_with_assessments_cannot_change_class_or_be_deleted(client):
    _, k1, _k2 = _graded_setup(client)
    case = _case(client)
    client.put(f"{V1}/treatment-cases/{case['id']}/assessments/{k1['id']}", json={"points_achieved": 5})
    assert client.patch(f"{V1}/treatment-cases/{case['id']}", json={"class_id": 1}).status_code == 409
    assert client.delete(f"{V1}/treatment-cases/{case['id']}").status_code == 409


def test_manual_competency_and_recalculate(client):
    comp = _competency(client)
    url = f"{V1}/students/{STUDENT}/competencies/{comp['id']}"
    granted = client.put(url, json={"semester_achieved": "2026WiSe"})
    assert granted.status_code == 200 and granted.json()["evidence_type"] == "manual"
    recalculated = client.post(f"{V1}/students/{STUDENT}/competencies/recalculate").json()
    assert [c["evidence_type"] for c in recalculated] == ["manual"]
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404


def test_derived_competency_cannot_be_revoked_by_hand(client):
    comp, k1, k2 = _graded_setup(client)
    case = _case(client)
    url = f"{V1}/treatment-cases/{case['id']}/assessments"
    client.put(f"{url}/{k1['id']}", json={"points_achieved": 10})
    client.put(f"{url}/{k2['id']}", json={"points_achieved": 10})
    comp_url = f"{V1}/students/{STUDENT}/competencies/{comp['id']}"
    assert client.delete(comp_url).status_code == 409
    assert client.put(comp_url, json={"semester_achieved": "2027SoSe"}).status_code == 409
    assert client.delete(f"{V1}/competencies/{comp['id']}").status_code == 409


def test_osce_pass_grants_competency(client, db_session):
    from sqlalchemy import text

    comp = _competency(client)
    db_session.execute(text("insert into osce_exams (id, name, semester) values (90, 'T', '2026SoSe')"))
    db_session.execute(
        text("insert into osce_stations (id, exam_id, name, competency_id, max_points) values (90, 90, 'S', :c, 10)"),
        {"c": comp["id"]},
    )
    db_session.execute(
        text("insert into student_osce_results (student_id, station_id, points_achieved, passed) values (:s, 90, 9, 1)"),
        {"s": STUDENT},
    )
    db_session.commit()
    rows = client.post(f"{V1}/students/{STUDENT}/competencies/recalculate").json()
    assert rows[0]["evidence_type"] == "osce" and rows[0]["osce_result_id"]


def test_assessment_roles(client, db_session, monkeypatch):
    tokens = _secured(client, db_session, monkeypatch)
    comp, k1, _k2 = (None, None, None)
    admin = tokens["admin"]
    k1 = client.post(
        f"{V1}/classes/{CLASS}/criteria", json={"criterion": "T", "max_points": 10}, headers=admin
    ).json()
    forbidden = client.post(
        f"{V1}/classes/{CLASS}/criteria", json={"criterion": "T", "max_points": 10},
        headers=tokens["teacher"],
    )
    assert forbidden.status_code == 403
    case = client.post(
        f"{V1}/treatment-cases",
        json={"student_id": 0, "class_id": CLASS, "semester": "2027SoSe"},
        headers=tokens["teacher"],
    ).json()
    url = f"{V1}/treatment-cases/{case['id']}/assessments"
    body = {"points_achieved": 7}
    assert client.put(f"{url}/{k1['id']}", json=body, headers=tokens["student"]).status_code == 403
    graded = client.put(f"{url}/{k1['id']}", json=body, headers=tokens["teacher"])
    assert graded.status_code == 200 and graded.json()["items"][0]["graded_by"] == "lehrer"
    assert client.get(url, headers=tokens["student"]).status_code == 200
    other = client.post(
        f"{V1}/treatment-cases",
        json={"student_id": 2, "class_id": CLASS, "semester": "2027SoSe"},
        headers=tokens["teacher"],
    ).json()
    assert client.get(f"{V1}/treatment-cases/{other['id']}/assessments", headers=tokens["student"]).status_code == 403
    assert client.get(f"{V1}/students/2/competencies", headers=tokens["student"]).status_code == 403


# --- Import ---------------------------------------------------------------------------


def test_import_class_points_dry_run_replace_and_errors(client):
    row = {"student_id": STUDENT, "class_id": CLASS, "semester": "2026SoSe", "count": 5, "points": 20}
    dry = client.post(f"{V1}/import/class-points", json={"rows": [row], "dry_run": True}).json()
    assert dry["dry_run"] and dry["created"] + dry["updated"] == 1
    existing = client.get(f"{V1}/students/{STUDENT}/class-progress", params={"semester": "2026SoSe"}).json()
    assert all(r["total_points"] != 20 or r["total_count"] != 5 for r in existing)

    done = client.post(f"{V1}/import/class-points", json={"rows": [row]}).json()
    assert done["created"] + done["updated"] == 1
    again = client.post(f"{V1}/import/class-points", json={"rows": [{**row, "points": 7}]}).json()
    assert again["updated"] == 1
    rows = client.get(f"{V1}/students/{STUDENT}/class-progress", params={"semester": "2026SoSe"}).json()
    match = [r for r in rows if r["total_count"] == 5]
    assert match and match[0]["total_points"] == 7

    bad = client.post(
        f"{V1}/import/class-points",
        json={"rows": [row, {**row, "student_id": 999}, {**row, "class_id": 999}, row]},
    )
    assert bad.status_code == 422
    fields = [e["field"] for e in bad.json()["errors"]]
    assert fields == ["rows.1", "rows.2", "rows.3"]


def test_import_patients_rules(client, monkeypatch):
    rows = [{"pseudonym": "IMP-1", "age": 40}, {"pseudonym": "IMP-2", "category": 2}]
    assert client.post(f"{V1}/import/patients", json={"rows": rows}).json()["created"] == 2
    dup = client.post(f"{V1}/import/patients", json={"rows": [{"pseudonym": "IMP-1"}, {"pseudonym": "IMP-9"}, {"pseudonym": "IMP-9"}]})
    assert dup.status_code == 422 and len(dup.json()["errors"]) == 2
    assert client.get(f"{V1}/patients", params={"search": "IMP-9"}).json() == []

    monkeypatch.setenv("PROJEKT2_REQUIRE_PSEUDONYMS", "1")
    named = client.post(f"{V1}/import/patients", json={"rows": [{"name": "Max Muster"}]})
    assert named.status_code == 422


def test_import_is_admin_only(client, db_session, monkeypatch):
    tokens = _secured(client, db_session, monkeypatch)
    body = {"rows": [{"pseudonym": "X-1"}]}
    assert client.post(f"{V1}/import/patients", json=body, headers=tokens["teacher"]).status_code == 403
    assert client.post(f"{V1}/import/patients", json=body, headers=tokens["admin"]).status_code == 200


def test_cli_csv_import(client, tmp_path, capsys):
    from app import cli

    file = tmp_path / "punkte.csv"
    file.write_text("student_id;class_id;semester;count;points\n1;0;2026SoSe;3;12\n", encoding="utf-8")
    assert cli.main(["import-csv", "class-points", str(file), "--dry-run"]) == 0
    assert "1 neu" in capsys.readouterr().out
    bad = tmp_path / "bad.csv"
    bad.write_text("student_id,class_id,semester\n999,0,2026SoSe\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["import-csv", "class-points", str(bad)])


# --- Datenschutz ----------------------------------------------------------------------


def test_patient_pseudonym_policy(client, monkeypatch):
    monkeypatch.setenv("PROJEKT2_REQUIRE_PSEUDONYMS", "1")
    assert client.post(f"{V1}/patients", json={"name": "Max Muster"}).status_code == 422
    ok = client.post(f"{V1}/patients", json={"pseudonym": "POL-1"})
    assert ok.status_code == 201
    pid = ok.json()["id"]
    assert client.patch(f"{V1}/patients/{pid}", json={"name": "Max"}).status_code == 422
    assert client.patch(f"{V1}/patients/{pid}", json={"pseudonym": None}).status_code == 422


def test_cli_pseudonymize_patients(client, tmp_path):
    from app import cli

    pid = client.post(f"{V1}/patients", json={"name": "Erika Muster"}).json()["id"]
    target = tmp_path / "mapping.csv"
    assert cli.main(["pseudonymize-patients", "--mapping-out", str(target)]) == 0
    patient = client.get(f"{V1}/patients/{pid}").json()
    assert patient["name"] is None and patient["pseudonym"]
    mapping = list(csv.DictReader(target.open(encoding="utf-8")))
    assert any(m["name"] == "Erika Muster" and int(m["id"]) == pid for m in mapping)


def test_export_anonymize_and_delete_student(client):
    case = _case(client, points=2)
    export = client.get(f"{V1}/students/{STUDENT}/export")
    assert export.status_code == 200
    data = export.json()
    assert data["student"]["id"] == STUDENT
    assert [c["id"] for c in data["treatment_cases"]] == [case["id"]]
    assert {"class_points", "assessments", "competencies", "osce_results"} <= data.keys()

    anon = client.post(f"{V1}/students/{STUDENT}/anonymize", json={"reason": "Antrag"})
    assert anon.status_code == 200 and anon.json()["mode"] == "anonymized"
    assert client.get(f"{V1}/students/{STUDENT}/export").json()["student"]["anon_code"] is None
    assert client.post(f"{V1}/students/{STUDENT}/anonymize", json={"reason": "x"}).status_code == 422

    assert client.delete(f"{V1}/students/{STUDENT}").status_code == 422  # reason fehlt
    gone = client.delete(f"{V1}/students/{STUDENT}", params={"reason": "Löschantrag"})
    assert gone.status_code == 200 and gone.json()["removed"]["treatment_cases"] == 1
    assert client.get(f"{V1}/students/{STUDENT}/export").status_code == 404
    assert client.get(f"{V1}/treatment-cases/{case['id']}").status_code == 404
    log = client.get(f"{V1}/audit-log", params={"entity": "student"}).json()
    assert log and "Löschantrag" in str(log)


def test_privacy_rights(client, db_session, monkeypatch):
    tokens = _secured(client, db_session, monkeypatch)
    own, other = f"{V1}/students/0/export", f"{V1}/students/1/export"
    assert client.get(own, headers=tokens["student"]).status_code == 200
    assert client.get(other, headers=tokens["student"]).status_code == 403
    assert client.get(own, headers=tokens["teacher"]).status_code == 403
    assert client.get(other, headers=tokens["admin"]).status_code == 200
    for method, url, kwargs in (
        ("post", f"{V1}/students/1/anonymize", {"json": {"reason": "Test"}}),
        ("delete", f"{V1}/students/1?reason=Test", {}),
    ):
        for role in ("teacher", "student"):
            response = getattr(client, method)(url, headers=tokens[role], **kwargs)
            assert response.status_code == 403
