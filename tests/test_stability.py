"""离线验证实际入队、收件、限速和告警路径。"""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
import time
from threading import Barrier
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pytest

from email_system import auto_reply, create_app, limits, monitor, worker
from email_system.db import get_db, _PostgresConnection, _postgres_schema
from email_system.knowledge import backup_knowledge
from email_system import knowledge
from email_system.mailer import DeliveryUncertain, PermanentDeliveryError, build_message
from email_system.rentflow_agent.llm_client import OpenAICompatibleClient,LLMTemporaryError


_complete_model = OpenAICompatibleClient.complete


def test_model_connection_retries_five_times_after_initial_request(monkeypatch):
    transport = Mock(side_effect=httpx.ConnectError("offline model"))
    sleep = Mock()
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.time.sleep", sleep)
    client = OpenAICompatibleClient("https://model.example.test/v1", "offline", transport=httpx.MockTransport(transport))
    with pytest.raises(LLMTemporaryError, match="ConnectError") as error:
        client.complete([{"role": "user", "content": "offline test"}])
    assert isinstance(error.value.__cause__,httpx.ConnectError)
    assert transport.call_count == 6
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 3, 4, 5]


def decision(body="offline test reply"):
    return {"action": "ask", "audience": "customer", "reply": body, "updates": [],
            "confidence": 1, "reason": "offline test"}


@pytest.fixture()
def system(monkeypatch):
    app = create_app(
        {
            "TESTING": True,
            "AUTO_REPLY_ENABLED": True,
            "AUTO_REPLY_ALL_REGISTERED": False,  # Regression coverage for optional strict thread mode.
            "LLM_API_KEY": "offline-test",
            "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0,
            "MAIL_DAILY_LIMIT": 500,
        }
    )
    out = []

    def capture(account, job):
        out.append(build_message(account, job)[0])

    monkeypatch.setattr(worker, "send_job", capture)
    monkeypatch.setattr(auto_reply, "send_job", capture)
    monkeypatch.setattr(OpenAICompatibleClient, "complete", lambda *_args: decision())
    with app.context():
        db = get_db()
        for i in (1, 2):
            db.execute(
                """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                username,encrypted_password) VALUES('test',?,'mail.example.com',587,'starttls','x','x')""",
                (f"a{i}@example.com",),
            )
        db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'b@example.com' FROM knowledge_records")
        db.commit()
        yield app, db, db.execute("SELECT * FROM mail_accounts WHERE id=1").fetchone(), out


def enqueue(db, aid=1):
    db.execute(
        """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at)
               VALUES(?,'b@example.com','rent','hi','2020-01-01 00:00:00')""",
        (aid,),
    )
    db.commit()


def receive(app, account, parent, number):
    mid = f"<{number}@example.com>"
    raw = f"From: b@example.com\r\nSubject: Re: rent\r\nMessage-ID: {mid}\r\nIn-Reply-To: {parent}\r\n\r\nquestion"
    return auto_reply._handle_message(app, account, raw.encode(), mid)


def test_latest_parent_only(system, monkeypatch):
    app, db, a, out = system
    enqueue(db)
    worker.process_one(app)
    root = out[0]["Message-ID"]
    receive(app, a, "", 1)
    receive(app, a, "<old@example.com>", 2)
    assert len(out) == 1
    receive(app, a, root, 3)
    receive(app, a, root, 3)
    receive(app, a, root, 4)
    assert len(out) == 2 and out[1]["Auto-Submitted"] == "auto-replied"
    assert out[1]["In-Reply-To"] == "<3@example.com>"
    model = Mock(return_value=decision("tenant answer"))
    monkeypatch.setattr(OpenAICompatibleClient, "complete", model)
    receive(app, a, out[1]["Message-ID"], 5)
    assert len(out) == 3 and "question" in str(model.call_args.args[0])
    assert db.execute("SELECT reply_count FROM auto_reply_threads").fetchone()[0] == 2


def test_unregistered_sender_with_valid_thread_is_ignored(system, monkeypatch):
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    root = out[0]["Message-ID"]
    db.execute("DELETE FROM knowledge_emails WHERE email='b@example.com'")
    db.commit()
    model = Mock(return_value=decision())
    monkeypatch.setattr(OpenAICompatibleClient, "complete", model)
    assert receive(app, account, root, 121) == 1
    model.assert_not_called()
    assert len(out) == 1
    assert db.execute("SELECT status,error_message FROM auto_reply_messages").fetchone() is None
    assert db.execute("SELECT state FROM auto_reply_threads").fetchone()["state"] == "waiting_customer"
    db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'B@EXAMPLE.COM' FROM knowledge_records")
    db.commit()
    assert receive(app, account, root, 121) == 0
    assert receive(app, account, root, 122) == 1
    assert model.call_count == 1 and len(out) == 2


def test_removing_sender_during_generation_blocks_smtp(system, monkeypatch):
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)

    def remove_sender(*_args):
        db.execute("DELETE FROM knowledge_emails WHERE email='b@example.com'")
        db.commit()
        return decision()

    monkeypatch.setattr(OpenAICompatibleClient, "complete", remove_sender)
    assert receive(app, account, out[0]["Message-ID"], 123) == 1
    assert len(out) == 1
    result = db.execute("SELECT status,error_message FROM auto_reply_messages").fetchone()
    assert (result["status"], result["error_message"]) == ("ignored", auto_reply.UNREGISTERED_SENDER)


def test_gateway_rewritten_parent_id_uses_same_subject_fallback(system):
    """网关改写 Message-ID 时，同客户同主题仍可安全匹配最新会话。"""
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    raw = (
        "From: b@example.com\r\nDate: " + format_datetime(datetime.now(timezone.utc)) + "\r\n"
        "Subject: =?utf-8?b?5Zue5aSN77yaIHJlbnQ=?=\r\n"
        "Message-ID: <gateway-reply@example.com>\r\n"
        "In-Reply-To: <rewritten-by-gateway@example.com>\r\n\r\nquestion"
    )
    assert auto_reply._handle_message(app, account, raw.encode(), "<gateway-reply@example.com>") == 1
    assert len(out) == 2
    assert db.execute("SELECT status FROM auto_reply_messages WHERE message_id=?", ("<gateway-reply@example.com>",)).fetchone()[0] == "replied"


@pytest.mark.parametrize(("older_minutes", "reference_original", "expected_reply"), [
    (47, False, True),
    (5, False, False),
    (5, True, True),
])
def test_gateway_reply_disambiguates_same_subject_conversations(system, older_minutes, reference_original, expected_reply):
    app, db, account, out = system
    for _ in range(2):
        enqueue(db)
        assert worker.process_one(app)
    when = datetime.now(timezone.utc)
    old_id, new_id = (mail["Message-ID"] for mail in out)
    db.execute("UPDATE mail_jobs SET sent_at=? WHERE outbound_id=?",
               ((when - timedelta(minutes=older_minutes)).strftime("%Y-%m-%d %H:%M:%S"), old_id))
    db.commit()
    gateway_id = "<rewritten@mail-gateway.example.com>"
    raw = (
        f"From: b@example.com\r\nDate: {format_datetime(when)}\r\nSubject: Re: rent\r\n"
        f"Message-ID: <new-gateway-reply@example.com>\r\nIn-Reply-To: {gateway_id}\r\n"
        f"References: {new_id if reference_original else gateway_id}\r\n\r\nquestion"
    )
    assert auto_reply._handle_message(app, account, raw.encode(), "<new-gateway-reply@example.com>") == 1
    record = db.execute("SELECT status,thread_key FROM auto_reply_messages").fetchone()
    if expected_reply:
        assert len(out) == 3 and record["status"] == "replied" and record["thread_key"] == new_id
        assert gateway_id in out[-1]["References"]
    else:
        assert len(out) == 2 and record["status"] == "ignored"


def test_ses_rewrite_matches_the_original_send_even_when_another_is_newer(system):
    app, db, account, out = system
    for _ in range(2):
        enqueue(db)
        assert worker.process_one(app)
    when = datetime.now(timezone.utc).replace(microsecond=0)
    root, other = (mail["Message-ID"] for mail in out)
    original_time = when - timedelta(minutes=10, seconds=2)
    db.execute("UPDATE mail_jobs SET sent_at=? WHERE outbound_id=?",
               (original_time.strftime("%Y-%m-%d %H:%M:%S"), root))
    db.commit()
    provider_stamp = int((original_time + timedelta(seconds=2)).timestamp() * 1000)
    gateway_id = f"<0108{provider_stamp:012x}-3daf584b-9a9c-416c-9d2b-77cc1cc2ae4a-000000@ap-southeast-2.amazonses.com>"

    def receive_gateway(number):
        mid = f"<{number}@example.com>"
        raw = (f"From: b@example.com\r\nDate: {format_datetime(when)}\r\nSubject: Re: rent\r\n"
               f"Message-ID: {mid}\r\nIn-Reply-To: {gateway_id}\r\nReferences: {gateway_id}\r\n\r\nquestion")
        return auto_reply._handle_message(app, account, raw.encode(), mid)

    assert receive_gateway(130) == 1
    assert len(out) == 3
    assert db.execute("SELECT thread_key FROM auto_reply_messages WHERE message_id='<130@example.com>'").fetchone()["thread_key"] == root
    assert db.execute("SELECT outbound_id FROM mail_gateway_references").fetchone()["outbound_id"] == root
    assert db.execute("SELECT expected_id FROM auto_reply_threads WHERE thread_key=?", (other,)).fetchone()["expected_id"] == other
    assert receive_gateway(131) == 1
    assert len(out) == 3


def test_subject_thread_code_resolves_concurrent_same_property_inquiries(system):
    app, db, account, out = system
    app.config["RENTFLOW_MANAGES_MAIL"] = True
    for _ in range(2):
        enqueue(db)
        assert worker.process_one(app)
    first, second = out[:2]
    assert first["Subject"] != second["Subject"] and "[MP-" in first["Subject"]
    raw = (f"From: b@example.com\r\nDate: {format_datetime(datetime.now(timezone.utc))}\r\n"
           f"Subject: Re: {first['Subject']}\r\nMessage-ID: <token-reply@example.com>\r\n"
           "In-Reply-To: <unknown@mail-gateway.example.com>\r\n\r\nquestion")
    assert auto_reply._handle_message(app, account, raw.encode(), "<token-reply@example.com>") == 1
    assert len(out) == 3
    assert db.execute("SELECT thread_key FROM auto_reply_messages").fetchone()["thread_key"] == first["Message-ID"]


def test_imap_cursor_finds_mail_already_read_after_first_poll(system, monkeypatch):
    app, db, account, _ = system
    client = Mock()
    client.select.return_value = ("OK", [b"1"])
    client.response.side_effect = [
        ("UIDVALIDITY", [b"123"]), ("UIDNEXT", [b"42"]),
        ("UIDVALIDITY", [b"123"]), ("UIDNEXT", [b"43"]),
    ]
    raw = b"From: b@example.com\r\nMessage-ID: <new@example.com>\r\n\r\nreply"
    client.uid.side_effect = [("OK", [b""]), ("OK", [b"42"]), ("OK", [(b"BODY[]", raw)])]
    monkeypatch.setattr(auto_reply.imaplib, "IMAP4_SSL", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(auto_reply, "_imap_host", lambda *_args: "imap.example.com")
    monkeypatch.setattr(auto_reply, "decrypt_secret", lambda _value: "offline-test")
    handler = Mock(return_value=1)
    monkeypatch.setattr(auto_reply, "_handle_message", handler)
    assert auto_reply.poll_account(app, account) == 0
    assert auto_reply.poll_account(app, account) == 1
    assert [call.args[:2] for call in client.uid.call_args_list] == [
        ("SEARCH", None), ("SEARCH", None), ("FETCH", b"42"),
    ]
    assert client.uid.call_args_list[1].args == ("SEARCH", None, "UID", "42:*")
    handler.assert_called_once_with(app, account, raw, "<new@example.com>")
    assert db.execute("SELECT value FROM settings WHERE key LIKE 'imap_cursor:%'").fetchone()[0] == "123:43"


def test_missing_model_config_queues_retry_without_sending_old_template(system):
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    first = out[0]["Message-ID"]
    receive(app, account, first, 101)
    second = out[-1]["Message-ID"]
    app.config["LLM_API_KEY"] = ""
    receive(app, account, second, 102)
    assert len(out) == 2
    result = db.execute("SELECT status,error_message FROM auto_reply_messages WHERE message_id=?",
                        ("<102@example.com>",)).fetchone()
    assert result["status"] == "retrying" and "LLM_API_KEY" in result["error_message"]


def test_reply_waits_if_automation_is_disabled_during_generation(system, monkeypatch):
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    receive(app, account, out[-1]["Message-ID"], 103)
    parent = out[-1]["Message-ID"]

    def pause_while_generating(*_args):
        app.config["AUTO_REPLY_ENABLED"] = False
        return decision()

    monkeypatch.setattr(OpenAICompatibleClient, "complete", pause_while_generating)
    receive(app, account, parent, 104)
    assert len(out) == 2
    row = db.execute("SELECT status,retry_count FROM auto_reply_messages WHERE message_id=?",
                     ("<104@example.com>",)).fetchone()
    assert row["status"] == "retrying" and row["retry_count"] == 0
    app.config["AUTO_REPLY_ENABLED"] = True
    no_regeneration = Mock(side_effect=AssertionError("The stored RentFlow decision must be reused"))
    monkeypatch.setattr(OpenAICompatibleClient, "complete", no_regeneration)
    db.execute("UPDATE auto_reply_messages SET next_retry_at=NULL WHERE message_id=?", ("<104@example.com>",))
    db.commit()
    auto_reply._retry_due_messages(app, account)
    assert len(out) == 3 and out[-1]["In-Reply-To"] == "<104@example.com>"
    no_regeneration.assert_not_called()


def test_second_round_gateway_rewritten_parent_id(system):
    """第二轮回复也能从上一轮自动回复记录恢复会话。"""
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    first = out[0]["Message-ID"]
    raw1 = (
        "From: b@example.com\r\nDate: " + format_datetime(datetime.now(timezone.utc)) + "\r\n"
        "Subject: Re: rent\r\nMessage-ID: <reply-1@example.com>\r\n"
        f"In-Reply-To: {first}\r\n\r\nquestion"
    )
    assert auto_reply._handle_message(app, account, raw1.encode(), "<reply-1@example.com>") == 1
    raw2 = (
        "From: b@example.com\r\nDate: " + format_datetime(datetime.now(timezone.utc)) + "\r\n"
        "Subject: Re:Re: rent\r\nMessage-ID: <reply-2@example.com>\r\n"
        "In-Reply-To: <rewritten-second-round@example.com>\r\n\r\nfollow-up"
    )
    assert auto_reply._handle_message(app, account, raw2.encode(), "<reply-2@example.com>") == 1
    assert len(out) == 3
    assert out[-1]["In-Reply-To"] == "<reply-2@example.com>"


def test_persistent_multi_round_conversation(system):
    """会话没有两轮上限，连续多轮均只响应客户最新来信。"""
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    parent = out[0]["Message-ID"]
    for round_no in range(1, 7):
        message_id = f"<persistent-{round_no}@example.com>"
        raw = (
            "From: b@example.com\r\n"
            f"Subject: Re: rent\r\nMessage-ID: {message_id}\r\n"
            f"In-Reply-To: {parent}\r\n\r\nquestion {round_no}"
        )
        assert auto_reply._handle_message(app, account, raw.encode(), message_id) == 1
        assert len(out) == round_no + 1
        parent = out[-1]["Message-ID"]
    assert db.execute("SELECT reply_count FROM auto_reply_threads").fetchone()[0] == 6


@pytest.mark.parametrize("state", ["paused", "handoff"])
def test_state_blocks_delivery(system, state):
    app, db, a, out = system
    enqueue(db)
    worker.process_one(app)
    db.execute("UPDATE auto_reply_threads SET state=?", (state,))
    db.commit()
    receive(app, a, out[0]["Message-ID"], 1)
    assert len(out) == 1
    assert db.execute("SELECT state FROM auto_reply_threads").fetchone()[0] == state


@pytest.mark.parametrize(("failure", "first_status", "can_reply"), [
    (PermanentDeliveryError("rejected before delivery"), "failed", True),
    (RuntimeError("temporary rejection"), "retrying", True),
    (DeliveryUncertain("submission outcome unknown"), "uncertain", False),
])
def test_new_customer_message_after_reply_failure(system, monkeypatch, failure, first_status, can_reply):
    app, db, account, out = system
    enqueue(db)
    assert worker.process_one(app)
    parent = out[0]["Message-ID"]
    capture = auto_reply.send_job
    monkeypatch.setattr(auto_reply, "send_job", Mock(side_effect=failure))
    assert receive(app, account, parent, 171) == 1
    assert db.execute("SELECT status FROM auto_reply_messages").fetchone()["status"] == first_status
    monkeypatch.setattr(auto_reply, "send_job", capture)

    assert receive(app, account, parent, 172) == 1
    if can_reply:
        assert len(out) == 2 and out[-1]["In-Reply-To"] == "<172@example.com>"
        assert auto_reply._retry_due_messages(app, account) == 0
        first = db.execute("SELECT status,error_message FROM auto_reply_messages ORDER BY id LIMIT 1").fetchone()
        if first_status == "retrying":
            assert first["status"] == "ignored" and "停止重试上一封" in first["error_message"]
        else:
            assert first["status"] == "failed"
    else:
        assert len(out) == 1
        assert db.execute("SELECT state FROM auto_reply_threads").fetchone()["state"] == "handoff"


@pytest.mark.parametrize("manual_handoff", [0, 1])
def test_old_json_failure_does_not_block_a_new_reply_unless_manually_taken_over(system, manual_handoff):
    app, db, account, out = system
    enqueue(db)
    assert worker.process_one(app)
    parent = out[0]["Message-ID"]
    db.execute("UPDATE auto_reply_threads SET state='handoff',manual_handoff=?", (manual_handoff,))
    db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,error_message)
                  VALUES(1,'<legacy@example.com>',?,'b@example.com','handoff','Expecting value: line 1 column 1 (char 0)')""", (parent,))
    db.commit()
    assert receive(app, account, parent, 173) == 1
    assert len(out) == (1 if manual_handoff else 2)


def test_current_quote_policy_unblocks_a_legacy_reference_price_handoff(system):
    app, db, account, out = system
    enqueue(db)
    assert worker.process_one(app)
    parent = out[0]["Message-ID"]
    state = {
        "property_id": "TEST-001", "statuses": {"quote": "in_progress", "rental": "completed",
                                                "bills": "completed", "video": "completed"},
        "facts": {"quote": 24500, "internal_reference_price": None},
        "history": [{"speaker": "customer", "text": "Rent is USD 24,500 per month."}],
    }
    db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) VALUES(?,?,1,?,?)",
               (f"mail:1:{parent}", "<legacy-quote@example.com>", json.dumps(state), '{"action":"handoff"}'))
    db.execute("UPDATE auto_reply_threads SET state='handoff'")
    db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,error_message)
                  VALUES(1,'<legacy-quote@example.com>',?,'b@example.com','handoff','付款提醒前置业务尚未完成')""", (parent,))
    db.commit()
    assert receive(app, account, parent, 174) == 1
    assert len(out) == 2 and out[-1]["In-Reply-To"] == "<174@example.com>"
    saved = json.loads(db.execute("SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()[0])
    assert saved["statuses"]["quote"] == "in_progress" and saved["facts"]["quote"] == 24500
    assert "below US$5,000" in str(out[-1].get_content())
    assert "internal_reference_price" not in saved["facts"]


def test_retry_preserves_content(system, monkeypatch):
    app, db, a, out = system
    enqueue(db)
    worker.process_one(app)
    receive(app, a, out[0]["Message-ID"], 1)
    model = Mock(return_value=decision("answer"))
    monkeypatch.setattr(OpenAICompatibleClient, "complete", model)
    send = Mock(side_effect=[OSError("connect"), None])
    monkeypatch.setattr(auto_reply, "send_job", send)
    receive(app, a, out[1]["Message-ID"], 2)
    db.execute("UPDATE auto_reply_messages SET next_retry_at=NULL")
    db.commit()
    auto_reply._retry_due_messages(app, a)
    assert send.call_count == 2 and model.call_count == 1
    assert send.call_args.args[1]["body"] == "answer"
    assert (
        db.execute("SELECT question FROM auto_reply_messages WHERE retry_count=1").fetchone()[0] == "question"
    )


@pytest.mark.parametrize("first_response", [
    httpx.Response(429),
    httpx.Response(200, text="temporarily unavailable"),
    httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
    httpx.ReadTimeout("offline provider read timeout"),
])
def test_model_response_problem_retries_without_new_mail_or_restart(system, monkeypatch, first_response):
    import json

    app, db, account, out = system
    complete = json.dumps(decision("Recovered reply"))
    model_http = Mock(side_effect=[first_response, httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": f"```json\n{complete}\n```"}},
    ]})])
    client = OpenAICompatibleClient("https://model.example.test/v1", "offline", transport=httpx.MockTransport(model_http))
    monkeypatch.setattr(OpenAICompatibleClient, "complete", lambda _client, messages: _complete_model(client, messages))
    enqueue(db)
    assert worker.process_one(app)
    assert receive(app, account, out[0]["Message-ID"], 140) == 1
    retry = db.execute("SELECT status,next_retry_at,question FROM auto_reply_messages").fetchone()
    assert retry["status"] == "retrying" and retry["next_retry_at"] and retry["question"] == "question"
    assert len(out) == 1
    assert db.execute("SELECT count(*) FROM rentflow_turns").fetchone()[0] == 0
    db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00'")
    db.commit()
    assert auto_reply._retry_due_messages(app, account) == 1
    assert auto_reply._retry_due_messages(app, account) == 0
    assert len(out) == 2 and "Recovered reply" in out[-1].get_content()
    assert out[-1]["In-Reply-To"] == "<140@example.com>" and model_http.call_count == 2


@pytest.mark.parametrize("limit,gap", [(1, 0), (100, 60)])
def test_concurrent_quota_and_no_starvation(system, limit, gap):
    app, db, a, out = system
    app.config.update(MAIL_DAILY_LIMIT=limit, MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=gap)
    for _ in range(52):
        enqueue(db)
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(worker.process_one, [app] * 4)) == 1
    receive(app, a, out[0]["Message-ID"], 1)
    assert len(out) == 1
    enqueue(db, 2)
    assert worker.process_one(app)
    assert "a2@example.com" in out[-1]["From"]


@pytest.mark.parametrize("sampled_delay", [600, 1200])
def test_recipient_change_uses_durable_random_interval_per_sender(system, monkeypatch, sampled_delay):
    app, db, account, out = system
    app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=600, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=1200)
    instant = datetime.now(timezone.utc).replace(microsecond=0)

    class SendClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    sample = Mock(return_value=sampled_delay)
    monkeypatch.setattr(limits, "datetime", SendClock)
    monkeypatch.setattr(limits, "randint", sample)
    enqueue(db)
    assert worker.process_one(app)
    first = out[-1]
    assert db.execute("SELECT recipient_available_at FROM send_limits WHERE account_id=1").fetchone()[0] == instant.timestamp() + sampled_delay
    db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at)
                  VALUES(1,'other@example.com','rent','hi','2020-01-01 00:00:00')""")
    db.commit()
    assert not worker.process_one(app)
    assert not worker.process_one(app)
    sample.assert_called_once_with(600, 1200)

    enqueue(db, 2)
    assert worker.process_one(app) and str(out[-1]["From"]) == "a2@example.com"
    instant += timedelta(minutes=1)
    assert receive(app, account, first["Message-ID"], 184) == 1
    assert str(out[-1]["To"]) == "b@example.com"

    # The reply does not restart the opening-mail cooldown sampled at the first send.
    instant += timedelta(seconds=sampled_delay - 61)
    assert not worker.process_one(app)
    instant += timedelta(seconds=1)
    assert worker.process_one(app) and str(out[-1]["To"]) == "other@example.com"
    assert sample.call_count == 3


def test_alert_recovery(system, monkeypatch):
    app, db, a, out = system
    app.config["FEISHU_WEBHOOK_URL"] = "mock"
    push = Mock()
    monkeypatch.setattr(monitor, "notify_text", push)
    enqueue(db)
    db.execute("UPDATE mail_jobs SET status='failed',failed_at=CURRENT_TIMESTAMP")
    db.commit()
    alerts = monitor.check_alerts(app, ())
    assert alerts and monitor.check_alerts(app, alerts) == alerts and push.call_count == 1
    db.execute("UPDATE mail_jobs SET failed_at='2020-01-01 00:00:00'")
    db.commit()
    assert not monitor.check_alerts(app, alerts) and push.call_count == 2
    assert app.test_client().get("/health/detailed").status_code == 200


def test_backup_isolation(system):
    app, db, a, out = system
    assert Path(app.instance_path).resolve() != Path("instance").resolve()
    db.execute("INSERT INTO knowledge_records(address) VALUES('test')")
    assert backup_knowledge(db).parent == Path(app.instance_path) / "backups"


def test_postgres_queries():
    sql = _PostgresConnection._translate("SELECT GROUP_CONCAT(e.email), GROUP_CONCAT(e.email, ', ')")
    assert sql.count("STRING_AGG(") == 2
    assert "ON CONFLICT DO NOTHING" in _PostgresConnection._translate(
        "INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)"
    )


def test_postgres_schema_uses_bytea_for_payment_receipts():
    receipt_schema = _postgres_schema().split("CREATE TABLE IF NOT EXISTS rentflow_finance_receipts", 1)[1].split(";", 1)[0]
    assert "data BYTEA NOT NULL" in receipt_schema


def test_pause_during_generation(system, monkeypatch):
    app, db, account, out = system
    enqueue(db)
    worker.process_one(app)
    receive(app, account, out[0]["Message-ID"], 1)

    def pause(*args):
        db.execute("UPDATE auto_reply_threads SET state='paused'")
        db.commit()
        return decision("must not send")

    monkeypatch.setattr(OpenAICompatibleClient, "complete", pause)
    receive(app, account, out[1]["Message-ID"], 2)
    assert len(out) == 2
    assert db.execute("SELECT state FROM auto_reply_threads").fetchone()[0] == "paused"


def test_inflight_reservation(system):
    app, db, account, out = system
    app.config.update(MAIL_DAILY_LIMIT=1, MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=60)
    enqueue(db)
    enqueue(db)
    assert worker.claim_one_job(db)
    assert worker.claim_one_job(db) is None
    assert db.execute("SELECT COUNT(*) FROM mail_jobs WHERE attempts=0").fetchone()[0] == 1


def test_unexpected_delivery_exception_does_not_leave_job_sending(system, monkeypatch):
    """未知发送异常也必须回写队列，不能把任务永久卡在 sending。"""
    app, db, _account, _out = system
    enqueue(db)
    monkeypatch.setattr(worker, "send_job", Mock(side_effect=sqlite3.OperationalError("database is locked")))
    assert worker.process_one(app)
    row = db.execute("SELECT status,error_message FROM mail_jobs").fetchone()
    assert row[0] == "queued"
    assert "自动重试" in row[1]


def test_account_polling_runs_in_parallel(system, monkeypatch):
    """慢邮箱不阻塞另一个邮箱，线程各自获取应用上下文。"""
    app, _db, _account, _out = system
    app.config["AUTO_REPLY_POLL_CONCURRENCY"] = 2
    active = peak = 0
    lock = threading.Lock()

    def fake_poll(_app, _account):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return 1

    monkeypatch.setattr(auto_reply, "_retry_due_messages", lambda *_args: 0)
    monkeypatch.setattr(auto_reply, "_claim_poll_slot", lambda *_args: True)
    monkeypatch.setattr(auto_reply, "poll_account", fake_poll)
    assert auto_reply.poll_all_accounts(app) == 2
    assert peak == 2


def test_concurrent_import_same_key_returns_cached_result(monkeypatch):
    """并发重放同一个幂等键只导入一次，两个调用拿到相同结果。"""
    app = create_app({"TESTING": True, "INTEGRATION_API_KEY": "isolated-key"})
    with app.context():
        before = get_db().execute("SELECT COUNT(*) AS n FROM knowledge_records").fetchone()["n"]
    original = knowledge._insert_records

    def slow_insert(database, records):
        time.sleep(0.05)
        return original(database, records)

    monkeypatch.setattr(knowledge, "_insert_records", slow_insert)
    start = Barrier(2)
    payload = {"mode": "append", "records": [{"emails": ["same@example.test"], "address": "test"}]}

    def call(_):
        with app.test_client() as client:
            start.wait(timeout=5)
            response = client.post(
                "/api/integrations/knowledge/import", json=payload,
                headers={"X-API-Key": "isolated-key", "Idempotency-Key": "same-request"},
            )
            return response.status_code, response.json

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(call, range(2)))
    assert results[0] == results[1] == (200, {"record_count": 1, "email_count": 1, "skipped": 0})
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM knowledge_records").fetchone()["n"] == before + 1
        assert db.execute("SELECT COUNT(*) AS n FROM knowledge_import_requests").fetchone()["n"] == 1
