"""Progress projection tables and integration endpoints for the progress bar."""

import json

import pytest

from asgi import create_app
from fastapi.testclient import TestClient
from email_system.db import get_db
from email_system.rentflow_progress import (
    ARTIFACT_TYPES, STAGE_KEYS, ProgressError, apply_turn, get_progress,
)


@pytest.fixture()
def app(tmp_path):
    return create_app({
        "TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
        "DATABASE": str(tmp_path / "progress.sqlite3"), "INTEGRATION_API_KEY": "test-key",
    })


@pytest.fixture()
def client(app):
    with TestClient(app) as client:
        yield client


HEADERS = {"X-API-Key": "test-key"}


def _statuses(**overrides):
    statuses = {
        "quote": "pending", "rental": "pending", "guarantee": "pending", "bills": "pending",
        "video": "pending", "door_sign_video": "pending", "tip_bills": "pending",
        "tip_video": "pending", "payment": "pending", "payment_receipt": "pending",
    }
    statuses.update(overrides)
    return statuses


def _turn(message_key="1", turn_version=1, statuses=None, facts=None, **extra):
    payload = {
        "conversation_key": "case:RF-TEST0001",
        "message_key": message_key,
        "turn_version": turn_version,
        "case_id": "RF-TEST0001",
        "property_id": "P-1",
        "account_id": 1,
        "recipient": "agent@example.com",
        "speaker": "customer",
        "action": "ask",
        "audience": "customer",
        "confidence": 0.9,
        "reason": "simulation",
        "statuses": _statuses() if statuses is None else statuses,
        "facts": facts or {},
    }
    payload.update(extra)
    return payload


def _artifacts(body):
    return {row["artifact_type"]: row for row in body["artifacts"]}


def test_progress_tables_created_on_startup(app):
    with app.state.runtime.context():
        db = get_db()
        tables = {row["name"] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'rentflow_case_%'")}
        assert {"rentflow_case_progress", "rentflow_case_artifacts",
                "rentflow_case_progress_events"} <= tables


def test_submit_turn_derives_stage_and_tip_branch(client):
    response = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=_statuses(quote="completed", rental="completed", bills="in_progress",
                           tip_bills="in_progress"),
        facts={"quote": 3200, "rental": True, "bills": "declined"},
        updates=[
            {"item": "bills", "status": "in_progress", "value": "declined",
             "evidence": "I'd rather not share the bills", "correction": False},
            {"item": "tip_bills", "status": "in_progress", "value": None,
             "evidence": "I'd rather not share the bills", "correction": False},
        ],
    ), headers=HEADERS)
    assert response.status_code == 200, response.json()
    body = response.json()
    progress = body["progress"]
    assert progress["current_stage"] == "bills"
    assert progress["overall_status"] == "active"
    assert progress["progress_percent"] == 36
    assert progress["statuses"]["tip_bills"] == "in_progress"
    assert progress["facts"]["quote"] == 3200
    artifacts = _artifacts(body)
    assert set(artifacts) == set(ARTIFACT_TYPES)
    for artifact_type in ("utility_bill", "internet_bill", "garbage_bill"):
        assert artifacts[artifact_type]["branch"] == "tip_required"
        assert artifacts[artifact_type]["status"] == "in_progress"
        assert artifacts[artifact_type]["tip_status"] == "negotiating"
        assert artifacts[artifact_type]["stage"] == "bills"


def test_tip_negotiation_agreed_and_two_video_fields(client):
    first = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="1", turn_version=1,
        statuses=_statuses(quote="completed", rental="completed", bills="completed",
                           video="in_progress", tip_video="in_progress"),
        facts={"quote": 3200, "rental": True, "video": "fee_requested", "tip_video": 50},
    ), headers=HEADERS)
    assert first.status_code == 200
    artifacts = _artifacts(first.json())
    assert artifacts["video"]["branch"] == "tip_negotiating"
    assert artifacts["video"]["tip_amount"] == 50
    assert artifacts["door_sign_video"]["status"] == "pending"

    second = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="2", turn_version=2,
        statuses=_statuses(quote="completed", rental="completed", bills="completed",
                           video="completed", tip_video="completed", door_sign_video="in_progress"),
        facts={"quote": 3200, "rental": True, "tip_video": 50},
    ), headers=HEADERS)
    assert second.status_code == 200
    body = second.json()
    artifacts = _artifacts(body)
    assert artifacts["video"]["branch"] == "tip_agreed"
    assert artifacts["video"]["tip_status"] == "agreed"
    # Door-sign filming shares tip_video, so an agreed video compensation also covers it.
    assert artifacts["door_sign_video"]["branch"] == "tip_agreed"
    assert artifacts["door_sign_video"]["tip_status"] == "agreed"
    assert artifacts["door_sign_video"]["status"] == "in_progress"

    view = client.get("/api/v1/integrations/rentflow/progress?conversation_key=case:RF-TEST0001",
                      headers=HEADERS).json()
    stage_map = {row["stage"]: row["status"] for row in view["stages"]}
    assert stage_map["video"] == "completed"
    assert stage_map["door_sign"] == "in_progress"
    assert [row["stage"] for row in view["stages"]] == list(STAGE_KEYS)


def test_stages_advance_serially_and_later_stages_stay_pending(client):
    first = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="serial-1", turn_version=1,
        statuses=_statuses(quote="completed", rental="completed", bills="in_progress",
                           video="in_progress", door_sign_video="in_progress", tip_video="in_progress"),
        facts={"quote": 3200, "rental": True, "video": "hesitant"},
    ), headers=HEADERS)
    assert first.status_code == 200, first.json()
    body = first.json()
    progress = body["progress"]
    assert progress["current_stage"] == "bills"
    assert progress["progress_percent"] == 36
    assert progress["statuses"]["bills"] == "in_progress"
    assert progress["statuses"]["video"] == "pending"
    assert progress["statuses"]["door_sign_video"] == "pending"
    assert progress["statuses"]["tip_video"] == "pending"
    stages = {row["stage"]: row["status"] for row in client.get(
        "/api/v1/integrations/rentflow/progress?case_id=RF-TEST0001", headers=HEADERS).json()["stages"]}
    assert stages["quote"] == "completed" and stages["rental_guarantee"] == "completed"
    assert stages["bills"] == "in_progress"
    assert all(stages[stage] == "pending" for stage in ("video", "door_sign", "payment", "receipt"))
    artifacts = _artifacts(body)
    assert artifacts["video"]["status"] == "pending"
    assert artifacts["door_sign_video"]["status"] == "pending"

    second = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="serial-2", turn_version=2,
        statuses=_statuses(quote="completed", rental="completed", bills="completed",
                           video="in_progress", door_sign_video="in_progress"),
        facts={"quote": 3200, "rental": True},
    ), headers=HEADERS)
    assert second.status_code == 200
    body = second.json()
    progress = body["progress"]
    assert progress["current_stage"] == "video"
    assert progress["progress_percent"] == 50
    assert progress["statuses"]["video"] == "in_progress"
    assert progress["statuses"]["door_sign_video"] == "pending"
    stages = {row["stage"]: row["status"] for row in client.get(
        "/api/v1/integrations/rentflow/progress?case_id=RF-TEST0001", headers=HEADERS).json()["stages"]}
    assert stages["video"] == "in_progress" and stages["door_sign"] == "pending"


def test_blocked_bills_and_county_backup_manual_update(client):
    response = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=_statuses(quote="completed", rental="completed", bills="blocked", tip_bills="blocked"),
        facts={"quote": 3200, "rental": True, "bills": "declined"},
        action="handoff", handoff="对方拒绝出示账单",
    ), headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["progress"]["overall_status"] == "handoff"
    assert body["progress"]["stage_status"] == "handoff"
    assert body["progress"]["handoff_reason"] == "对方拒绝出示账单"
    artifacts = _artifacts(body)
    assert artifacts["utility_bill"]["branch"] == "refused_even_with_tip"
    assert artifacts["utility_bill"]["status"] == "blocked"
    assert artifacts["utility_bill"]["tip_status"] == "refused"

    update = client.post("/api/v1/integrations/rentflow/progress/artifacts", json={
        "conversation_key": "case:RF-TEST0001",
        "artifact_type": "utility_bill",
        "branch": "county_backup",
        "branch_note": "房东拒绝，拿租房证明去国土局查材料",
        "status": "in_progress",
        "source": "manual",
        "actor": "manual",
    }, headers=HEADERS)
    assert update.status_code == 200, update.json()
    assert update.json()["artifact"]["branch"] == "county_backup"

    # A later recognition turn must not overwrite the manual county_backup branch.
    follow = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="2", turn_version=2,
        statuses=_statuses(quote="completed", rental="completed", bills="blocked", tip_bills="blocked"),
        facts={"quote": 3200, "rental": True, "bills": "declined"},
    ), headers=HEADERS)
    assert _artifacts(follow.json())["utility_bill"]["branch"] == "county_backup"


def test_received_artifact_is_not_regressed_by_later_turn(client):
    client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=_statuses(quote="completed", rental="completed", bills="in_progress"),
        facts={"quote": 3200, "rental": True},
    ), headers=HEADERS)
    received = client.post("/api/v1/integrations/rentflow/progress/artifacts", json={
        "conversation_key": "case:RF-TEST0001", "artifact_type": "internet_bill",
        "status": "received", "source": "email_attachment", "file_name": "internet.pdf",
        "verified": 1, "verified_by": "ops",
    }, headers=HEADERS)
    assert received.status_code == 200
    artifact = received.json()["artifact"]
    assert artifact["status"] == "received" and artifact["received_at"]
    assert artifact["file_name"] == "internet.pdf" and artifact["verified"] == 1

    later = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="2", turn_version=2,
        statuses=_statuses(quote="completed", rental="completed", bills="completed"),
        facts={"quote": 3200, "rental": True},
    ), headers=HEADERS)
    artifacts = _artifacts(later.json())
    assert artifacts["internet_bill"]["status"] == "received"
    assert artifacts["internet_bill"]["file_name"] == "internet.pdf"
    assert artifacts["utility_bill"]["status"] == "in_progress"


def test_payment_skipped_marks_receipt_not_required_and_full_progress(client):
    statuses = _statuses(quote="completed", rental="completed", bills="completed", video="completed",
                         door_sign_video="completed", payment="completed")
    response = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=statuses, facts={"quote": 3200, "rental": True, "payment": "skipped"},
        action="done", completed=True,
    ), headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["progress"]["current_stage"] == "completed"
    assert body["progress"]["overall_status"] == "completed"
    assert body["progress"]["progress_percent"] == 100
    view = client.get("/api/v1/integrations/rentflow/progress?case_id=RF-TEST0001", headers=HEADERS).json()
    stages = {row["stage"]: row["status"] for row in view["stages"]}
    assert stages["payment"] == "completed" and stages["receipt"] == "not_required"


def test_message_key_idempotency_and_version_conflict(client):
    payload = _turn(message_key="m-1", turn_version=3,
                    statuses=_statuses(quote="completed"), facts={"quote": 3200})
    first = client.post("/api/v1/integrations/rentflow/progress/turns", json=payload,
                        headers={**HEADERS, "Idempotency-Key": "turn-1"})
    assert first.status_code == 200
    replay = client.post("/api/v1/integrations/rentflow/progress/turns", json=payload,
                         headers={**HEADERS, "Idempotency-Key": "turn-1"})
    assert replay.status_code in (200, 202)
    assert replay.json()["progress"]["state_version"] == 3
    same_message = client.post("/api/v1/integrations/rentflow/progress/turns", json=payload, headers=HEADERS)
    assert same_message.status_code == 200
    stale = client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        message_key="m-2", turn_version=2, statuses=_statuses(quote="completed"), facts={"quote": 3200},
    ), headers=HEADERS)
    assert stale.status_code == 409
    conflict = client.post("/api/v1/integrations/rentflow/progress/turns",
                           json={**payload, "reason": "changed"},
                           headers={**HEADERS, "Idempotency-Key": "turn-1"})
    assert conflict.status_code == 409


def test_validation_auth_events_and_not_found(client):
    assert client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn()).status_code == 401
    assert client.post("/api/v1/integrations/rentflow/progress/turns", json={"statuses": "bad"},
                       headers=HEADERS).status_code == 400
    assert client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=_statuses(quote="unknown")), headers=HEADERS).status_code == 400
    assert client.get("/api/v1/integrations/rentflow/progress", headers=HEADERS).status_code == 400
    assert client.get("/api/v1/integrations/rentflow/progress?case_id=missing",
                      headers=HEADERS).status_code == 404
    assert client.post("/api/v1/integrations/rentflow/progress/artifacts", json={
        "conversation_key": "case:missing", "artifact_type": "video", "status": "received",
    }, headers=HEADERS).status_code == 404

    client.post("/api/v1/integrations/rentflow/progress/turns", json=_turn(
        statuses=_statuses(quote="completed", rental="in_progress"),
        facts={"quote": 3200, "rental": False},
        updates=[{"item": "rental", "status": "in_progress", "value": False,
                  "evidence": "Not willing to rent", "correction": False}],
    ), headers=HEADERS)
    events = client.get(
        "/api/v1/integrations/rentflow/progress/events?conversation_key=case:RF-TEST0001",
        headers=HEADERS).json()["events"]
    assert events and any(event["item"] == "rental" for event in events)
    assert all(json.loads(json.dumps(event)) for event in events)


def test_rental_guarantee_stage_and_internal_apply(app):
    with app.state.runtime.context():
        db = get_db()
        from email_system.db import begin_write
        begin_write(db)
        view = apply_turn(db, _turn(
            statuses=_statuses(quote="completed", rental="in_progress", guarantee="in_progress"),
            facts={"quote": 3200, "rental": False},
        ))
        db.commit()
        assert view["progress"]["current_stage"] == "rental_guarantee"
        stages = {row["stage"]: row["status"] for row in view["stages"]}
        assert stages["rental_guarantee"] == "in_progress"
        with pytest.raises(ProgressError):
            apply_turn(db, _turn(turn_version=0))
        assert get_progress(db, conversation_key="case:RF-TEST0001")["progress"]["state_version"] == 1


def test_progress_endpoints_are_native_and_do_not_enqueue_or_send_mail(app, client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Progress endpoints must not run mail or model workflows')
    monkeypatch.setattr('email_system.mailer.send_job', forbidden)
    monkeypatch.setattr('email_system.auto_reply.poll_all_accounts', forbidden)
    paths={route.path:route.methods for route in app.routes if getattr(route,'methods',None)}
    for suffix,method in [('/turns','post'),('','get'),('/events','get'),('/artifacts','post')]:
        assert method.upper() in paths['/api/v1/integrations/rentflow/progress'+suffix]
    payload=_turn(statuses=_statuses(quote='completed'),facts={'quote':3200})
    assert client.post('/api/v1/integrations/rentflow/progress/turns',json=payload,headers=HEADERS).status_code==200
    assert client.post('/api/v1/integrations/rentflow/progress/artifacts',json={
        'conversation_key':'case:RF-TEST0001','artifact_type':'video','status':'received',
        'source':'email_attachment','file_name':'mock-video.mp4'},headers=HEADERS).status_code==200
    with app.state.runtime.context():
        db=get_db()
        assert db.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n']==0
        assert db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages').fetchone()['n']==0
        assert 'mail_worker' not in app.state.runtime.extensions
