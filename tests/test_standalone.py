"""Verify that extraction does not reintroduce the source runtime or business data."""
from email_system import create_app, knowledge
from email_system.db import get_db


def test_normal_seed_is_empty_and_does_not_restore_contacts(synthetic_listing_seed, monkeypatch):
    monkeypatch.setattr(knowledge, 'seed_if_empty', synthetic_listing_seed)
    runtime = create_app({'TESTING': True})
    with runtime.context():
        database = get_db()
        for table in ('knowledge_records', 'knowledge_emails', 'mail_accounts', 'mail_jobs'):
            assert database.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


def test_runtime_requires_explicit_background_worker_and_remote_host(monkeypatch):
    monkeypatch.delenv('DATABASE_REMOTE_HOST', raising=False)
    runtime = create_app({'TESTING': True})
    assert runtime.config['START_WORKER'] is False
    assert runtime.config['DATABASE_REMOTE_HOST'] == ''
    assert 'mail_worker' not in runtime.extensions
