"""Auto-projection of stored RentFlow turns and finance events into progress tables."""

import json
from unittest.mock import Mock

from email_system import create_app, rentflow_progress_sync
from email_system.db import get_db
from email_system.rentflow_agent import finance
from email_system.rentflow_agent.service import run_turn
from email_system.rentflow_progress import apply_turn as real_apply_turn, get_progress, update_artifact
from email_system.rentflow_progress_sync import project_turn_safely, sync_progress


def app_context(app):
    return (getattr(app, "context", None) or app.app_context)()


def make_app(tmp_path):
    return create_app({
        "TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
        "DATABASE": str(tmp_path / "progress_sync.sqlite3"),
        "LLM_API_KEY": "simulation", "INTEGRATION_API_KEY": "test-key",
        "AUTO_REPLY_ALL_REGISTERED": False, "RENTFLOW_MANAGES_MAIL": True,
        "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0,
    })


def statuses(**overrides):
    values = {item: "pending" for item in (
        "quote", "rental", "guarantee", "bills", "video", "door_sign_video",
        "tip_bills", "tip_video", "payment", "payment_receipt")}
    values.update(overrides)
    return values


def seed_account(db):
    db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                  VALUES('test','local@example.com','smtp.example.com',587,'starttls','test','unused')""")


def seed_inbound(db, message_key, thread_key, sender="agent@example.com"):
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status) "
               "VALUES(1,?,?,?,'received')", (message_key, thread_key, sender))


def decision_complete(*turns):
    pending = iter(turns)

    def complete(messages):
        item, value, evidence = next(pending)
        return {"reply": "Hello,\n\nThank you for confirming. Is the space still available?",
                "action": "ask", "audience": "customer",
                "updates": [{"item": item, "value": value, "status": "completed",
                             "evidence": evidence, "correction": False}],
                "confidence": 1, "reason": "simulation"}

    return Mock(side_effect=complete)


def test_run_turn_projects_progress_and_replay_is_idempotent(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    monkeypatch.setattr(
        "email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete",
        decision_complete(("quote", 3200, "USD 3200 per month"),
                          ("rental", True, "We are willing to rent to you.")),
    )
    key = "mail:1:thread-1"
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "m-1", "thread-1")
        seed_inbound(db, "m-2", "thread-1")
        db.commit()

        result = run_turn(app, db, key, "m-1", "P-1", "The rent is USD 3200 per month.", [])
        assert result["action"] == "send_email"
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row is not None
        assert row["account_id"] == 1 and row["recipient"] == "agent@example.com"
        assert row["current_stage"] == "rental_guarantee"
        assert row["quote_status"] == "completed" and row["rental_status"] == "pending"
        assert row["quote_amount"] == 3200
        assert row["progress_percent"] == 14
        assert row["next_item"] == "rental"
        assert row["state_version"] == 1

        events = [dict(event) for event in db.execute(
            "SELECT * FROM rentflow_case_progress_events WHERE conversation_key=? ORDER BY id", (key,))]
        quote_events = [event for event in events if event["item"] == "quote"]
        assert len(quote_events) == 1
        assert quote_events[0]["event_type"] == "status_changed"
        assert quote_events[0]["old_status"] == "pending"
        assert quote_events[0]["new_status"] == "completed"
        assert quote_events[0]["evidence"] == "USD 3200 per month"
        assert quote_events[0]["actor"] == "ai"

        replay = run_turn(app, db, key, "m-1", "P-1", "The rent is USD 3200 per month.", [])
        assert replay == result
        assert db.execute("SELECT state_version FROM rentflow_case_progress WHERE conversation_key=?",
                          (key,)).fetchone()["state_version"] == 1
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_case_progress_events WHERE conversation_key=?",
                          (key,)).fetchone()["n"] == len(events)

        second = run_turn(app, db, key, "m-2", "P-1", "We are willing to rent to you.", [])
        assert second["action"] == "send_email"
        progressed = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert progressed["rental_status"] == "completed"
        assert progressed["current_stage"] == "bills"
        assert progressed["progress_percent"] == 29
        assert progressed["state_version"] == 2
        rental_event = db.execute(
            "SELECT * FROM rentflow_case_progress_events WHERE conversation_key=? AND item='rental' "
            "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        assert rental_event["evidence"] == "We are willing to rent to you."
        assert rental_event["old_status"] == "pending" and rental_event["new_status"] == "completed"


def test_raw_turn_with_noisy_facts_is_normalized_before_projection(tmp_path):
    app = make_app(tmp_path)
    key = "mail:1:thread-raw"
    state = {
        "property_id": "P-RAW",
        "statuses": statuses(quote="completed", rental="completed", guarantee="completed",
                             bills="completed", video="completed", door_sign_video="completed",
                             tip_video="in_progress", payment="completed"),
        "facts": {"quote": "3,200", "rental": "yes", "bills": True, "video": "fee_requested",
                  "tip_video": 50, "payment": "skipped"},
        "history": [], "events": [], "last_action": "done", "last_audience": "customer", "handoff": "",
    }
    result = {"action": "none", "reply": "", "handoff": False, "completed": True, "reason": ""}
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "raw-1", "thread-raw", "raw@example.com")
        db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) "
                   "VALUES(?,?,?,?,?)",
                   (key, "raw-1", 1, json.dumps(state, ensure_ascii=False), json.dumps(result)))
        db.commit()
        assert project_turn_safely(db, key, "raw-1")

        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row["recipient"] == "raw@example.com"
        assert row["property_id"] == "P-RAW"
        assert row["quote_amount"] == 3200
        assert row["rental_value"] == 1
        assert row["payment_method"] == "skipped"
        assert row["tip_video_amount"] == 50
        assert row["current_stage"] == "completed"
        assert row["overall_status"] == "completed"
        assert row["progress_percent"] == 100
        assert row["next_item"] == "tip_video"

        artifact = db.execute(
            "SELECT * FROM rentflow_case_artifacts WHERE conversation_key=? AND artifact_type='video'",
            (key,)).fetchone()
        assert artifact["status"] == "in_progress"
        assert artifact["branch"] == "tip_negotiating"
        assert artifact["tip_status"] == "negotiating"
        assert artifact["tip_amount"] == 50
        receipt = db.execute(
            "SELECT * FROM rentflow_case_artifacts WHERE conversation_key=? AND artifact_type='payment_receipt'",
            (key,)).fetchone()
        assert receipt["status"] == "pending"

        stages = {item["stage"]: item["status"] for item in get_progress(db, conversation_key=key)["stages"]}
        assert stages["receipt"] == "not_required"
        assert all(status == "completed" for stage, status in stages.items() if stage != "receipt")


def test_finance_reminder_and_receipt_update_progress(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    adapter = Mock(chat_id="finance-group", finance_open_ids={"authorized"})
    monkeypatch.setattr(finance, "_adapter", lambda: adapter)
    monkeypatch.setenv("FEISHU_BOT_WEBHOOK_URL", "https://feishu.example/mock")
    key = "mail:1:thread-fin"
    state = {
        "property_id": "P-FIN",
        "statuses": statuses(quote="completed", rental="completed", guarantee="completed",
                             bills="completed", video="completed", door_sign_video="completed",
                             payment="completed"),
        "facts": {"quote": 4500, "rental": True, "payment": "https://rent.example/pay"},
        "history": [], "events": [], "last_action": "send_payment_reminder",
        "last_audience": "finance", "handoff": "",
    }
    result = {"action": "finance_pending", "case_id": "RF-ABCD1234", "reply": "",
              "handoff": False, "completed": False, "reason": "已登记飞书付款提醒"}
    payload = {"case_id": "RF-ABCD1234", "property_id": "P-FIN", "rent": "4500",
               "payment_method": "https://rent.example/pay"}
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "fin-1", "thread-fin")
        db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) "
                   "VALUES(?,?,?,?,?)",
                   (key, "fin-1", 1, json.dumps(state, ensure_ascii=False), json.dumps(result, ensure_ascii=False)))
        db.execute("INSERT INTO rentflow_finance_cases(case_id,conversation_key) VALUES(?,?)",
                   ("RF-ABCD1234", key))
        db.execute("INSERT INTO rentflow_finance_outbox(id,kind,payload_json,status) VALUES(?,?,?,'pending')",
                   ("payment:RF-ABCD1234", "payment", json.dumps(payload)))
        db.commit()
        assert project_turn_safely(db, key, "fin-1")
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row["case_id"] == "RF-ABCD1234"
        assert row["current_stage"] == "receipt"
        assert row["overall_status"] == "active"
        assert row["progress_percent"] == 86
        assert row["payment_notified_at"] == ""

    assert finance.deliver_one(app)
    adapter.payment_reminder.assert_called_once_with(**payload)
    with app_context(app):
        db = get_db()
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row["payment_notified_at"] != ""
        assert finance._store_receipt(db, "image-1", b"png", ".png",
                                      {"case_id": "RF-ABCD1234", "conversation_key": key})
        receipt = db.execute("SELECT * FROM rentflow_finance_receipts WHERE message_id='image-1'").fetchone()
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row["payment_receipt_status"] == "completed"
        assert row["payment_receipt_id"] == receipt["id"]
        assert row["state_version"] == 2
        assert row["current_stage"] == "completed"
        assert row["overall_status"] == "completed"
        assert row["progress_percent"] == 100
        assert row["receipt_received_at"] != ""
        artifact = db.execute(
            "SELECT * FROM rentflow_case_artifacts WHERE conversation_key=? AND artifact_type='payment_receipt'",
            (key,)).fetchone()
        assert artifact["status"] == "received"
        assert artifact["source"] == "feishu_receipt"
        assert artifact["file_name"] == "RF-ABCD1234.png"
        assert artifact["received_at"] != ""
        event = db.execute(
            "SELECT * FROM rentflow_case_progress_events WHERE conversation_key=? AND item='payment_receipt' "
            "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        assert event["new_status"] == "completed"
        assert event["actor"] == "finance"


def test_backfill_replays_historical_turns_in_version_order(tmp_path):
    app = make_app(tmp_path)
    key = "mail:1:thread-hist"

    def turn_state(statuses_value, facts):
        return {"property_id": "P-H", "statuses": statuses_value, "facts": facts,
                "history": [], "events": [], "last_action": "ask",
                "last_audience": "customer", "handoff": ""}

    result = {"action": "send_email", "reply": "Could you confirm?", "handoff": False,
              "completed": False, "reason": ""}
    turns = [
        ("h-1", 1, turn_state(statuses(quote="in_progress"), {})),
        ("h-2", 2, turn_state(statuses(quote="completed", rental="in_progress"), {"quote": 3200})),
        ("h-3", 3, turn_state(statuses(quote="completed", rental="completed"),
                              {"quote": 3200, "rental": True})),
    ]
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "h-1", "thread-hist", "hist@example.com")
        for message_key, version, state in turns:
            db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) "
                       "VALUES(?,?,?,?,?)",
                       (key, message_key, version, json.dumps(state, ensure_ascii=False), json.dumps(result)))
        db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) "
                   "VALUES('flow','f-1',1,?,?)",
                   (json.dumps(turn_state(statuses(quote="completed"), {"quote": 3200})), json.dumps(result)))
        db.commit()

    assert sync_progress(app) == 3
    with app_context(app):
        db = get_db()
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row["state_version"] == 3
        assert row["current_stage"] == "bills"
        assert row["progress_percent"] == 29
        events = [dict(event) for event in db.execute(
            "SELECT * FROM rentflow_case_progress_events WHERE conversation_key=? ORDER BY id", (key,))]
        assert [event["item"] for event in events] == ["quote", "quote", "rental", "rental"]
        assert [event["new_status"] for event in events] == [
            "in_progress", "completed", "in_progress", "completed"]
        assert [event["turn_version"] for event in events] == [1, 2, 2, 3]
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_case_progress WHERE conversation_key='flow'"
                          ).fetchone()["n"] == 0

    assert sync_progress(app) == 0
    with app_context(app):
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_case_progress_events WHERE conversation_key=?",
                          (key,)).fetchone()["n"] == 4


def test_turn_projection_preserves_intent_analysis_artifacts(tmp_path):
    app = make_app(tmp_path)
    key = "mail:1:thread-keep"
    v1 = {"property_id": "P-K",
          "statuses": statuses(quote="completed", rental="completed", bills="in_progress"),
          "facts": {"quote": 3200, "rental": True},
          "history": [], "events": [], "last_action": "ask", "last_audience": "customer", "handoff": ""}
    v2 = {"property_id": "P-K",
          "statuses": statuses(quote="completed", rental="completed", bills="completed"),
          "facts": {"quote": 3200, "rental": True, "bills": "direct"},
          "history": [], "events": [], "last_action": "ask", "last_audience": "customer", "handoff": "",
          "business_updates": [{"item": "bills", "status": "completed", "value": "direct",
                                "evidence": "We can provide the utility bills.", "correction": False}]}
    result = {"action": "send_email", "reply": "?", "handoff": False, "completed": False, "reason": ""}
    notes = json.dumps({"analysis_id": "a1", "mapping_version": "rentflow-artifacts.v1"})
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "k-1", "thread-keep", "keep@example.com")
        seed_inbound(db, "k-2", "thread-keep", "keep@example.com")
        for message_key, version, state in (("k-1", 1, v1), ("k-2", 2, v2)):
            db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) "
                       "VALUES(?,?,?,?,?)",
                       (key, message_key, version, json.dumps(state, ensure_ascii=False), json.dumps(result)))
        db.commit()
        assert project_turn_safely(db, key, "k-1")
        update_artifact(db, {"conversation_key": key, "artifact_type": "utility_bill",
                             "status": "received", "source": "mail_intent_analysis",
                             "evidence": "Water statement ...", "notes": notes,
                             "file_name": "bills.pdf", "actor": "ai"})
        db.commit()
        assert project_turn_safely(db, key, "k-2")
        artifact = db.execute(
            "SELECT * FROM rentflow_case_artifacts WHERE conversation_key=? AND artifact_type='utility_bill'",
            (key,)).fetchone()
        assert artifact["status"] == "received"
        assert artifact["source"] == "mail_intent_analysis"
        assert artifact["notes"] == notes
        assert artifact["evidence"] == "Water statement ..."
        assert artifact["file_name"] == "bills.pdf"
        assert artifact["received_at"] != ""
        event = db.execute(
            "SELECT * FROM rentflow_case_progress_events WHERE conversation_key=? AND item='bills' "
            "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        assert event["evidence"] == "We can provide the utility bills."


def test_projection_failure_never_breaks_the_turn_and_backfill_recovers(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    monkeypatch.setattr(
        "email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete",
        decision_complete(("quote", 3200, "USD 3200 per month")),
    )
    key = "mail:1:thread-fail"

    def explode(db, payload):
        raise RuntimeError("progress storage unavailable")

    monkeypatch.setattr(rentflow_progress_sync, "apply_turn", explode)
    with app_context(app):
        db = get_db()
        seed_account(db)
        seed_inbound(db, "f-1", "thread-fail")
        db.commit()
        result = run_turn(app, db, key, "f-1", "P-F", "The rent is USD 3200 per month.", [])
        assert result["action"] == "send_email"
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_turns WHERE conversation_key=?",
                          (key,)).fetchone()["n"] == 1
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_case_progress WHERE conversation_key=?",
                          (key,)).fetchone()["n"] == 0

    monkeypatch.setattr(rentflow_progress_sync, "apply_turn", real_apply_turn)
    assert sync_progress(app) == 1
    with app_context(app):
        db = get_db()
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?", (key,)).fetchone()
        assert row is not None and row["quote_status"] == "completed"
        assert row["current_stage"] == "rental_guarantee"
