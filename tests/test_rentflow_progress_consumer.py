"""Intent-analysis artifact drafts merged into existing progress records."""

import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from asgi import create_app
from email_system.db import get_db

HEADERS = {"X-API-Key": "test-key"}
ANALYSIS = "/api/v1/integrations/message-analysis"
TURNS = "/api/v1/integrations/rentflow/progress/turns"
PROGRESS = "/api/v1/integrations/rentflow/progress"
ARTIFACTS = "/api/v1/integrations/rentflow/progress/artifacts"
BODY = "The bills are attached. When should we arrange payment?"
BILL = "Water and electricity statement\nService address: Office A\nBilling period: May 2026\nAmount due: USD 123.45"


def quote(source, text):
    return {"source_id": source, "quote": text}


def model_result(kinds=("water", "electricity")):
    return {
        "intents": [
            {"type": "bill_submitted", "subjects": ["water", "electricity"], "polarity": "affirmative",
             "evidence": [quote("attachment-1", "Water and electricity statement")]},
        ],
        "materials": [{"source_id": "attachment-1", "kinds": list(kinds),
            "evidence": [quote("attachment-1", "Water and electricity statement")],
            "fields": {
                "service_address": {"value": "Office A", **quote("attachment-1", "Service address: Office A")},
                "amount": {"value": "123.45", **quote("attachment-1", "Amount due: USD 123.45")},
            }}],
        "facts": [], "uncertainties": [],
    }


@pytest.fixture()
def system(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "consumer.sqlite3"),
                      "INTEGRATION_API_KEY": "test-key", "LLM_API_KEY": "offline",
                      "LLM_BASE_URL": "https://model.invalid/v1"})
    model = Mock(return_value=model_result())
    monkeypatch.setattr("email_system.intent_api.OpenAICompatibleClient.complete", model)
    with TestClient(app) as client:
        yield app, client, model


def create_progress(client, key):
    response = client.post(TURNS, headers=HEADERS, json={
        "conversation_key": key, "message_key": "m-1", "turn_version": 1,
        "case_id": "RF-TEST0001", "property_id": "P-1", "account_id": 1,
        "recipient": "agent@example.com",
        "statuses": {"quote": "completed", "rental": "completed", "bills": "in_progress"},
        "facts": {"quote": 3200, "rental": True},
    })
    assert response.status_code == 200, response.text


def create_analysis(client, conversation_key, body=BODY):
    payload = {"body": body, "source_message_id": "message-1",
               "attachments": [{"filename": "utilities.pdf", "text": BILL}]}
    if conversation_key is not None:
        payload["context"] = {"conversation_key": conversation_key}
    response = client.post(ANALYSIS, headers=HEADERS, json=payload)
    assert response.status_code == 200, response.text
    return response.json()["analysis_id"]


def apply_analysis(client, analysis_id, payload=None):
    return client.post(f"{ANALYSIS}/{analysis_id}/progress", headers=HEADERS, json=payload or {})


def test_apply_analysis_projection_merges_artifacts_without_touching_stage(system):
    _, client, _ = system
    key = "mail:1:thread-bill"
    create_progress(client, key)
    analysis_id = create_analysis(client, key)
    response = apply_analysis(client, analysis_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["status"] == "applied"
    assert body["applied"] == ["utility_bill"] and body["skipped"] == []

    view = client.get(PROGRESS, headers=HEADERS, params={"conversation_key": key}).json()
    progress = view["progress"]
    assert progress["current_stage"] == "bills"
    assert progress["statuses"]["bills"] == "in_progress"
    assert progress["statuses"]["quote"] == "completed"
    assert progress["state_version"] == 1
    artifacts = {artifact["artifact_type"]: artifact for artifact in view["artifacts"]}
    utility = artifacts["utility_bill"]
    assert utility["status"] == "received"
    assert utility["source"] == "mail_intent_analysis"
    assert "Water and electricity statement" in utility["evidence"]
    assert utility["file_name"] == "utilities.pdf"
    notes = json.loads(utility["notes"])
    assert notes["analysis_id"] == analysis_id
    assert notes["mapping_version"] == "rentflow-artifacts.v1"
    assert artifacts["internet_bill"]["status"] == "in_progress"
    assert artifacts["internet_bill"]["source"] == ""
    assert artifacts["video"]["status"] == "pending"

    events = client.get(f"{PROGRESS}/events", headers=HEADERS,
                        params={"conversation_key": key}).json()["events"]
    assert events[-1]["artifact_type"] == "utility_bill"
    assert events[-1]["new_status"] == "received"
    assert events[-1]["actor"] == "ai"


def test_replay_is_idempotent_and_older_analysis_cannot_overwrite_newer(system):
    app, client, _ = system
    key = "mail:1:thread-order"
    create_progress(client, key)
    first = create_analysis(client, key)
    second = create_analysis(client, key, body="Second message. " + BODY)
    with app.state.runtime.context():
        db = get_db()
        db.execute("UPDATE mail_intent_analyses SET updated_at='2026-12-24 10:00:00' WHERE id=?", (first,))
        db.execute("UPDATE mail_intent_analyses SET updated_at='2026-12-24 10:05:00' WHERE id=?", (second,))
        db.commit()

    assert apply_analysis(client, second).json()["applied"] == ["utility_bill"]
    events_before = client.get(f"{PROGRESS}/events", headers=HEADERS,
                               params={"conversation_key": key}).json()["events"]
    replay = apply_analysis(client, second)
    assert replay.status_code == 200
    assert replay.json()["applied"] == []
    assert replay.json()["skipped"] == [{"artifact_type": "utility_bill", "reason": "already_applied"}]
    assert client.get(f"{PROGRESS}/events", headers=HEADERS,
                      params={"conversation_key": key}).json()["events"] == events_before

    stale = apply_analysis(client, first)
    assert stale.status_code == 200
    assert stale.json()["skipped"] == [{"artifact_type": "utility_bill", "reason": "stale_analysis"}]
    artifact = {row["artifact_type"]: row for row in client.get(
        PROGRESS, headers=HEADERS, params={"conversation_key": key}).json()["artifacts"]}["utility_bill"]
    assert json.loads(artifact["notes"])["analysis_id"] == second


def test_received_verified_and_manual_branch_are_preserved(system, monkeypatch):
    _, client, model = system
    key = "mail:1:thread-keep"
    create_progress(client, key)
    manual = client.post(ARTIFACTS, headers=HEADERS, json={
        "conversation_key": key, "artifact_type": "utility_bill", "status": "received",
        "source": "email_attachment", "file_name": "manual.pdf", "verified": 1, "verified_by": "ops",
        "branch": "county_backup", "branch_note": "manual branch",
    })
    assert manual.status_code == 200, manual.text
    model.return_value = model_result(kinds=("water",))
    partial = create_analysis(client, key, body="Only water bill. " + BODY)
    response = apply_analysis(client, partial)
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == [{"artifact_type": "utility_bill", "reason": "already_received"}]
    artifact = {row["artifact_type"]: row for row in client.get(
        PROGRESS, headers=HEADERS, params={"conversation_key": key}).json()["artifacts"]}["utility_bill"]
    assert artifact["status"] == "received"
    assert artifact["verified"] == 1 and artifact["verified_by"] == "ops"
    assert artifact["branch"] == "county_backup" and artifact["branch_note"] == "manual branch"
    assert artifact["source"] == "email_attachment" and artifact["file_name"] == "manual.pdf"


def test_partial_water_bill_is_in_progress_and_keeps_manual_fields(system, monkeypatch):
    _, client, model = system
    key = "mail:1:thread-water"
    create_progress(client, key)
    manual = client.post(ARTIFACTS, headers=HEADERS, json={
        "conversation_key": key, "artifact_type": "utility_bill", "verified": 1, "verified_by": "ops",
    })
    assert manual.status_code == 200, manual.text
    model.return_value = model_result(kinds=("water",))
    analysis_id = create_analysis(client, key, body="Only water bill. " + BODY)
    response = apply_analysis(client, analysis_id)
    assert response.status_code == 200, response.text
    assert response.json()["applied"] == ["utility_bill"]
    artifact = {row["artifact_type"]: row for row in client.get(
        PROGRESS, headers=HEADERS, params={"conversation_key": key}).json()["artifacts"]}["utility_bill"]
    assert artifact["status"] == "in_progress"
    assert artifact["verified"] == 1 and artifact["verified_by"] == "ops"
    notes = json.loads(artifact["notes"])
    assert notes["observed_kinds"] == ["water"] and notes["missing_kinds"] == ["electricity"]


def test_mapping_missing_progress_and_auth_errors(system):
    app, client, _ = system
    unmapped = create_analysis(client, None)
    response = apply_analysis(client, unmapped)
    assert response.status_code == 409
    assert response.json()["status"] == "mapping_required"

    missing = create_analysis(client, "mail:9:missing")
    response = apply_analysis(client, missing)
    assert response.status_code == 404
    assert response.json()["status"] == "progress_missing"

    key = "mail:1:thread-errors"
    create_progress(client, key)
    mapped = create_analysis(client, key)
    assert client.post(f"{ANALYSIS}/{mapped}/progress", json={}).status_code == 401
    assert apply_analysis(client, "missing-id").status_code == 404
    assert apply_analysis(client, mapped, {"conversation_key": "mail:1:other"}).status_code == 400
    assert apply_analysis(client, mapped, {"unexpected": 1}).status_code == 400
    with app.state.runtime.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_case_progress").fetchone()["n"] == 1
        artifact = db.execute("SELECT status,source FROM rentflow_case_artifacts "
                              "WHERE conversation_key=? AND artifact_type='utility_bill'", (key,)).fetchone()
        assert artifact["status"] == "in_progress" and artifact["source"] == ""
