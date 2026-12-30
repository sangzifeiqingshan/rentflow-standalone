"""Offline regression tests for the 30-minute reply retry queue and DATA boundary."""

from datetime import datetime, timezone
from email.message import EmailMessage
from unittest.mock import Mock

import pytest
import smtplib

from email_system import auto_reply, create_app, mailer
from email_system.db import get_db
from email_system.knowledge import replace_knowledge
from email_system.mail_problems import pending as pending_problems, temporary_delivery_failure
from email_system.mailer import DeliveryUncertain, PermanentDeliveryError


def decision():
    return {"action": "ask", "audience": "customer",
            "reply": "Could you confirm the available floor area?",
            "updates": [], "confidence": 1, "reason": "offline"}


class StagedFakeSMTP(smtplib.SMTP):
    """Real smtplib.SMTP subclass so send_job exercises the staged sender."""

    def __init__(self, plan=None):
        self.plan = plan or {}
        self.events = []
        self.payload = b""
        self._replies = 0
        self.does_esmtp = False

    def ehlo_or_helo_if_needed(self):
        self.events.append("ehlo")

    def has_extn(self, name):
        return False

    def mail(self, from_addr, options=()):
        self.events.append("mail")
        error = self.plan.get("mail_error")
        if error:
            raise error
        return 250, b"ok"

    def rcpt(self, addr, options=()):
        self.events.append("rcpt")
        error = self.plan.get("rcpt_error")
        if error:
            raise error
        return 250, b"ok"

    def putcmd(self, line, args=""):
        self.events.append("data_cmd")

    def getreply(self):
        self.events.append("getreply")
        if self._replies == 0 and self.plan.get("after_data_reply"):
            self.plan["after_data_reply"]()
        self._replies += 1
        if self._replies == 1:
            error = self.plan.get("data_cmd_error")
            if error:
                raise error
            return 354, b"go ahead"
        error = self.plan.get("final_error")
        if error:
            raise error
        return self.plan.get("final_reply", (250, b"ok"))

    def send(self, data):
        self.events.append("payload")
        self.payload = data
        error = self.plan.get("send_error")
        if error:
            raise error

    def _rset(self):
        self.events.append("rset")

    def close(self):
        self.events.append("close")

    def quit(self):
        self.events.append("quit")


def smtp_account():
    return {"smtp_host": "smtp.example.com", "smtp_port": 587, "security": "starttls",
            "email_address": "sender@example.com", "display_name": ""}


def smtp_job(hook=None):
    job = {"recipients": "a@example.com", "cc": "", "bcc": "", "subject": "Test",
           "body": "Body", "is_html": 0}
    if hook is not None:
        job["_before_data"] = hook
    return job


@pytest.mark.parametrize("plan", [
    {"mail_error": TimeoutError("timed out connecting")},
    {"rcpt_error": ConnectionResetError("connection reset")},
    {"data_cmd_error": TimeoutError("DATA command reply timeout")},
])
def test_pre_data_network_failure_is_retryable_not_uncertain(monkeypatch, plan):
    client = StagedFakeSMTP(plan)
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    hook = Mock()
    with pytest.raises(RuntimeError) as caught:
        mailer.send_job(smtp_account(), smtp_job(hook))
    assert not isinstance(caught.value, DeliveryUncertain)
    assert temporary_delivery_failure(caught.value)
    hook.assert_not_called()
    assert "payload" not in client.events


@pytest.mark.parametrize("plan", [
    {"send_error": TimeoutError("body write timeout")},
    {"final_error": ConnectionResetError("connection lost before 250")},
])
def test_post_data_network_failure_is_uncertain(monkeypatch, plan):
    client = StagedFakeSMTP(plan)
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    hook = Mock()
    with pytest.raises(DeliveryUncertain):
        mailer.send_job(smtp_account(), smtp_job(hook))
    hook.assert_called_once()
    assert client.events.count("payload") == 1


def test_data_boundary_hook_runs_before_message_body(monkeypatch):
    client = StagedFakeSMTP()
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    seen = []

    def hook():
        seen.append(list(client.events))

    mailer.send_job(smtp_account(), smtp_job(hook))
    assert len(seen) == 1
    assert "data_cmd" in seen[0] and "getreply" in seen[0]
    assert "payload" not in seen[0]
    assert client.payload.endswith(b"\r\n.\r\n")
    assert "quit" in client.events


def test_temporary_4xx_after_data_is_retryable_while_5xx_is_permanent(monkeypatch):
    client = StagedFakeSMTP({"final_reply": (451, b"try later")})
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    with pytest.raises(RuntimeError) as caught:
        mailer.send_job(smtp_account(), smtp_job())
    assert not isinstance(caught.value, DeliveryUncertain)
    assert temporary_delivery_failure(caught.value)

    rejected = StagedFakeSMTP({"final_reply": (554, b"rejected")})
    monkeypatch.setattr(mailer, "connect", lambda _account: rejected)
    with pytest.raises(PermanentDeliveryError):
        mailer.send_job(smtp_account(), smtp_job())


def test_hook_abort_prevents_sending_message_body(monkeypatch):
    client = StagedFakeSMTP()
    monkeypatch.setattr(mailer, "connect", lambda _account: client)

    def hook():
        raise RuntimeError("回复任务已重新排程，取消本次邮件提交")

    with pytest.raises(RuntimeError, match="重新排程"):
        mailer.send_job(smtp_account(), smtp_job(hook))
    assert "payload" not in client.events


@pytest.fixture()
def system(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "retry-queue.sqlite3"), "AUTO_REPLY_ENABLED": True,
                      "LLM_API_KEY": "offline", "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    monkeypatch.setattr("smtplib.SMTP.sendmail", Mock(side_effect=AssertionError("No real SMTP allowed")))
    model = Mock(return_value=decision())
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        for index in range(2):
            db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                          username,encrypted_password) VALUES(?,?,'invalid.example',465,'ssl','test','unused')""",
                       (str(index), f"tenant{index}@example.com"))
        db.commit()
        replace_knowledge(db, [{"address": "Test property", "emails": ["agent@example.com"]}])
        account = dict(db.execute("SELECT * FROM mail_accounts WHERE id=2").fetchone())
    return app, account, model


def receive(app, account, number, sender="agent@example.com", body="Please clarify the requirements."):
    mail = EmailMessage()
    mail["From"], mail["To"] = sender, account["email_address"]
    mail["Subject"], mail["Message-ID"] = "Re: rental", f"<incoming-{number}@example.com>"
    mail.set_content(body)
    with app.context():
        return auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"]))


def test_temporary_network_failure_enters_30_minute_queue_then_sends_once(system, monkeypatch):
    app, account, _ = system
    clients = []

    def connect(_account):
        plan = {"mail_error": ConnectionRefusedError("network temporarily down")} if len(clients) < 4 else {}
        client = StagedFakeSMTP(plan)
        clients.append(client)
        return client

    monkeypatch.setattr(mailer, "connect", connect)
    receive(app, account, 20001)
    with app.context():
        db = get_db()
        row = db.execute("SELECT * FROM auto_reply_messages").fetchone()
        assert row["status"] == "retrying" and row["retry_count"] == 1
        assert row["delivery_stage"] == "connecting"
        for _ in range(3):
            db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00'")
            db.commit()
            auto_reply._retry_due_messages(app, account)
        row = db.execute("SELECT * FROM auto_reply_messages").fetchone()
        assert row["status"] == "retrying" and row["retry_count"] == 4
        delay = (datetime.fromisoformat(row["next_retry_at"]).replace(tzinfo=timezone.utc)
                 - datetime.now(timezone.utc)).total_seconds()
        assert 1795 <= delay <= 3600
        assert "问题队列" in row["error_message"]
        queue = pending_problems(db)
        assert len(queue) == 1 and queue[0]["kind"] == "reply" and queue[0]["source_id"] == row["id"]
        attempts = len(clients)
        with app.context():
            auto_reply._retry_due_messages(app, account)
        assert len(clients) == attempts
        db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00'")
        db.commit()
    with app.context():
        auto_reply._retry_due_messages(app, account)
    with app.context():
        db = get_db()
        row = db.execute("SELECT * FROM auto_reply_messages").fetchone()
        assert row["status"] == "replied" and row["delivery_stage"] == "accepted" and row["replied_at"]
        assert not pending_problems(db)
        assert db.execute("SELECT status FROM mail_problem_queue WHERE kind='reply'").fetchone()["status"] == "finished"
    payloads = [client.payload for client in clients if client.payload]
    assert len(payloads) == 1 and payloads[0].endswith(b"\r\n.\r\n")


@pytest.mark.parametrize("stage,expected,thread_state", [
    ("preparing", "retrying", "processing"),
    ("prepared", "retrying", "processing"),
    ("connecting", "retrying", "processing"),
    ("submitting", "uncertain", "handoff"),
])
def test_stale_processing_recovers_only_before_data_boundary(system, monkeypatch, stage, expected, thread_state):
    app, account, _ = system
    thread_key = f"<incoming-stale-{stage}@example.com>"
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,parent_id,
                      status,delivery_stage,received_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                   (account["id"], thread_key, thread_key, "agent@example.com", "Re: rental", "",
                    "processing", stage, "2000-01-01 00:00:00"))
        db.execute("""INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state,pending_id)
                      VALUES(?,?,?,?,?,?)""",
                   (account["id"], thread_key, "agent@example.com", "", "processing", thread_key))
        db.commit()
    handler = Mock(return_value=1)
    monkeypatch.setattr(auto_reply, "_handle_message", handler)
    with app.context():
        auto_reply._retry_due_messages(app, account)
    with app.context():
        db = get_db()
        row = db.execute("SELECT * FROM auto_reply_messages WHERE thread_key=?", (thread_key,)).fetchone()
        thread = db.execute("SELECT * FROM auto_reply_threads WHERE thread_key=?", (thread_key,)).fetchone()
        assert row["status"] == expected and thread["state"] == thread_state
        if expected == "uncertain":
            assert row["error_message"] == "处理超时，请人工核对"
            handler.assert_not_called()
        else:
            assert row["error_message"] == "发送前处理中断，按原消息自动恢复"
            handler.assert_called_once()


def test_post_data_timeout_marks_uncertain_and_is_not_resent(system, monkeypatch):
    app, account, _ = system
    client = StagedFakeSMTP({"send_error": TimeoutError("stalled after DATA")})
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    receive(app, account, 20002)
    with app.context():
        db = get_db()
        row = db.execute("SELECT * FROM auto_reply_messages").fetchone()
        assert row["status"] == "uncertain" and row["delivery_stage"] == "submitting"
        assert not pending_problems(db)
    with app.context():
        auto_reply._retry_due_messages(app, account)
    assert client.events.count("payload") == 1


def test_rescheduled_claim_cannot_send_after_data_accepted(system, monkeypatch):
    app, account, _ = system

    def reschedule():
        with app.context():
            db = get_db()
            db.execute("UPDATE auto_reply_messages SET status='retrying',next_retry_at='2000-01-01 00:00:00' "
                       "WHERE status='processing'")
            db.commit()

    client = StagedFakeSMTP({"after_data_reply": reschedule})
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    receive(app, account, 20003)
    assert "payload" not in client.events
    with app.context():
        row = get_db().execute("SELECT status FROM auto_reply_messages").fetchone()
        assert row["status"] == "retrying"
