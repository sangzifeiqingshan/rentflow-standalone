"""Queue crossed automatic inquiries once per sender and registered recipient."""

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contact_timezone import estimate_contact_timezone, next_working_window, working_hours_config
from .db import begin_write, get_db
from .rentflow_agent.service import opening_for_mail, property_from_snapshot
from .outreach_quota import LIMIT


def inquiry_settings(database):
    """Automatic outreach always covers all bound senders; zero denotes that mode."""
    row = database.execute(
        "SELECT value FROM settings WHERE key='scheduled_inquiry_enabled'"
    ).fetchone()
    if row is None:
        from .rental_autonomy import enabled
        return enabled(),0
    return row['value']=='1',0


def _existing_openings(database):
    """Count each sender's recorded opening, including its retained automatic ledger."""
    existing = {(row["account_id"], row["recipient"]): row["job_id"] for row in database.execute(
        "SELECT account_id,recipient,job_id FROM scheduled_sender_inquiries"
    ).fetchall()}
    for row in database.execute(
        """SELECT id,account_id,recipients FROM mail_jobs
           WHERE external_thread_key='' AND knowledge_snapshot<>''
           AND (account_pool=0 OR status='sent' OR outbound_id<>'')
           AND (status IN ('queued','sending','sent') OR outbound_id<>'')
           ORDER BY id"""
    ).fetchall():
        existing.setdefault((row["account_id"], row["recipients"].strip().lower()), row["id"])
    return existing


def enqueue_scheduled_inquiries(app, now=None):
    """Persist a rotated sender/recipient matrix without making SMTP or model calls."""
    from .rental_requirements import enabled
    if enabled(app.config):
        from .rental_dispatch import schedule_openings
        return schedule_openings(app,now)
    now = now or datetime.now(timezone.utc)
    with app.context():
        database = get_db()
        enabled, _ = inquiry_settings(database)
        start, end = working_hours_config(app.config)
        database.commit()
        if not enabled or start >= end:
            return 0

        begin_write(database)
        enabled, _ = inquiry_settings(database)
        accounts = database.execute("SELECT id FROM mail_accounts ORDER BY id").fetchall()
        if not enabled or not accounts:
            database.commit()
            return 0

        # Pin legacy automatic pool jobs to their recorded sender, preserving old sends.
        database.execute("""UPDATE mail_jobs SET account_pool=0
                            WHERE scheduled_inquiry=1 AND status='queued' AND attempts=0""")
        existing = _existing_openings(database)
        # Backfill the per-sender ledger before creating any new coverage.
        for row in database.execute(
            """SELECT id,account_id,recipients,knowledge_snapshot FROM mail_jobs
               WHERE scheduled_inquiry=1 AND account_pool=0 ORDER BY id"""
        ).fetchall():
            address = str(property_from_snapshot(row["knowledge_snapshot"]).get("address") or "").strip().lower()
            database.execute(
                """INSERT INTO scheduled_sender_inquiries(account_id,recipient,address_key,job_id)
                   VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
                (row["account_id"], row["recipients"].strip().lower(), address, row["id"]),
            )
            existing.setdefault((row["account_id"], row["recipients"].strip().lower()), row["id"])

        recipients = {}
        for row in database.execute(
            """SELECT r.*,LOWER(TRIM(r.address)) AS address_key,LOWER(e.email) AS recipient
               FROM knowledge_records r JOIN knowledge_emails e ON e.record_id=r.id
               WHERE TRIM(r.address)<>''
               AND NOT EXISTS (SELECT 1 FROM mail_accounts a WHERE LOWER(a.email_address)=LOWER(e.email))
               ORDER BY r.id,e.email"""
        ):
            record = dict(row)
            email, address_key = record.pop("recipient"), record.pop("address_key")
            if email in recipients:
                continue
            estimate = estimate_contact_timezone(record)
            zone = estimate["timezone"]
            if not zone:
                continue
            try:
                ZoneInfo(zone)
            except (ValueError, ZoneInfoNotFoundError):
                continue
            recipients[email] = (record, address_key, estimate)

        targets = list(recipients)
        from .rental_contacts import outreach_block_reason
        blocked = {email for email in targets if outreach_block_reason(database, email)}
        capped = {row["recipient"] for row in database.execute(
            """SELECT recipient FROM outreach_deliveries WHERE state IN ('reserved','sent','uncertain')
               GROUP BY recipient HAVING COUNT(*)>=?""", (LIMIT,),
        ).fetchall()}
        limit = max(1, min(100, int(app.config["MAX_CAMPAIGN_RECIPIENTS"])))
        created = 0
        for round_index in range(len(targets)):
            for offset, account in enumerate(accounts):
                # Shift the initial recipient for each sender, then rotate through all.
                email = targets[(round_index + offset) % len(targets)]
                record, address_key, estimate = recipients[email]
                key = (account["id"], email)
                if email in capped or email in blocked:
                    continue
                if key in existing:
                    database.execute(
                        """INSERT INTO scheduled_sender_inquiries(account_id,recipient,address_key,job_id)
                           VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
                        (*key, address_key, existing[key]),
                    )
                    continue
                scheduled = next_working_window(estimate["timezone"], now, start, end, weekdays_only=True)
                snapshot = json.dumps({
                    "email": email, "records": [record], "personalize_opening": True,
                    "recipient_timezone": estimate,
                }, ensure_ascii=False)
                subject, body = opening_for_mail(snapshot)
                job = database.execute(
                    """INSERT INTO mail_jobs(account_id,recipients,subject,body,is_html,scheduled_at,
                                             knowledge_snapshot,knowledge_required,scheduled_inquiry,account_pool)
                       VALUES(?,?,?,?,0,?,?,1,1,0) RETURNING id""",
                    (account["id"], email, subject, body, scheduled.strftime("%Y-%m-%d %H:%M:%S"), snapshot),
                ).fetchone()
                database.execute(
                    """INSERT INTO scheduled_sender_inquiries(account_id,recipient,address_key,job_id)
                       VALUES(?,?,?,?)""", (*key, address_key, job["id"]),
                )
                existing[key] = job["id"]
                created += 1
                if created >= limit:
                    database.commit()
                    return created
        database.commit()
        return created


def registered_scheduled_inquiry(database, job_id):
    """Require the assigned sender, recipient and property to remain registered."""
    from .rental_requirements import enabled
    if enabled():
        from .rental_dispatch import registered_opening
        return registered_opening(database,job_id)
    return database.execute(
        """SELECT 1 FROM scheduled_sender_inquiries s JOIN mail_jobs j ON j.id=s.job_id
           JOIN knowledge_emails e ON LOWER(e.email)=s.recipient
           JOIN knowledge_records r ON r.id=e.record_id AND LOWER(TRIM(r.address))=s.address_key
           WHERE s.job_id=? AND s.account_id=j.account_id AND NOT EXISTS (
               SELECT 1 FROM mail_accounts a WHERE LOWER(a.email_address)=s.recipient
           ) LIMIT 1""", (job_id,),
    ).fetchone() is not None
