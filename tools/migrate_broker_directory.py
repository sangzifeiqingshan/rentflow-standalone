"""Populate typed broker columns in the selected instance; no email is sent."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def run(source_files=None):
    from email_system import create_app
    from email_system.db import get_db, begin_write
    from email_system.broker_directory import synchronize_profiles
    app = create_app({'START_WORKER': False})
    with app.context():
        db = get_db()
        before = {table: db.execute('SELECT COUNT(*) AS n FROM ' + table).fetchone()['n']
                  for table in ('mail_accounts', 'rental_contacts', 'mail_jobs', 'auto_reply_messages')}
        contacts = [tuple(r[k] for k in ('email', 'active', 'label', 'timezone', 'owner_account_id', 'source', 'updated_at'))
                    for r in db.execute('SELECT * FROM rental_contacts ORDER BY email')]
        switches = [tuple(r[k] for k in ('key', 'value')) for r in db.execute("SELECT key,value FROM settings WHERE key IN ('scheduled_inquiry_enabled','auto_reply_enabled','rental_followup_enabled') ORDER BY key")]
        db.commit(); begin_write(db)
        try:
            report = synchronize_profiles(db,source_files)
            after = {table: db.execute('SELECT COUNT(*) AS n FROM ' + table).fetchone()['n'] for table in before}
            unchanged = contacts == [tuple(r[k] for k in ('email', 'active', 'label', 'timezone', 'owner_account_id', 'source', 'updated_at'))
                                     for r in db.execute('SELECT * FROM rental_contacts ORDER BY email')]
            if before != after or not unchanged:
                raise RuntimeError('Existing business data unexpectedly changed')
            after_switches = [tuple(r[k] for k in ('key', 'value')) for r in db.execute("SELECT key,value FROM settings WHERE key IN ('scheduled_inquiry_enabled','auto_reply_enabled','rental_followup_enabled') ORDER BY key")]
            if switches != after_switches:
                raise RuntimeError('Automation switches changed during import')
            db.commit()
        except Exception:
            db.rollback(); raise
        report.update(existing_business_counts=after, existing_contacts_unchanged=unchanged,
                      schema_fields=21, database='postgresql' if app.config.get('DATABASE_URL') else 'sqlite')
        print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', required=True, help='Apply to the explicitly configured instance')
    parser.add_argument('--source-hash', default='')
    parser.add_argument('--source-file', default='')
    args=parser.parse_args()
    if bool(args.source_hash)!=bool(args.source_file):
        parser.error('--source-hash and --source-file must be provided together')
    run({args.source_hash:args.source_file} if args.source_hash else {})
