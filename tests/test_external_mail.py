"""Exercise the external mail contract without an SMTP or IMAP connection."""

import json
import os
from email.message import EmailMessage
from io import BytesIO
from unittest.mock import Mock

from email_system import auto_reply, create_app, worker
from email_system.db import get_db
from email_system.mailer import build_message


def test_inbound_webhook_accepts_authenticated_events_without_login(monkeypatch):
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "offline"})
    client = app.test_client()
    smtp = Mock(side_effect=AssertionError("Inbound events must not send mail"))
    monkeypatch.setattr(worker, "send_job", smtp)
    path = "/api/v1/integrations/webhooks/inbound"
    auth = {"X-API-Key": "offline"}
    event = {"source": "crm", "id": "evt-123", "type": "case.updated", "data": {"case_id": "case-42"}}
    assert client.post(path, json=event).status_code == 401
    assert client.post(path, json={"id": "evt-123"}, headers=auth).status_code == 400
    first = client.post(path, json=event, headers=auth)
    assert first.status_code == 202 and not first.json["duplicate"]
    repeated = client.post(path, json=event, headers=auth)
    assert repeated.status_code == 200 and repeated.json["duplicate"]
    conflict = client.post(path, json={**event, "data": {"case_id": "another"}}, headers=auth)
    assert conflict.status_code == 409
    large = client.post(path, json={**event, "data": {"text": "a" * (256 * 1024)}}, headers=auth)
    assert large.status_code == 413
    with app.context():
        db = get_db()
        saved = db.execute("SELECT * FROM inbound_webhook_events").fetchall()
        assert len(saved) == 1 and json.loads(saved[0]["payload_json"]) == event["data"]
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 0
    smtp.assert_not_called()


def test_external_inbound_and_attachments_without_custom_reply(monkeypatch):
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "offline",
                      "DATABASE_URL": os.getenv("MAILPILOT_EXTERNAL_TEST_DATABASE", ""),
                      "AUTO_REPLY_ENABLED": False, "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    client = app.test_client()
    auth = {"X-API-Key": "offline"}
    sent = []
    monkeypatch.setattr(worker, "send_job", lambda account, job: sent.append(build_message(account, job)[0]))
    local_reply = Mock(side_effect=AssertionError("Automatic reply is switched off"))
    monkeypatch.setattr(auto_reply, "send_job", local_reply)
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('test','local@example.com','smtp.example.com',587,'starttls','local','unused')""")
        db.execute("INSERT INTO integration_webhooks(url,events) VALUES('https://example.com/hook','*')")
        db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'customer@example.com' FROM knowledge_records")
        db.commit()
    created = client.post("/api/v1/integrations/send-jobs", headers=auth, json={
        "orchestration": "external", "external_case_id": "deal-14", "account_id": 1,
        "recipients": "customer@example.com", "subject": "Rental inquiry", "body": "Still available?",
    })
    assert created.status_code == 202, created.json
    assert worker.process_one(app)
    thread_key = sent[0]["Message-ID"]
    assert sent[0]["Auto-Submitted"] is None
    incoming = EmailMessage()
    incoming["From"] = "customer@example.com"
    incoming["Subject"] = "Re: Rental inquiry"
    incoming["Message-ID"] = "<incoming@example.com>"
    incoming["In-Reply-To"] = thread_key
    incoming["References"] = thread_key
    incoming.set_content("Available. Please see the attached invoice.")
    incoming.add_attachment(b"bill", maintype="application", subtype="pdf", filename="invoice.pdf")
    with app.context():
        db = get_db()
        account = db.execute("SELECT * FROM mail_accounts WHERE id=1").fetchone()
        assert auto_reply._handle_message(app, account, incoming.as_bytes(), "<incoming@example.com>") == 1
        assert auto_reply._handle_message(app, account, incoming.as_bytes(), "<incoming@example.com>") == 0
        event = json.loads(db.execute(
            "SELECT payload_json FROM integration_events WHERE event_type='customer.replied'"
        ).fetchone()["payload_json"])
        assert event["external_case_id"] == "deal-14"
        received = event["received_message_id"]
    local_reply.assert_not_called()
    assert len(sent) == 1
    path = f"/api/v1/integrations/inbound-messages/{received}"
    listed = client.get("/api/v1/integrations/inbound-messages", headers=auth)
    assert listed.json["next_after_id"] == received
    assert client.get(path).status_code == 401
    details = client.get(path, headers=auth).json["message"]
    assert "Available." in details["body"] and details["thread_key"] == thread_key
    attachment_id = details["attachments"][0]["id"]
    assert client.get(f"{path}/attachments/{attachment_id}", headers=auth).data == b"bill"

    upload = client.post(f"{path}/attachments", headers=auth, data={"file": (BytesIO(b"proof"), "proof.png")})
    assert upload.status_code == 201, upload.json
    reply_path = "/api/v1/integrations/conversations/reply"
    params = {"received_message_id": received, "thread_key": thread_key, "body": "Thank you.",
              "attachment_ids": [upload.json["attachment_id"]]}
    reply_auth = {**auth, "Idempotency-Key": "reply-14"}
    assert client.post(reply_path, json=params).status_code == 401
    assert client.post(reply_path, headers=reply_auth, json=params).status_code == 409
    control = "/api/v1/integrations/conversations/control"
    assert client.post(control, headers=auth, json={"thread_key": thread_key, "action": "pause"}).status_code == 200
    assert worker.process_one(app) is False
    assert client.post(control, headers=auth, json={"thread_key": thread_key, "action": "resume"}).status_code == 200
    assert worker.process_one(app) is False
    assert len(sent) == 1
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM auto_reply_threads").fetchone()["n"] == 1
        assert db.execute("SELECT COUNT(*) AS n FROM external_inbound").fetchone()["n"] == 1
        stale_job = db.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,external_case_id,external_thread_key)
               VALUES(1,'customer@example.com','Legacy reply','Old content',CURRENT_TIMESTAMP,'deal-14',?) RETURNING id""",
            (thread_key,),
        ).fetchone()["id"]
        db.commit()
        assert worker.process_one(app)
        stale_status = db.execute("SELECT status,error_message FROM mail_jobs WHERE id=?", (stale_job,)).fetchone()
        assert stale_status["status"] == "failed" and "RentFlow" in stale_status["error_message"]
        assert len(sent) == 1
    local_reply.assert_not_called()
