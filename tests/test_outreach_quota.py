"""Verify lifetime campaign limits without contacting SMTP servers."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from email_system import create_app
from email_system.db import get_db, init_db
from email_system.limits import finish
from email_system.outreach_quota import eligible, finish_outreach, used
from email_system.worker import claim_one_job


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "quota.sqlite3"), "MAIL_WORK_HOURS_ENABLED": False,
                      "MAIL_RECIPIENT_INTERVAL_MIN_SECONDS": 0, "MAIL_RECIPIENT_INTERVAL_MAX_SECONDS": 0,
                      "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    with app.context():
        db = get_db()
        for index in range(21):
            account = db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,
                                  security,username,encrypted_password) VALUES(?,?,'invalid.example',465,
                                  'ssl','offline','unused') RETURNING id""",
                                 (str(index), f"sender{index}@example.com")).fetchone()["id"]
            db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,
                          knowledge_required,campaign_send) VALUES(?,'customer@example.com','Test','Test',
                          '2000-01-01 00:00:00',0,1)""", (account,))
        db.commit()
    return app


def _claim(app):
    """Simulate one independent worker connection and reserve only, never send."""
    with app.context():
        row = claim_one_job(get_db())
        return dict(row) if row else None


def test_concurrent_workers_reserve_at_most_ten_lifetime_slots(app):
    with ThreadPoolExecutor(max_workers=8) as executor:
        jobs = list(executor.map(lambda _: _claim(app), range(21)))
    assert sum(job is not None for job in jobs) == 10
    with app.context():
        db = get_db()
        assert used(db, "CUSTOMER@example.com") == 10
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='cancelled'").fetchone()["n"] == 11
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='sent'").fetchone()["n"] == 0


def test_success_survives_record_deletion_and_failed_attempt_refunds_slot(app):
    first = _claim(app)
    with app.context():
        db=get_db();finish_outreach(db,first);finish(db,first['account_id'],f"job-{first['id']}",False);db.commit()
        assert used(db, "customer@example.com") == 0
    second = _claim(app)
    with app.context():
        db = get_db()
        assert db.execute('SELECT state FROM outreach_deliveries WHERE job_id=?',(first['id'],)).fetchone()['state']=='released'
        finish_outreach(db,second,success=True)
        db.execute("DELETE FROM mail_jobs WHERE id=?", (second["id"],))
        db.commit()
        assert used(db, "customer@example.com") == 1
    for _ in range(9):
        job = _claim(app)
        assert job is not None
        with app.context():
            db = get_db(); finish_outreach(db, job, success=True); db.commit()
    with app.context():
        db = get_db()
        assert used(db, "customer@example.com") == 10
    assert _claim(app) is None


def test_uncertain_delivery_retains_slot_and_replies_are_excluded(app):
    job = _claim(app)
    with app.context():
        db = get_db()
        finish_outreach(db, job, uncertain=True)
        db.commit()
        assert used(db, "customer@example.com") == 1
        assert not eligible(db, job)  # Manual retry cannot resubmit an uncertain delivery.
        reply = dict(job, external_thread_key="reply-thread")
        assert eligible(db, reply)
        finish_outreach(db, reply, success=True)
        assert used(db, "customer@example.com") == 1


def test_legacy_ui_batches_are_backfilled_once_and_replies_not_counted(app):
    with app.context():
        db = get_db()
        db.execute("UPDATE mail_jobs SET campaign_send=0")
        db.execute("""UPDATE mail_jobs SET status='sent',knowledge_snapshot='{}',batch_id='abcdef0123456789'
                      WHERE id IN (1,2)""")
        db.execute("UPDATE mail_jobs SET external_thread_key='reply-thread' WHERE id=2")
        db.execute("DELETE FROM settings WHERE key='outreach_quota_v1'")
        db.commit()
        init_db()
        assert used(db, "customer@example.com") == 1
        db.execute("DELETE FROM mail_jobs WHERE id=1")
        db.commit()
        init_db()
        assert used(db, "customer@example.com") == 1


def test_automatic_inquiries_share_campaign_budget(app):
    with app.context():
        db = get_db()
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        db.execute("UPDATE mail_jobs SET campaign_send=0,scheduled_inquiry=1")
        db.commit()
    from unittest.mock import patch
    with patch("email_system.worker.merge_work_clock", return_value=True):
        # The recipient mutex lets one automatic inquiry reserve a slot first.
        assert _claim(app)
    with app.context():
        assert used(get_db(), "customer@example.com") == 1
