"""Cross-send policy: 10 distinct senders per recipient, balanced multi-day campaign."""
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from email_system import create_app
from email_system import launch_campaign as launch
from email_system.cross_send_migration import migrate
from email_system.db import get_db, init_db, SCHEMA
from email_system.outreach_quota import (CAP_MESSAGE, DUPLICATE_SENDER_MESSAGE, eligible, finish_outreach,
                                         reserve_outreach, used)
from email_system.rental_dispatch import guard_send, SuppressedRentalContact, schedule_openings

BEFORE = datetime(2026, 12, 29, 6, tzinfo=timezone.utc)
WORK = datetime(2026, 12, 29, 16, tzinfo=timezone.utc)
NEXT_DAY = datetime(2026, 12, 30, 16, tzinfo=timezone.utc)


def _app(config=None):
    options = {'TESTING': True, 'RENTAL_WORKFLOW': 'application', 'RENTAL_AUTONOMOUS_ENABLED': True,
               'RENTAL_SEND_TIMEZONE': 'America/Los_Angeles', 'RENTAL_PROGRESSIVE_DISCOVERY': True,
               'RENTAL_OPERATING_MODE': 'live', 'RENTFLOW_MANAGES_MAIL': True}
    options.update(config or {})
    return create_app(options)


def _accounts(db, count, prefix='sender'):
    for index in range(count):
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) "
                   "VALUES(?,?,'smtp.invalid',587,'starttls','test','unused')",
                   (str(index), f'{prefix}{index}@sender.test'))


def _contacts(db, count, prefix='broker', timezone_name='America/Los_Angeles'):
    for index in range(count):
        db.execute("INSERT INTO rental_contacts(email,timezone) VALUES(?,?)",
                   (f'{prefix}{index:03}@broker.test', timezone_name))


@pytest.fixture
def campaign_app():
    app = _app()
    with app.context():
        db = get_db()
        db.execute('DELETE FROM knowledge_emails'); db.execute('DELETE FROM knowledge_records')
        _accounts(db, 40)
        _contacts(db, 40)
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        db.commit()
    return app


def test_recipient_cap_ten_distinct_senders_and_duplicate_sender_blocked():
    app = _app({'MAIL_WORK_HOURS_ENABLED': False, 'MAIL_RECIPIENT_INTERVAL_MIN_SECONDS': 0,
                'MAIL_RECIPIENT_INTERVAL_MAX_SECONDS': 0, 'MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS': 0})
    with app.context():
        db = get_db()
        _accounts(db, 12)
        jobs = []
        for account in range(1, 12):
            jobs.append(db.execute(
                "INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_required,campaign_send) "
                "VALUES(?,'customer@example.com','s','b','2000-01-01 00:00:00',0,1) RETURNING id", (account,)
            ).fetchone()['id'])
        duplicate = db.execute(
            "INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_required,campaign_send) "
            "VALUES(1,'customer@example.com','s','b','2000-01-01 00:00:00',0,1) RETURNING id").fetchone()['id']
        db.commit()
        from email_system.limits import finish
        from email_system.worker import claim_one_job
        claimed = []
        while True:
            row = claim_one_job(db)
            if row is None:
                break
            claimed.append(dict(row))
            finish_outreach(db, row, success=True)
            finish(db, row['account_id'], f"job-{row['id']}", True)
            db.commit()
        assert len(claimed) == 10
        assert len({row['account_id'] for row in claimed}) == 10
        assert used(db, 'customer@example.com') == 10
        cancelled = {row['id']: row['error_message'] for row in db.execute(
            "SELECT id,error_message FROM mail_jobs WHERE status='cancelled'").fetchall()}
        assert cancelled.get(jobs[-1]) == CAP_MESSAGE
        assert cancelled.get(duplicate) == DUPLICATE_SENDER_MESSAGE


def test_cross_send_scheduler_ten_distinct_balanced_accounts_per_recipient(campaign_app):
    app = campaign_app
    with app.context():
        db = get_db()
        launch.configure(db, '2026-12-29', total=400, per_account=400)
        db.commit()
    assert [schedule_openings(app, BEFORE) for _ in range(3)] == [200, 200, 0]
    with app.context():
        db = get_db()
        openings = db.execute('SELECT recipient,account_id,job_id FROM rental_launch_openings').fetchall()
        assert len(openings) == 400 and len({row['job_id'] for row in openings}) == 400
        by_recipient = {}
        for row in openings:
            by_recipient.setdefault(row['recipient'], set()).add(row['account_id'])
        assert len(by_recipient) == 40
        assert all(len(accounts) == 10 for accounts in by_recipient.values())
        assert len({frozenset(accounts) for accounts in by_recipient.values()}) > 1
        counts = [row['n'] for row in db.execute(
            'SELECT account_id,COUNT(*) n FROM rental_launch_openings GROUP BY account_id').fetchall()]
        assert len(counts) == 40 and max(counts) - min(counts) <= 1
        jobs = db.execute("SELECT * FROM mail_jobs WHERE scheduled_inquiry=1").fetchall()
        assert len(jobs) == 400 and all(row['scheduled_at'] == '2026-12-29 16:00:00' for row in jobs)
        tasks = db.execute("SELECT task_key,account_id,recipient FROM rental_tasks WHERE kind='opening'").fetchall()
        assert len(tasks) == 400 and len({row['task_key'] for row in tasks}) == 400
        assert all(row['task_key'].startswith('opening:') for row in tasks)


def test_existing_single_opening_keeps_first_send_and_gains_nine_distinct_accounts():
    app = _app()
    with app.context():
        db = get_db()
        db.execute('DELETE FROM knowledge_emails'); db.execute('DELETE FROM knowledge_records')
        _accounts(db, 12)
        _contacts(db, 2)
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        launch.configure(db, '2026-12-29', total=20, per_account=20)
        existing_job = db.execute(
            "INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot,knowledge_required,scheduled_inquiry) "
            "VALUES(4,'broker000@broker.test','old subject','old body','2026-12-29 16:00:00','{}',0,1) RETURNING id"
        ).fetchone()['id']
        db.execute("INSERT INTO rental_launch_openings(campaign_id,recipient,account_id,job_id) VALUES('opening-2026-12-29','broker000@broker.test',4,?)",
                   (existing_job,))
        db.execute("INSERT INTO rental_tasks(task_key,account_id,recipient,kind,status,due_at,job_id) "
                   "VALUES('opening:broker000@broker.test',4,'broker000@broker.test','opening','queued','2026-12-29 16:00:00',?)",
                   (existing_job,))
        db.commit()
    assert schedule_openings(app, BEFORE) == 19
    with app.context():
        db = get_db()
        rows = db.execute("SELECT account_id,job_id FROM rental_launch_openings WHERE recipient='broker000@broker.test'").fetchall()
        assert len(rows) == 10 and len({row['account_id'] for row in rows}) == 10
        assert any(row['account_id'] == 4 and row['job_id'] == existing_job for row in rows)
        assert db.execute("SELECT subject FROM mail_jobs WHERE id=?", (existing_job,)).fetchone()['subject'] == 'old subject'
        assert db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE task_key='opening:broker000@broker.test'").fetchone()['n'] == 1
        assert db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE recipient='broker000@broker.test' AND kind='opening'").fetchone()['n'] == 10


def test_multi_day_campaign_does_not_expire_before_caps_and_continues_next_day(campaign_app):
    app = campaign_app
    with app.context():
        db = get_db()
        launch.configure(db, '2026-12-29', total=400, per_account=40, days=60)
        campaign = launch.current(db)
        assert campaign['ends_at'] > '2027-02-01 00:00:00'
        db.commit()
    assert schedule_openings(app, BEFORE) == 200
    assert schedule_openings(app, NEXT_DAY) == 200
    with app.context():
        db = get_db()
        campaign = launch.current(db)
        assert launch.expire(db, campaign, datetime(2027, 1, 15, 16, tzinfo=timezone.utc)) is False
        assert launch.current(db)['status'] in {'scheduled', 'running'}
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n'] == 400
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE scheduled_at='2026-12-30 16:00:00'").fetchone()['n'] == 200
        first = dict(db.execute("SELECT * FROM mail_jobs ORDER BY id LIMIT 1").fetchone())
        launch.guard(db, first, datetime(2027, 1, 15, 16, tzinfo=timezone.utc))
        ends = datetime.strptime(campaign['ends_at'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        assert launch.expire(db, campaign, ends) is True
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n'] == 0


def test_cross_send_migration_raises_caps_preserves_rows_and_is_idempotent():
    app = _app()
    with app.context():
        db = get_db()
        db.execute('DELETE FROM knowledge_emails'); db.execute('DELETE FROM knowledge_records')
        _accounts(db, 40)
        _contacts(db, 2)
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        launch.configure(db, '2026-12-29', total=5593, per_account=5593)
        job = db.execute(
            "INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_required,scheduled_inquiry) "
            "VALUES(1,'broker000@broker.test','s','b','2026-12-29 16:00:00',0,1) RETURNING id").fetchone()['id']
        db.execute("INSERT INTO rental_launch_openings(campaign_id,recipient,account_id,job_id) VALUES('opening-2026-12-29','broker000@broker.test',1,?)", (job,))
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','stop@broker.test','stop')")
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','stop2@broker.test','stop')")
        db.commit()
        result = migrate(db, apply=True)
        assert result['changed'] is True
        assert result['after']['max_openings'] == 55910 and result['after']['max_per_account'] == 55910
        assert result['after']['ends_at'] == '2027-06-30 02:00:00'
        assert result['openings'] == 1 and result['suppressions'] == 2
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n'] == 1
        campaign = launch.current(db)
        assert campaign['max_openings'] == 55910 and campaign['max_per_account'] == 55910
        assert campaign['ends_at'] == '2027-06-30 02:00:00'
        assert campaign['status'] == 'scheduled'
        second = migrate(db, apply=True)
        assert second['changed'] is False and second['openings'] == 1 and second['suppressions'] == 2
        assert db.execute("SELECT COUNT(*) n FROM rental_events WHERE kind='launch_cross_send_migration'").fetchone()['n'] == 1


def test_schema_migration_upgrades_old_primary_key_and_backfills_sender_identity(tmp_path):
    path = tmp_path / 'old.sqlite3'
    old_schema = SCHEMA.replace("PRIMARY KEY(campaign_id,recipient,account_id)", "PRIMARY KEY(campaign_id,recipient)")
    old_schema = old_schema.replace("    sender_identity TEXT NOT NULL DEFAULT '',\n", "")
    old_schema = old_schema.replace("CREATE INDEX IF NOT EXISTS idx_outreach_recipient_sender ON outreach_deliveries(recipient,sender_identity,state);\n", "")
    connection = sqlite3.connect(path)
    connection.executescript(old_schema)
    connection.execute("INSERT INTO mail_accounts(id,label,email_address,smtp_host,smtp_port,security,username,encrypted_password) "
                       "VALUES(1,'one','One@Sender.test','smtp.invalid',587,'starttls','u','p')")
    connection.execute("INSERT INTO mail_jobs(id,account_id,recipients,subject,body,scheduled_at) "
                       "VALUES(10,1,'broker@example.test','s','b','2026-12-29 16:00:00')")
    connection.execute("INSERT INTO rental_launch_campaigns(id,local_date,timezone,starts_at,ends_at,max_openings,max_per_account) "
                       "VALUES('opening-2026-12-29','2026-12-29','America/Los_Angeles','2026-12-29 16:00:00','2026-12-30 02:00:00',5593,5593)")
    connection.execute("INSERT INTO rental_launch_openings(campaign_id,recipient,account_id,job_id) "
                       "VALUES('opening-2026-12-29','broker@example.test',1,10)")
    connection.execute("INSERT INTO outreach_deliveries(job_id,recipient,state) VALUES(10,'broker@example.test','sent')")
    connection.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','stop@example.test','stop')")
    connection.commit()
    connection.close()
    app = create_app({'TESTING': True, 'DATABASE': str(path)})
    with app.context():
        db = get_db()
        pk = [row['name'] for row in sorted((row for row in db.execute('PRAGMA table_info(rental_launch_openings)').fetchall()
                                             if row['pk']), key=lambda row: row['pk'])]
        assert pk == ['campaign_id', 'recipient', 'account_id']
        assert db.execute('SELECT COUNT(*) n FROM rental_launch_openings').fetchone()['n'] == 1
        assert db.execute('SELECT sender_identity FROM outreach_deliveries').fetchone()['sender_identity'] == 'one@sender.test'
        assert db.execute('SELECT COUNT(*) n FROM rental_suppressions').fetchone()['n'] == 1
        db.execute("INSERT INTO mail_jobs(id,account_id,recipients,subject,body,scheduled_at) "
                   "VALUES(11,1,'broker@example.test','s','b','2026-12-29 16:00:00')")
        db.execute("INSERT INTO rental_launch_openings(campaign_id,recipient,account_id,job_id) "
                   "VALUES('opening-2026-12-29','broker@example.test',2,11)")
        db.commit()
        init_db()
        assert db.execute('SELECT COUNT(*) n FROM rental_launch_openings').fetchone()['n'] == 2
        assert db.execute('SELECT sender_identity FROM outreach_deliveries').fetchone()['sender_identity'] == 'one@sender.test'


def test_cross_sender_allowed_while_suppression_and_scheduler_skip_remain(campaign_app):
    app = campaign_app
    with app.context():
        db = get_db()
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','broker001@broker.test','stop')")
        db.execute("UPDATE rental_contacts SET owner_account_id=1 WHERE email='broker000@broker.test'")
        launch.configure(db, '2026-12-28', total=400, per_account=400, days=60)
        db.commit()
    assert schedule_openings(app, BEFORE) == 200
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) n FROM rental_launch_openings WHERE recipient='broker001@broker.test'").fetchone()['n'] == 0
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE recipients='broker001@broker.test'").fetchone()['n'] == 0
        job = db.execute("SELECT j.* FROM mail_jobs j JOIN rental_launch_openings o ON o.job_id=j.id "
                         "WHERE j.recipients='broker000@broker.test' AND j.account_id<>1 LIMIT 1").fetchone()
        assert job is not None
        guard_send(db, job)
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','broker000@broker.test','stop')")
        with pytest.raises(SuppressedRentalContact):
            guard_send(db, job)
