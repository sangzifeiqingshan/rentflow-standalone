"""Trace new sending accounts and optionally freeze additions without touching mail."""

import click
from .http_api import has_request_context, request

LOCK_KEY = "mail_account_additions_locked"
LOCK_MESSAGE = "已锁定新增发件邮箱；现有邮箱的编辑、收发和自动回复不受影响。"


def additions_locked(database):
    row = database.execute("SELECT value FROM settings WHERE key=?", (LOCK_KEY,)).fetchone()
    return bool(row and row["value"] == "1")


def install(database, postgres=False):
    """Install insert-only guards and audit triggers, including direct SQL inserts."""
    identity = "BIGSERIAL PRIMARY KEY" if postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    database.execute(f"""CREATE TABLE IF NOT EXISTS mail_account_audit (
        id {identity}, account_id INTEGER, email_address TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL, source_name TEXT NOT NULL DEFAULT '',
        file_sha256 TEXT NOT NULL DEFAULT '', client_address TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""")
    database.execute("INSERT INTO settings(key,value) VALUES(?, '0') ON CONFLICT(key) DO NOTHING", (LOCK_KEY,))
    if postgres:
        database.execute("""CREATE OR REPLACE FUNCTION mailpilot_guard_account_addition()
            RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE locked TEXT;
            BEGIN
                SELECT value INTO locked FROM settings
                    WHERE key='mail_account_additions_locked' FOR SHARE;
                IF locked='1' THEN
                    RAISE EXCEPTION 'New sending mailbox bindings are locked'
                        USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END $$""")
        database.execute("""CREATE OR REPLACE FUNCTION mailpilot_audit_account_addition()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO mail_account_audit(account_id,email_address,source,actor,created_at)
                    VALUES(NEW.id,NEW.email_address,'database_insert',current_user,
                           to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'));
                RETURN NEW;
            END $$""")
        database.execute("DROP TRIGGER IF EXISTS mailpilot_guard_account_addition ON mail_accounts")
        database.execute("""CREATE TRIGGER mailpilot_guard_account_addition BEFORE INSERT ON mail_accounts
            FOR EACH ROW EXECUTE FUNCTION mailpilot_guard_account_addition()""")
        database.execute("DROP TRIGGER IF EXISTS mailpilot_audit_account_addition ON mail_accounts")
        database.execute("""CREATE TRIGGER mailpilot_audit_account_addition AFTER INSERT ON mail_accounts
            FOR EACH ROW EXECUTE FUNCTION mailpilot_audit_account_addition()""")
    else:
        database.execute("""CREATE TRIGGER IF NOT EXISTS mailpilot_guard_account_addition
            BEFORE INSERT ON mail_accounts WHEN
            (SELECT value FROM settings WHERE key='mail_account_additions_locked')='1'
            BEGIN SELECT RAISE(ABORT, 'New sending mailbox bindings are locked'); END""")
        database.execute("""CREATE TRIGGER IF NOT EXISTS mailpilot_audit_account_addition
            AFTER INSERT ON mail_accounts BEGIN
                INSERT INTO mail_account_audit(account_id,email_address,source,actor,created_at)
                VALUES(NEW.id,NEW.email_address,'database_insert','database_connection',CURRENT_TIMESTAMP);
            END""")


def record_source(database, address, source_name="", file_sha256=""):
    """Enrich the insert trigger's entry within the same transaction; never log credentials."""
    if not has_request_context():
        return
    name = str(source_name).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable())[:200]
    database.execute("""UPDATE mail_account_audit SET source=?,source_name=?,file_sha256=?,
        client_address=?,actor=? WHERE account_id=(SELECT id FROM mail_accounts
        WHERE LOWER(email_address)=LOWER(?)) AND source='database_insert'""",
        ("file_import" if file_sha256 else "manual_binding", name, file_sha256,
         str(request.remote_addr or "")[:100], "authenticated_admin", address))


@click.command("mailbox-binding-lock")
@click.option("unlock", "--unlock", is_flag=True, help="Explicitly allow new sending accounts again.")
def binding_lock_command(unlock):
    """Freeze additions (default) or explicitly reopen them; existing mail is unaffected."""
    from .db import begin_write, get_db
    database = get_db()
    begin_write(database)
    database.execute("UPDATE settings SET value=? WHERE key=?", ("0" if unlock else "1", LOCK_KEY))
    database.execute("""INSERT INTO mail_account_audit(source,actor,created_at)
        VALUES(?, 'server_cli', CURRENT_TIMESTAMP)""", ("bindings_unlocked" if unlock else "bindings_locked",))
    database.commit()
    click.echo("已允许新增发件邮箱" if unlock else LOCK_MESSAGE)
