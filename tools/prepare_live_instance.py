"""Prepare a separate business instance, without queueing or sending mail.

Run config first; start only the owned PostgreSQL/Redis services; then run import.
Real credentials are re-encrypted with an independent persistent key.
"""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
INSTANCE = ROOT / 'instance/production'


def read_env(path):
    if not path.exists():
        return {}
    return {k.strip(): v.strip().strip('\"\'') for line in path.read_text(encoding='utf-8-sig').splitlines()
            if line.strip() and not line.lstrip().startswith('#') and '=' in line
            for k, v in [line.split('=', 1)]}


def prepare():
    from cryptography.fernet import Fernet
    INSTANCE.mkdir(parents=True, exist_ok=True)
    target = INSTANCE / 'runtime.env'
    if target.exists():
        print(json.dumps({'configuration': 'already_exists', 'secrets_displayed': False}))
        return
    runtime = INSTANCE / 'runtime'
    runtime.mkdir(exist_ok=True)
    base = read_env(ROOT / '.env')
    base.update(read_env(ROOT / 'artifacts/model-testing/provider.env'))
    password = secrets.token_hex(24)
    values = {
        'POSTGRES_PASSWORD': password,
        'DATABASE_URL': f'postgresql://rentflow_live:{password}@postgres:5432/rentflow_live',
        'REDIS_URL': 'redis://redis:6379/0', 'QUEUE_BACKEND': 'celery',
        'APP_HOST': '0.0.0.0', 'APP_PORT': '8000', 'LIVE_HTTP_PORT': '8011',
        'APP_TIMEZONE': 'Asia/Shanghai', 'MAILPILOT_INSTANCE_PATH': '/app/instance',
        'DATABASE_REMOTE_ENABLED': 'false', 'RENTAL_OPERATING_MODE': 'live',
        'RENTAL_AUTONOMOUS_ENABLED': 'true', 'RENTAL_WORKFLOW': 'application',
        'RENTAL_PROGRESSIVE_DISCOVERY':'true',
        'RENTAL_SEND_TIMEZONE':'America/Los_Angeles',
        'RENTAL_LAUNCH_REQUIRED':'true',
        'OUTREACH_DAILY_LIMIT_ENABLED':'true','OUTREACH_DAILY_TOTAL':'2400','OUTREACH_DAILY_PER_ACCOUNT':'60',
        'SECRET_KEY': secrets.token_hex(32), 'CREDENTIAL_KEY': Fernet.generate_key().decode(),
        'INTEGRATION_API_KEY': secrets.token_urlsafe(32),
        'SESSION_COOKIE_NAME': 'rentflow_live_session', 'SESSION_COOKIE_SECURE': 'false',
        'AUTO_REPLY_ENABLED': 'false', 'RENTAL_FOLLOWUP_ENABLED': 'false',
        'MAIL_WORK_HOURS_ENABLED': 'true', 'MAIL_WORK_START_HOUR': '8', 'MAIL_WORK_END_HOUR': '18',
        'MAIL_DAILY_LIMIT': '500', 'MAIL_MAX_RETRIES': '3', 'MAIL_RETRY_BACKOFF_SECONDS': '10',
        'MAIL_PROBLEM_RETRY_ENABLED': 'true', 'MAIL_TEST_MODE': 'false',
        'RENTAL_CONTACT_DEFAULT_TIMEZONE': '',
        'LLM_ENABLED': 'true', 'LLM_MODEL': 'glm-5.3-flash',
        'LLM_API_KEY': base.get('LLM_API_KEY', ''), 'LLM_BASE_URL': base.get('LLM_BASE_URL', ''),
        'LLM_TIMEOUT': base.get('LLM_TIMEOUT', '120'), 'LLM_CONNECT_TIMEOUT': '15',
        'LLM_TRUST_ENV': 'false', 'LLM_FALLBACK_SYSTEM_PROXY': 'false',
        'BACKUP_DIRECTORY': '/app/instance/system_backups',
        'LANDLORD_TEST_DATABASE': '/app/instance/isolated-tests/history.sqlite3',
        'RENTAL_TRIAL_DATABASE': '/app/instance/isolated-tests/trials.sqlite3',
        'FEISHU_WEBHOOK_URL': '', 'MAIL_TRUSTED_AUTH_SERVERS': '', 'MAIL_AUTH_HEADER_SANITIZED': 'false',
    }
    if not values['LLM_API_KEY'] or not values['LLM_BASE_URL']:
        raise RuntimeError('Existing model configuration is missing; no configuration written')
    target.write_text('\n'.join(k + '=' + v for k, v in values.items()) + '\n', encoding='utf-8')
    target.chmod(0o600)
    (runtime / 'credential.key').write_text(values['CREDENTIAL_KEY'], encoding='ascii')
    (runtime / 'session.key').write_text(values['SECRET_KEY'], encoding='ascii')
    (INSTANCE / 'admin-access.txt').write_text('URL: http://127.0.0.1:8011\nPassword: ' + secrets.token_urlsafe(24) + '\n', encoding='utf-8')
    (INSTANCE / 'admin-access.txt').chmod(0o600)
    print(json.dumps({'configuration': 'created', 'external_sending': 'paused', 'secrets_displayed': False}))


def import_business():
    from cryptography.fernet import Fernet
    from email_system import create_app
    from email_system.db import get_db, begin_write
    from email_system.security import encrypt_secret, hash_password
    from email_system.contact_timezone import estimate_contact_timezone
    from email_system.rental_contacts import save_contact
    values = read_env(INSTANCE / 'runtime.env')
    if not values:
        raise RuntimeError('Run config first')
    os.environ.update(values)
    os.environ['MAILPILOT_INSTANCE_PATH'] = str(INSTANCE / 'runtime')
    os.environ['DATABASE_URL'] = values['DATABASE_URL'].replace('@postgres:5432/', '@127.0.0.1:15440/')
    preview = ROOT / 'artifacts/local-preview/runtime'
    with sqlite3.connect((preview / 'mailhub.sqlite3').as_uri() + '?mode=ro', uri=True) as source:
        source.row_factory = sqlite3.Row
        senders = [dict(r) for r in source.execute("SELECT * FROM mail_accounts WHERE LOWER(email_address) LIKE '%@astnus.com'")]
        # Only the password verifier is retained, never demo jobs, states or subjects.
        stops = [dict(r) for r in source.execute("SELECT * FROM rental_suppressions WHERE scope='contact'")]
    if len(senders) != 20:
        raise RuntimeError('Expected 20 verified senders')
    access=(INSTANCE / 'admin-access.txt').read_text(encoding='utf-8')
    admin=hash_password(next(line.removeprefix('Password: ') for line in access.splitlines() if line.startswith('Password: ')))
    decrypt = Fernet((preview / 'credential.key').read_bytes().strip())
    accounts = [(r, decrypt.decrypt(r['encrypted_password'].encode()).decode()) for r in senders]
    with sqlite3.connect((ROOT / 'instance/business-contacts/brokers.sqlite3').as_uri() + '?mode=ro', uri=True) as source:
        source.row_factory = sqlite3.Row
        profiles = [dict(r) for r in source.execute('SELECT * FROM broker_contacts')]
        raw = defaultdict(list)
        source_files = {r['source_hash']:r['source_file'] for r in source.execute('SELECT source_hash,source_file FROM broker_import_batches')}
        for r in source.execute('''SELECT e.email,r.source_hash,r.source_sheet,r.source_row,r.raw_json
                FROM broker_row_emails e JOIN broker_source_rows r USING(source_hash,source_sheet,source_row)
                WHERE e.exclusion_reason='' '''):
            raw[r['email']].append({'source_hash': r['source_hash'], 'source_sheet': r['source_sheet'],
                                   'source_row': r['source_row'], 'data': json.loads(r['raw_json'])})
    app = create_app({'START_WORKER': False})
    with app.context():
        db = get_db()
        marker = db.execute("SELECT value FROM settings WHERE key='business_instance_marker'").fetchone()
        if marker:
            if marker['value'] != 'rentflow-live-v1':
                raise RuntimeError('Unexpected instance marker')
            print(json.dumps({'import': 'already_completed', 'sending_not_changed': True}))
            return
        if any(db.execute('SELECT COUNT(*) AS n FROM ' + table).fetchone()['n'] for table in
               ('mail_accounts', 'mail_jobs', 'knowledge_records', 'rental_contacts', 'auto_reply_messages')):
            raise RuntimeError('Business destination must start empty')
        db.commit(); begin_write(db)
        try:
            columns = ('label', 'email_address', 'display_name', 'smtp_host', 'smtp_port', 'security',
                       'imap_host', 'imap_port', 'imap_security', 'username', 'encrypted_password')
            for account, password in accounts:
                account['encrypted_password'] = encrypt_secret(password)
                db.execute('INSERT INTO mail_accounts(' + ','.join(columns) + ') VALUES(' + ','.join('?' for _ in columns) + ')',
                           [account[col] for col in columns])
            for profile in profiles:
                email = profile['email']; rows = raw[email]
                locations = [r['data'] for r in rows]
                zones = set()
                for row in locations:
                    address = ', '.join(str(row.get(k) or '') for k in ('city', 'state', 'postal_code'))
                    estimate = estimate_contact_timezone({'address': address})
                    if estimate.get('timezone'): zones.add(estimate['timezone'])
                zone = zones.pop() if len(zones) == 1 else ''
                label = ' / '.join(json.loads(profile['display_names_json']))
                save_contact(db, email, label, zone, source='broker_import')
                # Source scope labels are reference metadata, not a sending opt-out.
                db.execute('''INSERT INTO broker_contact_profiles(email,intake_state,names_json,companies_json,
                    source_rows_json,source_hash) VALUES(?,?,?,?,?,?)''',
                    (email, profile['intake_state'], profile['display_names_json'], profile['companies_json'],
                     json.dumps(rows, ensure_ascii=False), rows[0]['source_hash']))
            from email_system.broker_directory import synchronize_profiles
            synchronize_profiles(db, source_files)
            for row in stops:
                if row['target'] not in raw:
                    continue
                db.execute('INSERT INTO rental_suppressions(scope,target,reason) VALUES(?,?,?)',
                           ('contact', row['target'], row['reason']))
            for key, value in {'business_instance_marker': 'rentflow-live-v1', 'admin_password': admin,
                               'scheduled_inquiry_enabled': '0', 'auto_reply_enabled': '0',
                               'rental_followup_enabled': '0', 'work_hours_send_enabled': '1'}.items():
                db.execute('INSERT INTO settings(key,value) VALUES(?,?)', (key, value))
            db.commit()
        except Exception:
            db.rollback(); raise
        result = {'senders': len(accounts), 'contacts': len(profiles),
                  'active_candidates': db.execute('SELECT COUNT(*) AS n FROM rental_contacts WHERE active=1').fetchone()['n'],
                  'jobs': db.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n'],
                  'demo_rows_imported': 0, 'outreach': 'paused', 'database': 'independent_postgresql'}
        print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['config', 'import'])
    args = parser.parse_args()
    prepare() if args.action == 'config' else import_business()
