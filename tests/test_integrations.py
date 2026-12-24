"""Test internal Q&A storage, integration controls, and webhook delivery offline."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from email_system import create_app, knowledge
from email_system.db import get_db
from email_system.events import deliver_one, enqueue_event
from email_system.worker import refresh_job_knowledge


def test_first_model_email_normalizes_closing(monkeypatch):
    app = create_app({"TESTING": True, "LLM_ENABLED": True, "LLM_GENERATE_BODY": True,
                      "LLM_API_KEY": "offline-key"})
    monkeypatch.setattr(knowledge, "_llm_json_request", lambda _request: {
        "choices": [{"message": {"content": "请问房源还在吗？\n多谢您帮忙确认。\n此致敬礼"}}]
    })
    with app.context():
        assert knowledge.generate_email_body("a@example.com", [], "旧模板") == "请问房源还在吗？\n多谢您帮忙确认。"


def test_qa_import_idempotency_update_and_restore():
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "test-key"})
    client = app.test_client()
    headers = {"X-API-Key": "test-key", "Idempotency-Key": "qa-1"}
    first = {"mode": "append", "records": [{"external_id": "policy-1", "question": "押金多少", "answer": "一月"}]}
    assert client.post("/api/integrations/internal-qa", json=first, headers=headers).json["version"] == 1
    assert client.post("/api/integrations/internal-qa", json=first, headers=headers).json["version"] == 1
    changed = {"mode": "append", "records": [{"external_id": "policy-1", "question": "押金多少", "answer": "两月"}]}
    assert client.post("/api/integrations/internal-qa", json=changed, headers=headers).status_code == 409
    assert client.post("/api/integrations/internal-qa", json=changed,
                       headers={"X-API-Key": "test-key"}).json["version"] == 2
    unchanged = client.post("/api/integrations/internal-qa", json=changed,
                            headers={"X-API-Key": "test-key"}).json
    assert unchanged["imported"] == 0 and unchanged["version"] == 2
    rows = client.get("/api/integrations/internal-qa", headers=headers).json["records"]
    assert len(rows) == 1 and rows[0]["answer"] == "两月"
    backups = client.get("/api/integrations/internal-qa/backups", headers=headers).json["backups"]
    assert client.post(f"/api/integrations/internal-qa/backups/{backups[0]['id']}/restore",
                       headers=headers).json["restored"] == 1
    rows = client.get("/api/integrations/internal-qa", headers=headers).json["records"]
    assert rows[0]["answer"] == "一月"


def test_external_project_can_create_and_control_jobs(monkeypatch):
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "test-key"})
    client = app.test_client()
    headers = {"X-API-Key": "test-key", "Idempotency-Key": "send-1"}
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('a','sender@example.com','smtp.example.com',587,'starttls','sender','secret')")
        db.commit()
    payload = {"account_id": 1, "recipients": "customer@example.com", "subject": "咨询", "body": "您好"}
    response = client.post("/api/v1/integrations/send-jobs", json=payload, headers=headers)
    assert response.status_code == 202, response.get_json()
    job_id = response.json["job_ids"][0]
    assert client.post("/api/v1/integrations/send-jobs", json=payload, headers=headers).json["job_ids"] == [job_id]
    assert client.get(f"/api/v1/integrations/send-jobs/{job_id}", headers=headers).json["job"]["status"] == "queued"
    with app.context():
        db = get_db()
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(1,'thread-1','customer@example.com','x','waiting_customer')")
        db.commit()
    control = client.post("/api/v1/integrations/conversations/control", headers={"X-API-Key": "test-key"},
                          json={"thread_key": "thread-1", "action": "pause"})
    assert control.status_code == 200 and control.json["state"] == "paused"
    assert client.post("/api/v1/integrations/webhooks", headers={"X-API-Key": "test-key"},
                       json={"url": "https://example.com/hooks", "events": ["mail.sent"]}).status_code == 201


def test_send_job_invalid_payload_and_concurrent_idempotency():
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "test-key",
                      "INTEGRATION_SEND_REQUESTS_PER_MINUTE": 1})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('a','sender@example.com','smtp.example.com',587,'starttls','sender','secret')")
        db.commit()
    headers = {"X-API-Key": "test-key", "Idempotency-Key": "concurrent-1"}
    payload = {"account_id": 1, "recipients": "customer@example.com", "subject": "Inquiry", "body": "Hello"}
    with app.test_client() as client:
        assert client.post("/api/v1/integrations/send-jobs", json={**payload, "recipients": ["customer@example.com"]},
                           headers=headers).status_code == 400
        assert client.post("/api/v1/integrations/send-jobs", json={**payload, "cc": "bad"},
                           headers=headers).status_code == 400
        assert client.post("/api/v1/integrations/send-jobs", json={**payload, "subject": "bad\nheader"},
                           headers=headers).status_code == 400
        assert client.post("/api/v1/integrations/send-jobs", json={**payload, "recipients": "a@x.test\r\nBcc: b@y.test"},
                           headers=headers).status_code == 400
        assert client.post("/api/v1/integrations/webhooks", json={"url": "https://127.0.0.1:9/"},
                           headers=headers).status_code == 400
        assert client.post("/api/v1/integrations/conversations/control", json={"account_id": "bad", "thread_key": "x", "action": "pause"},
                           headers=headers).status_code == 400

    def submit(_):
        with app.test_client() as client:
            return client.post("/api/v1/integrations/send-jobs", json=payload, headers=headers).get_json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert results[0]["job_ids"] == results[1]["job_ids"]
    with app.test_client() as client:
        result = client.post("/api/v1/integrations/send-jobs", json=payload,
                             headers={**headers, "Idempotency-Key": "new-request"})
        assert result.status_code == 429
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 1
        assert get_db().execute("SELECT job_count FROM integration_send_audit").fetchone()["job_count"] == 1


def test_webhook_delivery_retry_then_success(monkeypatch):
    from email_system import events

    app = create_app({"TESTING": True})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO integration_webhooks(url,events,secret) VALUES('https://example.com/hook','mail.sent','shared-secret')")
        enqueue_event(db, "mail.sent", {"job_id": 7})
        db.commit()
    failed = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(events, "post_webhook", failed)
    assert deliver_one(app)
    with app.context():
        db = get_db()
        row = db.execute("SELECT status,attempts FROM integration_deliveries").fetchone()
        assert row["status"] == "queued" and row["attempts"] == 1
        db.execute("UPDATE integration_deliveries SET next_attempt_at='2000-01-01 00:00:00'")
        db.commit()
    successful = Mock()
    monkeypatch.setattr(events, "post_webhook", successful)
    assert deliver_one(app)
    assert successful.call_args.args[2]["X-MailPilot-Signature"]
    with app.context():
        assert get_db().execute("SELECT status FROM integration_deliveries").fetchone()["status"] == "delivered"


def test_webhook_rechecks_resolved_destination(monkeypatch):
    from email_system import events

    monkeypatch.setattr(events.socket, "getaddrinfo", lambda *args, **kwargs: [
        (events.socket.AF_INET, events.socket.SOCK_STREAM, events.socket.IPPROTO_TCP, "", ("10.0.0.5", 443)),
    ])
    blocked_socket = Mock(side_effect=AssertionError("Must reject private IP before opening a socket"))
    monkeypatch.setattr(events.socket, "socket", blocked_socket)
    try:
        events.post_webhook("https://example.com/hook", b"{}", {})
    except ValueError:
        pass
    else:
        raise AssertionError("Private DNS result was accepted")
    blocked_socket.assert_not_called()


def test_pending_job_uses_snapshot_after_replace():
    app = create_app({"TESTING": True})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('a','sender@example.com','smtp.example.com',587,'starttls','sender','secret')")
        db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,template_subject,
                   template_body,knowledge_required,knowledge_snapshot) VALUES(1,'customer@example.com','old','old',
                   '2030-01-01 00:00:00','{{地址}}','租金 {{价格}}',1,?)""",
                   (json.dumps({"email": "customer@example.com", "records": [{"address": "Main St", "price": "$1000"}]}),))
        db.commit()
        job = db.execute("SELECT * FROM mail_jobs").fetchone()
        refreshed = refresh_job_knowledge(db, job)
        assert refreshed["subject"] == "Main St" and refreshed["body"] == "租金 $1000"
