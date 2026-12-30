"""Simulate complete sender coverage and cross-account recipient exclusion."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from email_system import create_app
from email_system.db import get_db, init_db
from email_system.knowledge import replace_knowledge
from email_system.limits import finish
from email_system.scheduled_inquiry import enqueue_scheduled_inquiries
from email_system.worker import claim_one_job


@pytest.fixture()
def app(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "cross.sqlite3"),
                      "MAIL_RECIPIENT_INTERVAL_MIN_SECONDS": 600,
                      "MAIL_RECIPIENT_INTERVAL_MAX_SECONDS": 1200})
    monkeypatch.setattr("email_system.worker.merge_work_clock", lambda *args: True)
    with app.context():
        db = get_db()
        for index in range(3):
            db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                          username,encrypted_password) VALUES(?,?,'smtp.example.com',465,'ssl','test','unused')""",
                       (str(index), f"sender{index}@example.com"))
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        db.commit()
        replace_knowledge(db, [
            {"address": f"{index + 1} Market St, San Francisco CA 94105, USA",
             "emails": [f"contact{index}@example.com"]} for index in range(4)
        ])
    return app


def _enqueue(app):
    """Use a known working-time clock; no SMTP or model invocation is involved."""
    return enqueue_scheduled_inquiries(app, datetime(2026, 12, 21, 16, tzinfo=timezone.utc))


def test_every_sender_covers_all_recipients_once_with_rotated_order(app):
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: _enqueue(app), range(2))) == [0, 12]
    with app.context():
        db = get_db()
        jobs = db.execute("SELECT * FROM mail_jobs ORDER BY id").fetchall()
        assert len({(r["account_id"], r["recipients"]) for r in jobs}) == 12
        assert len({r["recipients"] for r in jobs[:3]}) == 3
        assert all(r["account_pool"] == 0 for r in jobs)
        for aid in {r["account_id"] for r in jobs}:
            assert len([r for r in jobs if r["account_id"] == aid]) == 4
        # Starting/stopping or editing a property's address does not resend coverage.
        db.execute("UPDATE knowledge_records SET address=address || ' Suite 1'")
        db.commit()
    assert _enqueue(app) == 0


def test_duplicate_property_records_do_not_multiply_recipient_coverage(app):
    with app.context():
        replace_knowledge(get_db(), [
            {"address": "1 Market St, San Francisco CA 94105, USA", "emails": ["contact@example.com"]},
            {"address": "2 Market St, San Francisco CA 94105, USA", "emails": ["contact@example.com"]},
        ])
    assert _enqueue(app) == 3
    assert _enqueue(app) == 0


def test_different_senders_never_claim_the_same_recipient_concurrently(app):
    _enqueue(app)
    with app.context():
        db = get_db()
        db.execute("UPDATE mail_jobs SET scheduled_at='2000-01-01 00:00:00'")
        db.commit()
    def claim():
        """Run each claim in its own worker connection."""
        with app.context():
            row = claim_one_job(get_db())
            return dict(row) if row else None
    with ThreadPoolExecutor(max_workers=3) as executor:
        jobs = list(executor.map(lambda _: claim(), range(3)))
    assert all(jobs)
    assert len({j["recipients"] for j in jobs}) == 3
    assert len({j["account_id"] for j in jobs}) == 3
    with app.context():
        db = get_db()
        for row in jobs:
            finish(db, row["account_id"], f"job-{row['id']}", True)
            db.execute("UPDATE mail_jobs SET status='sent',sent_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
        db.execute("UPDATE send_limits SET available_at=0,recipient_available_at=0")
        db.commit()
        # The untouched fourth recipient is available while the first three cool down.
        fourth = claim_one_job(db)
        assert fourth and fourth["recipients"] not in {r["recipients"] for r in jobs}
        assert db.execute("SELECT MIN(cooldown_seconds) AS n FROM recipient_delivery_limits").fetchone()["n"] >= 600


def test_new_sender_gets_full_list_without_resending_existing_senders(app):
    assert _enqueue(app) == 12
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                      username,encrypted_password) VALUES('new','new@example.com','smtp.example.com',465,'ssl','new','unused')""")
        db.commit()
    assert _enqueue(app) == 4
    assert _enqueue(app) == 0


def test_restart_and_legacy_ledger_keep_the_assigned_sender(app):
    assert _enqueue(app) == 12
    with app.context():
        db = get_db()
        original = [(r["id"], r["account_id"]) for r in db.execute("SELECT id,account_id FROM mail_jobs ORDER BY id")]
        row = db.execute("SELECT * FROM scheduled_sender_inquiries ORDER BY job_id LIMIT 1").fetchone()
        db.execute("INSERT INTO scheduled_inquiries VALUES(?,?,?)", (row["recipient"], row["address_key"], row["job_id"]))
        db.execute("DELETE FROM scheduled_sender_inquiries WHERE job_id=?", (row["job_id"],))
        db.execute("UPDATE mail_jobs SET account_pool=1 WHERE id=?", (row["job_id"],))
        db.commit()
        init_db()
        assert db.execute("SELECT COUNT(*) AS n FROM scheduled_sender_inquiries").fetchone()["n"] == 12
        assert original == [(r["id"], r["account_id"]) for r in db.execute("SELECT id,account_id FROM mail_jobs ORDER BY id")]
    assert _enqueue(app) == 0


def test_full_matrix_respects_ten_sender_cap_per_recipient(app, monkeypatch):
    from email_system import worker, limits

    assert _enqueue(app) == 12
    clock = datetime.now(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)

    monkeypatch.setattr(worker, "datetime", Clock)
    monkeypatch.setattr(limits, "datetime", Clock)
    sent = []
    monkeypatch.setattr(worker, "send_job", lambda account, job: sent.append((account["id"], job["recipients"])))
    monkeypatch.setattr(worker, "notify_mail_sent", lambda *args: None)
    with app.context():
        db = get_db()
        db.execute("UPDATE mail_jobs SET scheduled_at='2000-01-01 00:00:00'")
        db.commit()
    processed = 0
    for _ in range(12):
        if not worker.process_one(app):
            break
        processed += 1
        clock += timedelta(minutes=21)
    assert processed == 12
    assert len(sent) == len(set(sent)) == 12
    assert not worker.process_one(app)
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='sent'").fetchone()["n"] == 12
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='cancelled'").fetchone()["n"] == 0
        per_recipient = db.execute(
            "SELECT recipients, COUNT(*) AS n FROM mail_jobs WHERE status='sent' GROUP BY recipients").fetchall()
        assert {row["n"] for row in per_recipient} == {3}
