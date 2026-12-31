"""SQLite/PostgreSQL database lifecycle and compatibility helpers."""

import re
import sqlite3
import time

import click
from .runtime import current_runtime, g


def begin_write(database, attempts=5):
    """以有限退避开始写事务，降低 SQLite 并发轮询时的锁冲突。"""
    for attempt in range(max(1, attempts)):
        try:
            database.execute("BEGIN IMMEDIATE")
            return
        except Exception as exc:
            database.rollback()
            detail = str(exc).lower()
            if not any(token in detail for token in ("locked", "busy", "deadlock", "serialization")):
                raise
            if attempt + 1 == attempts:
                raise
            time.sleep(0.1 * (attempt + 1))


def _postgres_schema():
    """将现有 SQLite DDL 转换为 PostgreSQL 可执行 DDL。"""
    schema = SCHEMA.replace("COLLATE NOCASE", "")
    schema = schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    return re.sub(r"\bBLOB\b", "BYTEA", schema)


class _PostgresConnection:
    """把项目使用的问号占位符和少量 SQLite 语法适配到 psycopg。"""
    def __init__(self, connection):
        self._connection = connection

    @staticmethod
    def _translate(sql):
        sql = sql.replace("BEGIN IMMEDIATE", "BEGIN")
        ignore = "INSERT OR IGNORE" in sql
        replace = "INSERT OR REPLACE" in sql
        sql = sql.replace("INSERT OR IGNORE", "INSERT")
        sql = sql.replace("GROUP_CONCAT(e.email)", "STRING_AGG(e.email, ',')")
        sql = sql.replace("GROUP_CONCAT(", "STRING_AGG(")
        sql = sql.replace("e.email=? COLLATE NOCASE", "LOWER(e.email)=LOWER(?)")
        sql = sql.replace("CURRENT_TIMESTAMP", "to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')")
        sql = sql.replace("COLLATE NOCASE", "")
        sql = re.sub(r"INSERT OR REPLACE INTO settings", "INSERT INTO settings", sql, flags=re.I)
        sql = re.sub(r"INSERT OR REPLACE INTO login_attempts", "INSERT INTO login_attempts", sql, flags=re.I)
        sql = re.sub(r"INSERT OR REPLACE INTO auto_reply_poll_state", "INSERT INTO auto_reply_poll_state", sql, flags=re.I)
        sql = sql.replace("?", "%s")
        if ignore:
            sql += " ON CONFLICT DO NOTHING"
        if replace and "INSERT INTO settings" in sql:
            sql += " ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
        if "INSERT INTO login_attempts" in sql:
            sql += " ON CONFLICT (client_key) DO UPDATE SET failures=EXCLUDED.failures, locked_until=EXCLUDED.locked_until"
        if replace and "INSERT INTO auto_reply_poll_state" in sql:
            sql += " ON CONFLICT (account_id) DO UPDATE SET next_poll_at=EXCLUDED.next_poll_at"
        return sql

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("PRAGMA"):
            raise RuntimeError("PostgreSQL 不支持 PRAGMA，请使用 information_schema")
        # PostgreSQL 的普通 BEGIN 不会像 SQLite 一样锁定领取操作。
        if sql.strip() == "BEGIN IMMEDIATE":
            return self._connection.execute("SELECT pg_advisory_xact_lock(7351101)")
        if sql.strip() == "BEGIN":
            return self._connection.execute("SELECT pg_advisory_xact_lock(7351102)")
        return self._connection.execute(self._translate(sql), params or None)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def _is_postgres(app):
    """判断当前应用是否配置 PostgreSQL。"""
    return bool(app.config.get("DATABASE_URL"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS login_attempts (
    client_key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);

CREATE TABLE IF NOT EXISTS knowledge_import_requests (
    idempotency_key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS integration_requests (
    idempotency_key TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(idempotency_key, endpoint)
);

CREATE TABLE IF NOT EXISTS campaign_tokens (
    token TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS integration_send_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    batch_id TEXT NOT NULL,
    client_address TEXT NOT NULL,
    job_count INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_integration_send_audit_time ON integration_send_audit(created_at);

CREATE TABLE IF NOT EXISTS integration_webhooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    events TEXT NOT NULL DEFAULT '*',
    secret TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS inbound_webhook_events (
    source TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(source, event_id)
);

CREATE TABLE IF NOT EXISTS integration_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS integration_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    webhook_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT NOT NULL DEFAULT '',
    delivered_at TEXT,
    UNIQUE(event_id, webhook_id),
    FOREIGN KEY(event_id) REFERENCES integration_events(id) ON DELETE CASCADE,
    FOREIGN KEY(webhook_id) REFERENCES integration_webhooks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mail_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    email_address TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    smtp_host TEXT NOT NULL,
    smtp_port INTEGER NOT NULL,
    security TEXT NOT NULL CHECK(security IN ('ssl', 'starttls', 'none')),
    imap_host TEXT NOT NULL DEFAULT '',
    imap_port INTEGER NOT NULL DEFAULT 993,
    imap_security TEXT NOT NULL DEFAULT 'ssl',
    username TEXT NOT NULL,
    encrypted_password TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS mail_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    recipients TEXT NOT NULL,
    cc TEXT NOT NULL DEFAULT '',
    bcc TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    is_html INTEGER NOT NULL DEFAULT 0,
    scheduled_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued', 'sending', 'sent', 'failed', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    knowledge_snapshot TEXT NOT NULL DEFAULT '',
    template_subject TEXT NOT NULL DEFAULT '',
    template_body TEXT NOT NULL DEFAULT '',
    knowledge_required INTEGER NOT NULL DEFAULT 1,
    batch_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sent_at TEXT,
    FOREIGN KEY(account_id) REFERENCES mail_accounts(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_jobs_due ON mail_jobs(status, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_jobs_account_due ON mail_jobs(account_id,status,scheduled_at);
CREATE TABLE IF NOT EXISTS rental_launch_campaigns (
    id TEXT PRIMARY KEY,
    local_date TEXT NOT NULL,
    timezone TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    max_openings INTEGER NOT NULL CHECK(max_openings>0),
    max_per_account INTEGER NOT NULL CHECK(max_per_account>0),
    status TEXT NOT NULL DEFAULT 'scheduled',
    pause_reason TEXT NOT NULL DEFAULT '',
    resume_after TEXT NOT NULL DEFAULT '',
    failure_baseline_id INTEGER NOT NULL DEFAULT 0,
    reply_failure_baseline_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rental_launch_openings (
    campaign_id TEXT NOT NULL REFERENCES rental_launch_campaigns(id),
    recipient TEXT NOT NULL,
    account_id INTEGER NOT NULL,
    job_id INTEGER UNIQUE REFERENCES mail_jobs(id) ON DELETE SET NULL,
    last_status TEXT NOT NULL DEFAULT 'queued',
    last_error TEXT NOT NULL DEFAULT '',
    last_attempt INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(campaign_id,recipient,account_id)
);
CREATE INDEX IF NOT EXISTS idx_launch_job ON rental_launch_openings(job_id);
CREATE TABLE IF NOT EXISTS rental_launch_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL REFERENCES rental_launch_campaigns(id),
    job_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    result TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(campaign_id,job_id,attempt)
);

CREATE TABLE IF NOT EXISTS mail_account_drafts (
 id INTEGER PRIMARY KEY AUTOINCREMENT,email_address TEXT NOT NULL UNIQUE,
 label TEXT NOT NULL,display_name TEXT NOT NULL DEFAULT '',encrypted_password TEXT NOT NULL,
 config_json TEXT NOT NULL DEFAULT '{}',config_issue TEXT NOT NULL DEFAULT '',
 source_name TEXT NOT NULL DEFAULT '',file_sha256 TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS local_simulation_runs (
 id TEXT PRIMARY KEY,label TEXT NOT NULL,peer TEXT NOT NULL,account_id INTEGER NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS local_simulation_inputs (
 message_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,scenario TEXT NOT NULL,extraction_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_simulation_outbox (
 id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,message_id TEXT NOT NULL UNIQUE,
 parent_id TEXT NOT NULL,body TEXT NOT NULL,subject TEXT NOT NULL,recipient TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS mail_problem_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('job','reply')),
    source_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    next_retry_at TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    slow_attempts INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(kind,source_id)
);

CREATE TABLE IF NOT EXISTS inbox_summaries (
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    uid_validity BIGINT NOT NULL,
    message_uid BIGINT NOT NULL,
    content_hash TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '',
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(account_id, uid_validity, message_uid)
);

CREATE TABLE IF NOT EXISTS inbox_sync_state (
    account_id BIGINT PRIMARY KEY REFERENCES mail_accounts(id) ON DELETE CASCADE,
    uid_validity BIGINT NOT NULL DEFAULT 0,
    last_uid BIGINT NOT NULL DEFAULT 0,
    next_poll_at TEXT NOT NULL DEFAULT '',
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_until TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS inbox_sync_messages (
    account_id BIGINT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    uid_validity BIGINT NOT NULL,
    message_uid BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT '',
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_until TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL,
    PRIMARY KEY(account_id, uid_validity, message_uid)
);
CREATE INDEX IF NOT EXISTS idx_inbox_sync_due ON inbox_sync_messages(status,next_attempt_at);

CREATE TABLE IF NOT EXISTS inbox_exports (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'queued',
    accounts_json TEXT NOT NULL,
    account_index INTEGER NOT NULL DEFAULT 0,
    before_uid BIGINT,
    uid_validity BIGINT,
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS inbox_export_items (
    export_id TEXT NOT NULL REFERENCES inbox_exports(id) ON DELETE CASCADE,
    account_id BIGINT NOT NULL,
    uid_validity BIGINT NOT NULL,
    message_uid BIGINT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY(export_id, account_id, uid_validity, message_uid)
);

CREATE TABLE IF NOT EXISTS scheduled_inquiries (
    recipient TEXT NOT NULL,
    address_key TEXT NOT NULL,
    job_id BIGINT NOT NULL UNIQUE,
    PRIMARY KEY(recipient, address_key)
);

CREATE TABLE IF NOT EXISTS scheduled_sender_inquiries (
    account_id BIGINT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    recipient TEXT NOT NULL,
    address_key TEXT NOT NULL,
    job_id BIGINT NOT NULL UNIQUE,
    PRIMARY KEY(account_id, recipient)
);

CREATE TABLE IF NOT EXISTS recipient_delivery_limits (
    destination TEXT PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    owner TEXT NOT NULL DEFAULT '',
    available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    cooldown_seconds INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS outreach_deliveries (
    job_id BIGINT NOT NULL,
    recipient TEXT NOT NULL,
    state TEXT NOT NULL,
    sender_identity TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(job_id, recipient)
);
CREATE INDEX IF NOT EXISTS idx_outreach_recipient ON outreach_deliveries(recipient,state);

CREATE TABLE IF NOT EXISTS outreach_daily_limits (
    local_day TEXT NOT NULL,
    recipient TEXT NOT NULL,
    job_id BIGINT NOT NULL,
    account_id BIGINT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(local_day,recipient)
);
CREATE INDEX IF NOT EXISTS idx_outreach_daily_account ON outreach_daily_limits(local_day,account_id,state);
CREATE INDEX IF NOT EXISTS idx_jobs_recipient_status ON mail_jobs(LOWER(recipients),status);

CREATE TABLE IF NOT EXISTS knowledge_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT NOT NULL DEFAULT '',
    source_sheet TEXT NOT NULL DEFAULT '',
    source_row INTEGER NOT NULL DEFAULT 0,
    code TEXT NOT NULL DEFAULT '',
    sequence_no TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    price TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    property_url TEXT NOT NULL DEFAULT '',
    source_name TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS reply_knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    question TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);


CREATE TABLE IF NOT EXISTS knowledge_emails (
    record_id INTEGER NOT NULL,
    email TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY(record_id, email),
    FOREIGN KEY(record_id) REFERENCES knowledge_records(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_knowledge_email ON knowledge_emails(email);

CREATE TABLE IF NOT EXISTS internal_qa (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    scope_email TEXT NOT NULL DEFAULT '',
    source_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_internal_qa_scope ON internal_qa(scope_email);

CREATE TABLE IF NOT EXISTS internal_qa_import_requests (
    idempotency_key TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS internal_qa_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS auto_reply_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    thread_key TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'received',
    error_message TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    replied_at TEXT,
    UNIQUE(account_id, message_id),
    FOREIGN KEY(account_id) REFERENCES mail_accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auto_reply_dedup (
    account_id INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(account_id, message_id),
    FOREIGN KEY(account_id) REFERENCES mail_accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auto_reply_log_visibility (
    sender TEXT PRIMARY KEY,
    hidden_through_id BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS auto_reply_poll_state (
    account_id INTEGER PRIMARY KEY,
    next_poll_at TEXT NOT NULL,
    FOREIGN KEY(account_id) REFERENCES mail_accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS send_limits (
    account_id INTEGER PRIMARY KEY REFERENCES mail_accounts(id) ON DELETE CASCADE,
    day TEXT NOT NULL, used INTEGER NOT NULL, owner TEXT NOT NULL, available_at DOUBLE PRECISION NOT NULL,
    last_recipient_key TEXT NOT NULL DEFAULT '', recipient_available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    pending_recipient_key TEXT NOT NULL DEFAULT '', pending_recipient_delay INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS auto_reply_threads (
    account_id INTEGER NOT NULL,
    thread_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'new' CHECK(state IN ('new', 'processing', 'waiting_customer', 'paused', 'handoff')),
    reply_count INTEGER NOT NULL DEFAULT 0,
    manual_handoff INTEGER NOT NULL DEFAULT 0,
    last_inbound_at TEXT,
    last_replied_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(account_id, thread_key),
    FOREIGN KEY(account_id) REFERENCES mail_accounts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_auto_reply_thread ON auto_reply_messages(account_id, thread_key);

CREATE TABLE IF NOT EXISTS reply_detail_cache (
    reply_id BIGINT PRIMARY KEY REFERENCES auto_reply_messages(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    message_uid BIGINT,
    uid_validity BIGINT,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS external_inbound (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    thread_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    references_header TEXT NOT NULL DEFAULT '',
    omitted_attachments INTEGER NOT NULL DEFAULT 0,
    reply_job_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, message_id),
    FOREIGN KEY(account_id, thread_key) REFERENCES auto_reply_threads(account_id, thread_key) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS external_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbound_id INTEGER NOT NULL REFERENCES external_inbound(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    data BYTEA,
    direction TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_external_attachments_inbound ON external_attachments(inbound_id);

CREATE TABLE IF NOT EXISTS inbound_attachment_analysis (
    inbound_id BIGINT PRIMARY KEY REFERENCES external_inbound(id) ON DELETE CASCADE,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS attachment_parse_cache (
    content_hash TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rentflow_cases (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id) ON DELETE RESTRICT,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'starting',
    first_job_id BIGINT,
    last_job_id BIGINT,
    last_inbound_id BIGINT NOT NULL DEFAULT 0,
    claim_token TEXT NOT NULL DEFAULT '',
    ready_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_result TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rentflow_cases_ready ON rentflow_cases(state,ready_at);
CREATE TABLE IF NOT EXISTS mail_gateway_references (
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    gateway_id TEXT NOT NULL,
    outbound_id TEXT NOT NULL,
    PRIMARY KEY (account_id,gateway_id)
);
CREATE TABLE IF NOT EXISTS rentflow_turns (
    conversation_key TEXT NOT NULL,
    message_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (conversation_key,message_key),
    UNIQUE (conversation_key,version)
);
CREATE TABLE IF NOT EXISTS rentflow_finance_cases (
    case_id TEXT PRIMARY KEY,
    conversation_key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS rentflow_finance_outbox (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    ready_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_rentflow_finance_due ON rentflow_finance_outbox(status,ready_at);
CREATE TABLE IF NOT EXISTS rentflow_finance_refs (
    message_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    sender_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rentflow_finance_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS mail_job_attachments (
    job_id INTEGER NOT NULL REFERENCES mail_jobs(id) ON DELETE CASCADE,
    attachment_id INTEGER NOT NULL REFERENCES external_attachments(id) ON DELETE RESTRICT,
    PRIMARY KEY(job_id, attachment_id)
);

CREATE TABLE IF NOT EXISTS rentflow_case_progress (
    conversation_key TEXT PRIMARY KEY,
    last_message_key TEXT NOT NULL DEFAULT '',
    case_id TEXT NOT NULL DEFAULT '',
    property_id TEXT NOT NULL DEFAULT '',
    account_id INTEGER,
    recipient TEXT NOT NULL DEFAULT '',
    current_stage TEXT NOT NULL DEFAULT 'quote',
    stage_status TEXT NOT NULL DEFAULT 'in_progress',
    overall_status TEXT NOT NULL DEFAULT 'active',
    progress_percent INTEGER NOT NULL DEFAULT 0,
    next_item TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    handoff_reason TEXT NOT NULL DEFAULT '',
    state_version INTEGER NOT NULL DEFAULT 0,
    last_inbound_id BIGINT NOT NULL DEFAULT 0,
    quote_status TEXT NOT NULL DEFAULT 'pending',
    rental_status TEXT NOT NULL DEFAULT 'pending',
    guarantee_status TEXT NOT NULL DEFAULT 'pending',
    bills_status TEXT NOT NULL DEFAULT 'pending',
    video_status TEXT NOT NULL DEFAULT 'pending',
    door_sign_video_status TEXT NOT NULL DEFAULT 'pending',
    tip_bills_status TEXT NOT NULL DEFAULT 'pending',
    tip_video_status TEXT NOT NULL DEFAULT 'pending',
    payment_status TEXT NOT NULL DEFAULT 'pending',
    payment_receipt_status TEXT NOT NULL DEFAULT 'pending',
    quote_amount NUMERIC(12,2),
    quote_currency TEXT NOT NULL DEFAULT '',
    rental_value INTEGER,
    guarantee_type TEXT NOT NULL DEFAULT '',
    tip_bills_amount NUMERIC(10,2),
    tip_video_amount NUMERIC(10,2),
    tip_total NUMERIC(10,2) NOT NULL DEFAULT 0,
    payment_method TEXT NOT NULL DEFAULT '',
    payment_receipt_id BIGINT,
    payment_notified_at TEXT NOT NULL DEFAULT '',
    payment_paid_at TEXT NOT NULL DEFAULT '',
    receipt_received_at TEXT NOT NULL DEFAULT '',
    last_turn_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rentflow_case_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_key TEXT NOT NULL,
    case_id TEXT NOT NULL DEFAULT '',
    artifact_type TEXT NOT NULL CHECK(artifact_type IN
        ('utility_bill','internet_bill','garbage_bill','video','door_sign_video','payment_receipt')),
    stage TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN
        ('pending','requested','in_progress','received','blocked','not_required')),
    branch TEXT NOT NULL DEFAULT '' CHECK(branch IN
        ('','direct','tip_required','tip_negotiating','tip_agreed','refused_even_with_tip','county_backup','manual')),
    branch_note TEXT NOT NULL DEFAULT '',
    tip_amount NUMERIC(10,2),
    tip_status TEXT NOT NULL DEFAULT 'none' CHECK(tip_status IN ('none','negotiating','agreed','refused')),
    evidence TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    attachment_id BIGINT,
    file_name TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,
    verified_by TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(conversation_key, artifact_type)
);
CREATE INDEX IF NOT EXISTS idx_rentflow_artifacts_case
    ON rentflow_case_artifacts(conversation_key, status);

CREATE TABLE IF NOT EXISTS rentflow_case_progress_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_key TEXT NOT NULL,
    case_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    item TEXT NOT NULL DEFAULT '',
    artifact_type TEXT NOT NULL DEFAULT '',
    old_status TEXT NOT NULL DEFAULT '',
    new_status TEXT NOT NULL DEFAULT '',
    old_value TEXT NOT NULL DEFAULT '',
    new_value TEXT NOT NULL DEFAULT '',
    old_branch TEXT NOT NULL DEFAULT '',
    new_branch TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'ai',
    turn_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rentflow_progress_events_case
    ON rentflow_case_progress_events(conversation_key, created_at);

CREATE TABLE IF NOT EXISTS mail_intent_analyses (
    id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    claim_token TEXT NOT NULL DEFAULT '',
    claimed_until TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rentflow_progress_analysis_applies (
    conversation_key TEXT NOT NULL,
    artifact_type TEXT NOT NULL,
    analysis_id TEXT NOT NULL,
    analysis_updated_at TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (conversation_key, artifact_type)
);

CREATE TABLE IF NOT EXISTS rental_application_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_key TEXT NOT NULL UNIQUE,
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id),
    recipient TEXT NOT NULL,
    thread_key TEXT NOT NULL DEFAULT '',
    property_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'collecting',
    state_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    last_message_key TEXT NOT NULL,
    handoff_delivery TEXT NOT NULL DEFAULT 'not_required',
    assigned_to TEXT NOT NULL DEFAULT '',
    operator_note TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rental_application_contact
    ON rental_application_cases(account_id, recipient);

CREATE TABLE IF NOT EXISTS rental_contacts (
    email TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT '',
    owner_account_id INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'operator',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS broker_contact_profiles (
    email TEXT PRIMARY KEY,
    intake_state TEXT NOT NULL,
    names_json TEXT NOT NULL DEFAULT '[]',
    companies_json TEXT NOT NULL DEFAULT '[]',
    source_rows_json TEXT NOT NULL DEFAULT '[]',
    source_hash TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS broker_directory_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broker_id TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL DEFAULT '',
    job_title TEXT NOT NULL DEFAULT '',
    office_name TEXT NOT NULL DEFAULT '',
    office_address TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    postal_code TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    scope_status TEXT NOT NULL DEFAULT '',
    business_email TEXT NOT NULL DEFAULT '',
    mobile_phone TEXT NOT NULL DEFAULT '',
    office_phone TEXT NOT NULL DEFAULT '',
    direct_phone TEXT NOT NULL DEFAULT '',
    unknown_phone TEXT NOT NULL DEFAULT '',
    license_numbers TEXT NOT NULL DEFAULT '',
    profile_urls TEXT NOT NULL DEFAULT '',
    source_codes TEXT NOT NULL DEFAULT '',
    biography_excerpt TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    source_hash TEXT NOT NULL,
    source_file TEXT NOT NULL DEFAULT '',
    source_sheet TEXT NOT NULL,
    source_row INTEGER NOT NULL CHECK(source_row>0),
    content_hash TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_hash,source_sheet,source_row)
);
CREATE TABLE IF NOT EXISTS broker_directory_emails (
    record_id INTEGER NOT NULL REFERENCES broker_directory_records(id) ON DELETE CASCADE,
    email TEXT NOT NULL REFERENCES broker_contact_profiles(email) ON DELETE CASCADE,
    PRIMARY KEY(record_id,email)
);
CREATE INDEX IF NOT EXISTS idx_broker_directory_email ON broker_directory_emails(email);
CREATE INDEX IF NOT EXISTS idx_broker_directory_name ON broker_directory_records(full_name);
CREATE INDEX IF NOT EXISTS idx_broker_directory_company ON broker_directory_records(company_name);
CREATE INDEX IF NOT EXISTS idx_broker_directory_city_state ON broker_directory_records(city,state);
CREATE INDEX IF NOT EXISTS idx_broker_directory_scope ON broker_directory_records(scope_status);
CREATE INDEX IF NOT EXISTS idx_broker_directory_source_id ON broker_directory_records(source_hash,broker_id);
CREATE TABLE IF NOT EXISTS rental_contact_links (
    alias TEXT PRIMARY KEY,
    canonical TEXT NOT NULL,
    account_id INTEGER,
    thread_key TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rental_contact_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id),
    message_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    canonical TEXT NOT NULL,
    thread_key TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    preview TEXT NOT NULL DEFAULT '',
    raw_message BLOB,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id,message_id)
);
CREATE TABLE IF NOT EXISTS rental_participant_links (
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id),
    thread_key TEXT NOT NULL,
    alias TEXT NOT NULL,
    canonical TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(account_id,thread_key,alias)
);
CREATE TABLE IF NOT EXISTS rental_contact_challenges (
    candidate_id INTEGER PRIMARY KEY REFERENCES rental_contact_candidates(id),
    token TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rental_company_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    category TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    data BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(role,category,sha256)
);
CREATE TABLE IF NOT EXISTS rental_document_deliveries (
    case_id INTEGER NOT NULL REFERENCES rental_application_cases(id),
    document_id INTEGER NOT NULL REFERENCES rental_company_documents(id),
    message_key TEXT NOT NULL,
    delivered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(case_id,document_id)
);
CREATE TABLE IF NOT EXISTS rental_execution_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES rental_application_cases(id),
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(provider,external_id)
);
CREATE TABLE IF NOT EXISTS rental_suppressions (
    scope TEXT NOT NULL,
    target TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(scope,target)
);
CREATE TABLE IF NOT EXISTS rental_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_key TEXT NOT NULL UNIQUE,
    root_key TEXT NOT NULL DEFAULT '',
    case_id INTEGER,
    account_id INTEGER,
    recipient TEXT NOT NULL DEFAULT '',
    thread_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    due_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    job_id INTEGER,
    owner TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rental_tasks_due ON rental_tasks(status,due_at);
CREATE INDEX IF NOT EXISTS idx_rental_tasks_job ON rental_tasks(job_id);
CREATE TABLE IF NOT EXISTS rental_materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES rental_application_cases(id),
    material_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'promised',
    attachment_id INTEGER,
    filename TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    due_at TEXT NOT NULL DEFAULT '',
    verified_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(case_id,material_type,filename)
);
CREATE TABLE IF NOT EXISTS rental_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER,
    root_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rental_lab_sessions (
    id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


from .landlord_knowledge import ARCHIVE_SCHEMA
SCHEMA += ARCHIVE_SCHEMA
from .company_library import SCHEMA as COMPANY_LIBRARY_SCHEMA
SCHEMA += COMPANY_LIBRARY_SCHEMA
from .call_requests import SCHEMA as CALL_REQUEST_SCHEMA
SCHEMA += CALL_REQUEST_SCHEMA
from .reply_resources import SCHEMA as REPLY_RESOURCE_SCHEMA
SCHEMA += REPLY_RESOURCE_SCHEMA
from .bounces import SCHEMA as BOUNCE_SCHEMA
SCHEMA += BOUNCE_SCHEMA
from .reply_memory import SCHEMA as REPLY_MEMORY_SCHEMA
SCHEMA += REPLY_MEMORY_SCHEMA
from .reply_pipeline import SCHEMA as REPLY_PIPELINE_SCHEMA
SCHEMA += REPLY_PIPELINE_SCHEMA


def _primary_key_columns(database, table, postgres):
    if postgres:
        rows = database.execute(
            """SELECT kcu.column_name AS name
               FROM information_schema.table_constraints tc
               JOIN information_schema.key_column_usage kcu
                 ON kcu.constraint_name=tc.constraint_name AND kcu.table_schema=tc.table_schema
               WHERE tc.table_schema=current_schema() AND tc.table_name=?
                 AND tc.constraint_type='PRIMARY KEY'
               ORDER BY kcu.ordinal_position""", (table,),
        ).fetchall()
        return [row["name"] for row in rows]
    rows = database.execute(f"PRAGMA table_info({table})").fetchall()
    return [row["name"] for row in sorted((row for row in rows if row["pk"]), key=lambda row: row["pk"])]


def _migrate_cross_send_schema(database, columns_for, postgres):
    """Idempotently allow 10 distinct senders per recipient and track sender identity."""
    delivery_columns = columns_for("outreach_deliveries")
    if "sender_identity" not in delivery_columns:
        database.execute("ALTER TABLE outreach_deliveries ADD COLUMN sender_identity TEXT NOT NULL DEFAULT ''")
    database.execute(
        "CREATE INDEX IF NOT EXISTS idx_outreach_recipient_sender ON outreach_deliveries(recipient,sender_identity,state)")
    database.execute("CREATE INDEX IF NOT EXISTS idx_jobs_account_due ON mail_jobs(account_id,status,scheduled_at)")
    database.execute("CREATE INDEX IF NOT EXISTS idx_rental_tasks_job ON rental_tasks(job_id)")
    database.execute(
        """UPDATE outreach_deliveries
           SET sender_identity = COALESCE(
               (SELECT LOWER(a.email_address) FROM mail_jobs j JOIN mail_accounts a ON a.id=j.account_id
                WHERE j.id=outreach_deliveries.job_id),
               (SELECT 'account:' || CAST(j.account_id AS TEXT) FROM mail_jobs j
                WHERE j.id=outreach_deliveries.job_id),
               '')
           WHERE sender_identity=''"""
    )
    target = ["campaign_id", "recipient", "account_id"]
    if _primary_key_columns(database, "rental_launch_openings", postgres) == target:
        return
    if postgres:
        constraint = database.execute(
            """SELECT tc.constraint_name AS name
               FROM information_schema.table_constraints tc
               WHERE tc.table_schema=current_schema() AND tc.table_name='rental_launch_openings'
                 AND tc.constraint_type='PRIMARY KEY' LIMIT 1"""
        ).fetchone()
        if constraint:
            database.execute(f'ALTER TABLE rental_launch_openings DROP CONSTRAINT "{constraint["name"]}"')
        database.execute("ALTER TABLE rental_launch_openings ADD PRIMARY KEY (campaign_id,recipient,account_id)")
        return
    database.execute(
        """CREATE TABLE rental_launch_openings_new (
            campaign_id TEXT NOT NULL REFERENCES rental_launch_campaigns(id),
            recipient TEXT NOT NULL,
            account_id INTEGER NOT NULL,
            job_id INTEGER UNIQUE REFERENCES mail_jobs(id) ON DELETE SET NULL,
            last_status TEXT NOT NULL DEFAULT 'queued',
            last_error TEXT NOT NULL DEFAULT '',
            last_attempt INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(campaign_id,recipient,account_id)
        )"""
    )
    database.execute(
        """INSERT INTO rental_launch_openings_new
           (campaign_id,recipient,account_id,job_id,last_status,last_error,last_attempt)
           SELECT campaign_id,recipient,account_id,job_id,last_status,last_error,last_attempt
           FROM rental_launch_openings"""
    )
    database.execute("DROP TABLE rental_launch_openings")
    database.execute("ALTER TABLE rental_launch_openings_new RENAME TO rental_launch_openings")
    database.execute("CREATE INDEX IF NOT EXISTS idx_launch_job ON rental_launch_openings(job_id)")


def get_db():
    """获取当前 任务执行上下文复用的数据库连接。"""
    if "db" not in g:
        if _is_postgres(current_runtime):
            try:
                import psycopg
                from psycopg.rows import dict_row
                g.db = _PostgresConnection(psycopg.connect(
                    current_runtime.config["DATABASE_URL"], row_factory=dict_row,
                    connect_timeout=10,
                ))
            except ImportError as exc:
                raise RuntimeError("使用 PostgreSQL 需要安装 psycopg[binary]") from exc
        else:
            g.db = sqlite3.connect(
                current_runtime.config["DATABASE"],
                detect_types=sqlite3.PARSE_DECLTYPES,
                timeout=max(1, current_runtime.config.get("DB_BUSY_TIMEOUT_MS", 60000) / 1000),
            )
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA journal_mode = WAL")
            g.db.execute(f"PRAGMA busy_timeout = {int(current_runtime.config.get('DB_BUSY_TIMEOUT_MS', 60000))}")
            g.db.execute("PRAGMA synchronous = NORMAL")
    return g.db


def close_db(_error=None):
    """在请求结束时关闭当前上下文的数据库连接。"""
    database = g.pop("db", None)
    if database is not None:
        database.close()


def init_db():
    """创建表结构、迁移旧字段并初始化知识库。"""
    database = get_db()
    if _is_postgres(current_runtime):
        database.execute("SELECT pg_advisory_xact_lock(7351103)")
    database.executescript(_postgres_schema() if _is_postgres(current_runtime) else SCHEMA)
    if _is_postgres(current_runtime):
        def columns_for(table):
            rows = database.execute(
                "SELECT column_name AS name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?",
                (table,),
            ).fetchall()
            return {row["name"] for row in rows}
    else:
        def columns_for(table):
            return {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}
    _migrate_cross_send_schema(database, columns_for, _is_postgres(current_runtime))
    for table, fields in {
        "auto_reply_poll_state": ("last_error_at",),
        "mail_jobs": ("outbound_id", "failed_at", "external_case_id", "external_thread_key", "reply_to_id", "references_header", "delivery_stage", "bounce_type", "bounced_at"),
        "auto_reply_threads": ("peer", "expected_id", "pending_id", "external_case_id"),
        "auto_reply_messages": ("question", "reply_body", "parent_id", "outbound_id", "failed_at", "evidence_json", "model_config_hash", "delivery_stage"),
        "rental_application_cases": ("root_key", "office_reference", "outcome", "outcome_note", "outcome_at", "last_inbound_at", "needs_attention"),
    }.items():
        present = columns_for(table)
        for field in fields:
            if field not in present:
                database.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    database.execute("UPDATE rental_application_cases SET root_key=conversation_key WHERE root_key=''")
    from .delivery_recovery import install
    install(database)
    from .mail_auth import install as install_sender_auth
    install_sender_auth(database)
    database.execute("CREATE INDEX IF NOT EXISTS idx_rental_cases_root ON rental_application_cases(root_key,status)")
    columns = columns_for("mail_jobs")
    limit_columns = columns_for("send_limits")
    for name, definition in {
        "last_recipient_key": "TEXT NOT NULL DEFAULT ''",
        "recipient_available_at": "DOUBLE PRECISION NOT NULL DEFAULT 0",
        "pending_recipient_key": "TEXT NOT NULL DEFAULT ''",
        "pending_recipient_delay": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in limit_columns:
            database.execute(f"ALTER TABLE send_limits ADD COLUMN {name} {definition}")
    if "manual_handoff" not in columns_for("auto_reply_threads"):
        database.execute("ALTER TABLE auto_reply_threads ADD COLUMN manual_handoff INTEGER NOT NULL DEFAULT 0")
    account_columns = columns_for("mail_accounts")
    if "imap_host" not in account_columns:
        database.execute("ALTER TABLE mail_accounts ADD COLUMN imap_host TEXT NOT NULL DEFAULT ''")
    if "imap_port" not in account_columns:
        database.execute("ALTER TABLE mail_accounts ADD COLUMN imap_port INTEGER NOT NULL DEFAULT 993")
    if "imap_security" not in account_columns:
        database.execute("ALTER TABLE mail_accounts ADD COLUMN imap_security TEXT NOT NULL DEFAULT 'ssl'")
    if "knowledge_snapshot" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN knowledge_snapshot TEXT NOT NULL DEFAULT ''")
    if "template_subject" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN template_subject TEXT NOT NULL DEFAULT ''")
    if "template_body" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN template_body TEXT NOT NULL DEFAULT ''")
    if "knowledge_required" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN knowledge_required INTEGER NOT NULL DEFAULT 1")
    if "batch_id" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
    if "started_at" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN started_at TEXT")
    if "account_pool" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN account_pool INTEGER NOT NULL DEFAULT 0")
    if "scheduled_inquiry" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN scheduled_inquiry INTEGER NOT NULL DEFAULT 0")
    if "campaign_send" not in columns:
        database.execute("ALTER TABLE mail_jobs ADD COLUMN campaign_send INTEGER NOT NULL DEFAULT 0")
    # Preserve coverage from the old shared queue before any worker can claim it.
    database.execute("""UPDATE mail_jobs SET account_pool=0
                        WHERE scheduled_inquiry=1 AND status='queued' AND attempts=0""")
    database.execute("""INSERT INTO scheduled_sender_inquiries(account_id,recipient,address_key,job_id)
                        SELECT j.account_id,s.recipient,s.address_key,s.job_id
                        FROM scheduled_inquiries s JOIN mail_jobs j ON j.id=s.job_id
                        WHERE 1=1 ON CONFLICT DO NOTHING""")
    database.execute("""UPDATE mail_jobs SET status='cancelled',error_message='已合并同一发件邮箱和收件邮箱的重复自动任务'
                        WHERE scheduled_inquiry=1 AND status='queued' AND attempts=0
                        AND EXISTS (SELECT 1 FROM scheduled_sender_inquiries s
                                    WHERE s.account_id=mail_jobs.account_id
                                    AND s.recipient=LOWER(mail_jobs.recipients) AND s.job_id<>mail_jobs.id)
                        AND NOT EXISTS (SELECT 1 FROM scheduled_sender_inquiries s WHERE s.job_id=mail_jobs.id)""")
    knowledge_columns = columns_for("knowledge_records")
    qa_columns = columns_for("internal_qa")
    if "external_id" not in qa_columns:
        database.execute("ALTER TABLE internal_qa ADD COLUMN external_id TEXT NOT NULL DEFAULT ''")
    database.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_internal_qa_external_id ON internal_qa(external_id) WHERE external_id<>''")
    if "content_hash" not in knowledge_columns:
        database.execute("ALTER TABLE knowledge_records ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
    database.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_content_hash ON knowledge_records(content_hash)")
    auto_reply_columns = columns_for("auto_reply_messages")
    if "retry_count" not in auto_reply_columns:
        database.execute("ALTER TABLE auto_reply_messages ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "next_retry_at" not in auto_reply_columns:
        database.execute("ALTER TABLE auto_reply_messages ADD COLUMN next_retry_at TEXT")
    if "content_hash" not in auto_reply_columns:
        database.execute("ALTER TABLE auto_reply_messages ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
    database.execute("CREATE INDEX IF NOT EXISTS idx_auto_reply_content ON auto_reply_messages(account_id, content_hash)")
    # 启动 Web/诊断进程不能重新领取其他 worker 正在发送的任务。
    from .outreach_quota import migrate_history
    migrate_history(database)
    from .account_audit import install
    install(database, postgres=_is_postgres(current_runtime))
    database.commit()  # Seed imports open their own write transaction.
    from .knowledge import seed_if_empty
    seed_if_empty(database)
    database.commit()


@click.command("init-db")
def init_db_command():
    """执行 init-db 命令初始化数据库。"""
    init_db()
    click.echo("数据库初始化完成。")


def init_app(app):
    """把数据库清理和 CLI 命令注册到 运行时。"""
    app.cli.add_command(init_db_command)
    from .account_audit import binding_lock_command
    app.cli.add_command(binding_lock_command)
