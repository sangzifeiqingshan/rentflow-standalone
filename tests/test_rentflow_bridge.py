"""Exercise the bundled RentFlow workflow using simulated model and SMTP calls."""

import json
from email.message import EmailMessage
from unittest.mock import Mock

import httpx

from email_system import auto_reply, create_app, rentflow, worker
from email_system.db import get_db
from email_system.mailer import PermanentDeliveryError, build_message
from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
from email_system.rentflow_agent import finance
from email_system.rentflow_agent.service import opening_message


def model_decision(reply, *, action="ask", audience="customer", updates=None):
    return {"reply": reply, "action": action, "audience": audience, "updates": updates or [],
            "confidence": 1, "reason": "test decision"}


def register_agent(db):
    db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'agent@example.com' FROM knowledge_records")


def test_rentflow_finance_reminder_and_screenshot_stay_out_of_customer_email(monkeypatch):
    app = create_app({"TESTING": True, "AUTO_REPLY_ALL_REGISTERED": False, "RENTFLOW_MANAGES_MAIL": True, "AUTO_REPLY_ENABLED": True,
                      "LLM_API_KEY": "offline", "INTEGRATION_API_KEY": "offline", "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    changes = [
        {"item": item, "status": "completed", "value": value, "evidence": evidence, "correction": False}
        for item, value, evidence in (
            ("quote", 4500, "USD 4500 per month"), ("rental", True, "available to rent"),
            ("bills", True, "provide utility bills"), ("video", True, "record a walkthrough"),
            ("door_sign_video", True, "record a walkthrough"),
            ("payment", "https://rent.example/pay", "https://rent.example/pay"),
        )
    ]
    changes[0]["status"] = "in_progress"
    llm = Mock(side_effect=[
        model_decision("Finance only", action="send_payment_reminder", audience="finance", updates=changes),
        model_decision("Finance only", action="send_payment_reminder", audience="finance", updates=[{
            "item": "door_sign_video", "status": "completed", "value": True,
            "evidence": "Yes, we can", "correction": False,
        }]),
    ])
    monkeypatch.setattr(OpenAICompatibleClient, "complete", llm)
    adapter = Mock(chat_id="finance-group", finance_open_ids={"authorized"})
    adapter.download_image.return_value = (b"mock screenshot", ".png")
    monkeypatch.setattr(finance, "_adapter", lambda: adapter)
    monkeypatch.setenv("FEISHU_BOT_WEBHOOK_URL", "https://feishu.example/mock")
    smtp = Mock()
    monkeypatch.setattr(worker, "send_job", smtp)
    monkeypatch.setattr(auto_reply, "send_job", smtp)
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('test','local@example.com','smtp.example.com',587,'starttls','test','unused')""")
        db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot)
                      VALUES(1,'agent@example.com','Test','Test',CURRENT_TIMESTAMP,?)""",
                   (json.dumps({"records": [{"code": "TEST-001"}]}),))
        register_agent(db)
        db.commit()
        assert worker.process_one(app)
        account = db.execute("SELECT * FROM mail_accounts").fetchone()
        root = smtp.call_args.args[1]["outbound_id"]
        incoming = EmailMessage()
        incoming["From"] = "agent@example.com"
        incoming["Subject"] = "Re: Rental inquiry"
        incoming["In-Reply-To"] = root
        incoming["Message-ID"] = "<finance-test@example.com>"
        incoming.set_content("It is available to rent at USD 4500 per month. We provide utility bills and can record a walkthrough. Rent is payable at https://rent.example/pay.")
        assert auto_reply._handle_message(app, account, incoming.as_bytes(), incoming["Message-ID"]) == 1
        assert auto_reply._handle_message(app, account, incoming.as_bytes(), incoming["Message-ID"]) == 0
        assert smtp.call_count == 2 and llm.call_count == 1
        question = smtp.call_args.args[1]
        assert question["reply_to_id"] == incoming["Message-ID"]
        assert "print our company name" in question["body"] and "storefront door" in question["body"]
        assert "record a short video" in question["body"]
        assert db.execute("SELECT count(*) FROM rentflow_finance_outbox").fetchone()[0] == 0
        recorded = json.loads(db.execute("SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
        assert recorded["statuses"]["video"] == "completed" and recorded["statuses"]["door_sign_video"] == "in_progress"
        incoming.replace_header("In-Reply-To", question["outbound_id"])
        incoming.replace_header("Message-ID", "<door-sign-agreed@example.com>")
        incoming.set_content("Yes, we can.")
        assert auto_reply._handle_message(app, account, incoming.as_bytes(), incoming["Message-ID"]) == 1
        assert smtp.call_count == 2 and llm.call_count == 2
        case_id = db.execute("SELECT case_id FROM rentflow_finance_cases").fetchone()["case_id"]
        assert db.execute("SELECT status FROM rentflow_finance_outbox").fetchone()["status"] == "pending"

    assert finance.deliver_one(app)
    assert not finance.deliver_one(app)
    adapter.payment_reminder.assert_called_once_with(case_id=case_id, property_id="TEST-001", rent="4500",
                                                    payment_method="https://rent.example/pay")
    base = {"chat_id": "finance-group", "sender_type": "user", "sender_open_id": "authorized"}
    reference = {**base, "message_id": "ref-1", "message_type": "text", "content": json.dumps({"text": case_id})}
    screenshot = {**base, "message_id": "image-1", "parent_id": "ref-1", "message_type": "image",
                  "content": json.dumps({"image_key": "mock-key"})}
    assert not finance.handle_event(app, adapter, {**reference, "sender_open_id": "unknown"})
    assert finance.handle_event(app, adapter, reference)
    assert not finance.handle_event(app, adapter, {**screenshot, "chat_id": "another-group"})
    assert finance.handle_event(app, adapter, screenshot)
    assert not finance.handle_event(app, adapter, screenshot)
    adapter.download_image.assert_called_once_with("image-1", "mock-key")
    assert finance.deliver_one(app)
    adapter.notify_receipt.assert_called_once()
    assert smtp.call_count == 2
    client = app.test_client()
    auth = {"X-API-Key": "offline"}
    receipt_id = client.get(f"/api/v1/integrations/rentflow/finance?case_id={case_id}", headers=auth).json["receipts"][0]["id"]
    download = f"/api/v1/integrations/rentflow/finance/receipts/{receipt_id}"
    assert client.get(download).status_code == 401
    assert client.get(download, headers=auth).data == b"mock screenshot"
    with app.context():
        state = json.loads(get_db().execute("SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
        assert state["statuses"]["payment_receipt"] == "completed"


def test_rentflow_case_runs_first_email_then_replies_in_same_thread(monkeypatch):
    app = create_app({"TESTING": True, "AUTO_REPLY_ALL_REGISTERED": False, "INTEGRATION_API_KEY": "test-key",
                      "LLM_API_KEY": "model-test", "AUTO_REPLY_ENABLED": False, "RENTFLOW_MANAGES_MAIL": True,
                      "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    client = app.test_client()
    auth = {"X-API-Key": "test-key"}
    model = Mock(side_effect=[
        httpx.ConnectError("test timeout"),
        model_decision("Would a corporate lease work?"),
        model_decision("Internal handoff", action="handoff"),
        {"reply": "Hello,\n\nUnderstood. Thank you for letting us know."},
    ])
    monkeypatch.setattr(OpenAICompatibleClient, "complete", model)
    sent = []
    monkeypatch.setattr(worker, "send_job", lambda account, job: sent.append(build_message(account, job)[0]))
    native_reply = Mock(side_effect=AssertionError("Native replies should not run for RentFlow cases"))
    monkeypatch.setattr(auto_reply, "send_job", native_reply)
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('test','local@example.com','smtp.example.com',587,'starttls','test','unused')""")
        db.commit()
        account = db.execute("SELECT * FROM mail_accounts").fetchone()

    path = "/api/v1/integrations/rentflow/cases"
    params = {"case_id": "case-42", "property_id": "demo-001", "account_id": 1,
              "recipient": "agent@example.com"}
    assert client.post(path, headers=auth, json=params).status_code == 202
    assert client.post(path, headers=auth, json=params).status_code == 202
    assert client.post(path, headers=auth, json={**params, "property_id": "another"}).status_code == 409
    assert rentflow.process_one(app)
    model.assert_not_called()
    assert worker.process_one(app)
    first_message = sent[0]

    def receive(parent, number, content):
        mail = EmailMessage()
        mail["From"] = "agent@example.com"
        mail["Message-ID"] = f"<{number}@agent.example.com>"
        mail["In-Reply-To"] = parent
        mail["Subject"] = "Re: Rental inquiry"
        mail.set_content(content)
        with app.context():
            return auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"]))

    assert receive(first_message["Message-ID"], 10, "Reply before registration.") == 1
    assert rentflow.process_one(app) is False
    model.assert_not_called()
    with app.context():
        db = get_db()
        assert db.execute("SELECT status FROM auto_reply_messages").fetchone() is None
        register_agent(db)
        db.commit()
    assert receive(first_message["Message-ID"], 1, "USD 1500 per month.") == 1
    assert receive(first_message["Message-ID"], 1, "USD 1500 per month.") == 0
    assert rentflow.process_one(app)
    assert worker.process_one(app) is False
    with app.context():
        db = get_db()
        db.execute("UPDATE rentflow_cases SET ready_at='2000-01-01 00:00:00'")
        db.commit()
    assert rentflow.process_one(app)
    assert model.call_args_list[0] == model.call_args_list[1]
    assert worker.process_one(app)
    assert sent[-1]["In-Reply-To"] == "<1@agent.example.com>"
    assert str(sent[-1]["From"]) == "local@example.com"
    assert str(sent[-1]["To"]) == "agent@example.com"
    assert "corporate lease" in sent[-1].get_content()
    assert receive(sent[-1]["Message-ID"], 2, "Please pause for now.") == 1
    assert rentflow.process_one(app)
    result = client.get(f"{path}/case-42", headers=auth).json["case"]
    assert result["state"] == "active" and result["thread_key"] == first_message["Message-ID"]
    assert worker.process_one(app)
    assert len(sent) == 3
    assert "Understood" in sent[-1].get_content()
    native_reply.assert_not_called()


def test_regular_mail_uses_rentflow_for_consecutive_inbound_turns(monkeypatch):
    app = create_app({"TESTING": True, "AUTO_REPLY_ALL_REGISTERED": False, "RENTFLOW_MANAGES_MAIL": True, "AUTO_REPLY_ENABLED": True,
                      "LLM_API_KEY": "model-test", "INTEGRATION_API_KEY": "test-key",
                      "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    clarification_question = "Could you confirm whether you mean the property is available to rent?"
    ambiguous = model_decision("Unverified rental confirmation", updates=[{
        "item": "rental", "status": "completed", "value": True,
        "evidence": "Maybe", "correction": False,
    }])
    ambiguous.update(confidence=0.25, clarification_question=clarification_question)
    model = Mock(side_effect=[
        model_decision("Could you confirm whether it can be rented?", updates=[{
            "item": "quote", "status": "completed", "value": 1500,
            "evidence": "1500 per month", "correction": False,
        }]),
        ambiguous,
        model_decision("Can you issue separate utility bills?", updates=[{
            "item": "rental", "status": "completed", "value": True,
            "evidence": "it is available", "correction": False,
        }]),
        model_decision("", action="none", audience="none"),
        model_decision("Internal handoff", action="handoff"),
        {"reply": "Hello,\n\nUnderstood. Thank you for letting us know."},
    ])
    monkeypatch.setattr(OpenAICompatibleClient, "complete", model)
    sent = []

    def deliver(account, job):
        sent.append(build_message(account, job)[0])

    monkeypatch.setattr(worker, "send_job", deliver)
    monkeypatch.setattr(auto_reply, "send_job", deliver)
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('test','local@example.com','smtp.example.com',587,'starttls','test','unused')""")
        register_agent(db)
        account = db.execute("SELECT * FROM mail_accounts").fetchone()
        db.commit()
        client = app.test_client()
        auth = {"X-API-Key": "test-key"}
        submitted = client.post("/api/v1/integrations/send-jobs", headers=auth, json={
            "account_id": 1, "recipients": "agent@example.com", "body": "Old MailPilot opening",
            "subject": "Old topic", "is_html": True, "orchestration": "external", "external_case_id": "crm-1",
            "knowledge_snapshot": {"records": [{"address": "88 Market Street"}]},
        })
        assert submitted.status_code == 202
        assert client.post("/api/v1/integrations/conversations/reply", headers=auth, json={}).status_code == 409
        assert worker.process_one(app)
        assert sent[0]["Subject"].startswith("Rental inquiry: 88 Market Street [MP-")
        assert sent[0].get_content_type() == "text/plain"
        assert sent[0].get_content().strip() == opening_message()
        model.assert_not_called()

        def receive(parent, index, body):
            mail = EmailMessage()
            mail["From"] = "agent@example.com"
            mail["Message-ID"] = f"<{index}@agent.example.com>"
            mail["In-Reply-To"] = parent
            mail["Subject"] = "Re: Regular inquiry"
            mail.set_content(body)
            return auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"]))

        assert receive(sent[-1]["Message-ID"], 1, "1500 per month") == 1
        assert sent[-1]["In-Reply-To"] == "<1@agent.example.com>"
        assert "official business address" in str(model.call_args.args[0])
        assert client.get("/api/v1/integrations/inbound-messages", headers=auth).json["messages"][0]["external_case_id"] == "crm-1"
        assert receive(sent[-1]["Message-ID"], 2, "Maybe") == 1
        clarification = sent[-1]
        assert clarification["In-Reply-To"] == "<2@agent.example.com>"
        assert sent[0]["Message-ID"] in clarification["References"]
        assert clarification_question in clarification.get_content()
        assert "Unverified rental confirmation" not in clarification.get_content()
        assert str(clarification["From"]) == "local@example.com"
        state = json.loads(db.execute("SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
        assert state["last_action"] == "clarify" and state["statuses"]["quote"] == "completed"
        assert state["statuses"]["rental"] == "pending"
        thread = db.execute("SELECT state,expected_id FROM auto_reply_threads").fetchone()
        assert thread["state"] == "waiting_customer" and thread["expected_id"] == clarification["Message-ID"]
        assert receive(clarification["Message-ID"], 2, "Maybe") == 0
        assert worker.process_one(app) is False
        assert model.call_count == 2 and len(sent) == 3

        assert receive(clarification["Message-ID"], 3, "Yes, it is available") == 1
        assert "1500 per month" in str(model.call_args.args[0])
        assert clarification_question in str(model.call_args.args[0])
        assert "utility bills" in sent[-1].get_content()
        assert receive(sent[-1]["Message-ID"], 4, "Noted") == 1
        assert receive(sent[-1]["Message-ID"], 5, "Please pause for now") == 1
        assert model.call_count == 6 and len(sent) == 5
        assert db.execute("SELECT state FROM auto_reply_threads").fetchone()["state"] == "waiting_customer"


def test_rentflow_case_can_reply_to_new_mail_after_a_rejected_delivery(monkeypatch):
    app = create_app({"TESTING": True, "AUTO_REPLY_ALL_REGISTERED": False, "LLM_API_KEY": "model-test", "INTEGRATION_API_KEY": "test-key",
                      "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    monkeypatch.setattr(OpenAICompatibleClient, "complete", Mock(return_value=model_decision("Could you confirm?")))
    captured = []
    outcomes = iter((True, False, True))

    def submit(account, job):
        if not next(outcomes):
            raise PermanentDeliveryError("SMTP rejected this message")
        captured.append(build_message(account, job)[0])

    monkeypatch.setattr(worker, "send_job", submit)
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('test','local@example.com','smtp.example.com',587,'starttls','test','unused')""")
        register_agent(db)
        db.commit()
        account = db.execute("SELECT * FROM mail_accounts").fetchone()
        client = app.test_client()
        assert client.post("/api/v1/integrations/rentflow/cases", headers={"X-API-Key": "test-key"}, json={
            "case_id": "recover-case", "property_id": "demo-001", "account_id": 1, "recipient": "agent@example.com",
        }).status_code == 202
        assert rentflow.process_one(app) and worker.process_one(app)
        root = captured[0]["Message-ID"]

        def receive(number):
            msg = EmailMessage()
            msg["From"] = "agent@example.com"
            msg["Subject"] = "Re: Rental inquiry"
            msg["In-Reply-To"] = root
            msg["Message-ID"] = f"<{number}@agent.example.com>"
            msg.set_content(f"New rental update {number}")
            return auto_reply._handle_message(app, account, msg.as_bytes(), msg["Message-ID"])

        assert receive(1) and rentflow.process_one(app) and worker.process_one(app)
        assert db.execute("SELECT status FROM mail_jobs ORDER BY id DESC LIMIT 1").fetchone()["status"] == "failed"
        assert receive(2) and rentflow.process_one(app) and worker.process_one(app)
        assert len(captured) == 2 and captured[-1]["In-Reply-To"] == "<2@agent.example.com>"
