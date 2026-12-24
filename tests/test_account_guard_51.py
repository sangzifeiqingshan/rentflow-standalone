"""A frozen list of 51 synthetic senders still sends and handles repeated replies."""

from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from unittest.mock import Mock
import sqlite3

import pytest

from email_system import auto_reply, create_app, worker
from email_system.db import get_db, init_db
from email_system.knowledge import replace_knowledge
from email_system.mailer import build_message
from email_system.security import decrypt_secret, encrypt_secret


@pytest.fixture()
def frozen_system(tmp_path):
    app = create_app({
        "TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
        "DATABASE": str(tmp_path / "guard-51.sqlite3"), "SECRET_KEY": "simulation-only",
        "CREDENTIAL_KEY": "VZ7yHSS3KqSXJxJ0PFK26dfDCr-rHJF7NQnO66uCWHk=",
        "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0, "AUTO_REPLY_ENABLED": True,
        "LLM_API_KEY": "offline-simulation-only",
    })
    with app.context():
        db = get_db()
        # Recreate the state before this migration: 51 existing accounts, no audit.
        db.execute("DROP TRIGGER mailpilot_guard_account_addition")
        db.execute("DROP TRIGGER mailpilot_audit_account_addition")
        db.execute("DROP TABLE mail_account_audit")
        db.execute("DELETE FROM settings WHERE key='mail_account_additions_locked'")
        for number in range(1, 52):
            address = f"tenant{number}@example.test"
            db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,
                security,imap_host,imap_port,imap_security,username,encrypted_password)
                VALUES(?,?,'mail.example.test',465,'ssl','mail.example.test',993,'ssl',?,?)""",
                (f"Original {number}", address, address, encrypt_secret(f"fake-password-{number}")))
        db.commit()
        before = [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")]
        init_db()
        assert [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")] == before
        replace_knowledge(db, [{"address": f"{i} Market St, San Francisco CA 94105",
                                "emails": [f"agent{i}@example.test"]} for i in range(1, 52)])
        accounts = [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")]
    result = app.test_cli_runner().invoke(args=["mailbox-binding-lock"])
    assert result.exit_code == 0, result.output
    return app, accounts


def test_migration_and_locked_import_preserve_all_51_accounts(frozen_system, monkeypatch):
    app, before = frozen_system
    with app.context():
        init_db()
        db = get_db()
        assert [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")] == before
        for number, account in enumerate(before, 1):
            assert decrypt_secret(account["encrypted_password"]) == f"fake-password-{number}"
        assert db.execute("SELECT COUNT(*) AS n FROM knowledge_records").fetchone()["n"] == 51
        for number in range(26):
            with pytest.raises(sqlite3.IntegrityError, match="bindings are locked"):
                db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,
                    security,username,encrypted_password) VALUES('Extra',?,'mail.example.test',465,'ssl','extra','fake')""",
                    (f"extra{number}@example.test",))
            db.rollback()
        assert [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")] == before
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(authenticated=True, csrf_token="offline-token")
    check = Mock(return_value={"smtp": "", "imap": ""})
    monkeypatch.setattr("email_system.routes.check_account", check)
    for account in before:
        assert client.get(f"/accounts/{account['id']}/edit").status_code == 200
        assert client.post(f"/accounts/{account['id']}/test", data={"csrf_token": "offline-token"}).status_code == 302
    assert check.call_count == 51
    for path in ("/accounts/new", "/accounts/import"):
        assert client.post(path, data={"csrf_token": "offline-token"}).status_code == 303
    assert check.call_count == 51  # Blocked additions never test a new account.
    with app.context():
        assert [dict(r) for r in get_db().execute("SELECT * FROM mail_accounts ORDER BY id")] == before


def test_all_51_locked_senders_process_jobs_in_parallel_without_duplicates(frozen_system, monkeypatch):
    app, accounts = frozen_system
    sent = []

    def simulate_send(account, job):
        message, recipients = build_message(account, job)
        assert str(message["From"]) == account["email_address"]
        assert recipients == [f"agent{account['id']}@example.test"]
        sent.append((account["id"], job["id"]))

    monkeypatch.setattr(worker, "send_job", simulate_send)
    with app.context():
        db = get_db()
        for account in accounts:
            db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at)
                VALUES(?,?,'Rental inquiry','Is this property available?','2020-01-01 00:00:00')""",
                (account["id"], f"agent{account['id']}@example.test"))
        db.commit()
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(lambda _: worker.process_one(app), range(51)))
    assert not worker.process_one(app)
    assert len(sent) == len(set(sent)) == 51
    assert {account_id for account_id, _ in sent} == set(range(1, 52))
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='sent'").fetchone()["n"] == 51
        assert [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")] == accounts


def test_all_51_locked_senders_handle_three_reply_rounds_in_the_original_threads(frozen_system, monkeypatch):
    app, accounts = frozen_system
    sent = []
    model = Mock(return_value={"action": "ask", "audience": "customer", "reply": "Could you confirm the available floor area?",
                               "updates": [], "confidence": 1, "reason": "offline simulation"})
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)

    def simulate_send(account, job):
        sent.append((account["id"], build_message(account, job)[0]))

    monkeypatch.setattr(auto_reply, "send_job", simulate_send)
    parents = {}
    for round_no in range(1, 4):
        for account in accounts:
            aid = account["id"]
            mail = EmailMessage()
            mail["From"] = f"agent{aid}@example.test"
            mail["To"] = account["email_address"]
            mail["Subject"] = "Re: rental inquiry"
            mail["Message-ID"] = f"<customer-{aid}-round-{round_no}@example.test>"
            if aid in parents:
                mail["In-Reply-To"] = parents[aid]
            mail.set_content("The property is available. Please confirm your requirements.")
            with app.context():
                assert auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"])) == 1
                assert auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"])) == 0
            sender_id, reply = sent[-1]
            assert sender_id == aid
            assert str(reply["From"]) == account["email_address"]
            assert str(reply["To"]) == f"agent{aid}@example.test"
            assert str(reply["In-Reply-To"]) == str(mail["Message-ID"])
            parents[aid] = str(reply["Message-ID"])
        assert len(sent) == 51 * round_no
        # Running retry scans without a new incoming mail must not send again.
        with app.context():
            for account in accounts:
                auto_reply._retry_due_messages(app, account)
        assert len(sent) == 51 * round_no
    assert len(sent) == 153
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM auto_reply_messages WHERE status='replied'").fetchone()["n"] == 153
        assert db.execute("SELECT COUNT(*) AS n FROM auto_reply_threads WHERE reply_count=3").fetchone()["n"] == 51
        assert [dict(r) for r in db.execute("SELECT * FROM mail_accounts ORDER BY id")] == accounts
