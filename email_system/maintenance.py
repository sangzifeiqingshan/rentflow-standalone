"""Daily recoverable snapshots and bounded retention for operational history."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from .db import begin_write, get_db


def _snapshot_database(app, directory):
    url = app.config["DATABASE_URL"]
    if url:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        with psycopg.connect(url, connect_timeout=10) as connection:
            server_version = connection.info.server_version
        parameters = conninfo_to_dict(url)
        env = os.environ.copy()
        if "password" in parameters:
            env["PGPASSWORD"] = parameters.pop("password")
        raw = directory / "postgres.raw"
        subprocess.run(["pg_dump", "--no-password", "--format=plain",
                        "--file", str(raw), "--dbname", make_conninfo(**parameters)],
                       env=env, check=True, timeout=300, capture_output=True)
        # Newer pg_dump emits this session setting even for PostgreSQL 16 sources.
        with raw.open("rb") as source, (directory / "postgres.sql").open("wb") as destination:
            for line in source:
                if line.startswith(b"-- Name:"):
                    destination.write(line)
                    break
                if server_version >= 170000 or line.rstrip(b"\r\n") != b"SET transaction_timeout = 0;":
                    destination.write(line)
            shutil.copyfileobj(source, destination)
        raw.unlink()
    else:
        uri = Path(app.config["DATABASE"]).resolve().as_uri() + "?mode=ro"
        from contextlib import closing

        with closing(sqlite3.connect(uri, uri=True)) as source:
            with closing(sqlite3.connect(directory / "database.sqlite3")) as destination:
                source.backup(destination)


def _snapshot_redis(app, directory):
    if app.config["QUEUE_BACKEND"] != "celery":
        return
    target = urlsplit(app.config["REDIS_URL"])
    if target.scheme not in ("redis", "rediss") or not target.hostname:
        raise ValueError("备份需要 redis:// 或 rediss:// 地址")
    env = os.environ.copy()
    if target.password is not None:
        env["REDISCLI_AUTH"] = unquote(target.password)
    command = ["redis-cli", "-h", target.hostname, "-p", str(target.port or 6379)]
    if target.scheme == "rediss":
        command.append("--tls")
    if target.username:
        command.extend(["--user", unquote(target.username)])
    snapshot = directory / "redis.rdb"
    subprocess.run(command + ["--rdb", str(snapshot)], env=env, check=True, timeout=120, capture_output=True)
    with snapshot.open("rb") as stream:
        if stream.read(5) != b"REDIS":
            raise ValueError("Redis 备份文件无效")


def _cleanup(database, cutoff):
    """Keep active deliveries and conversation records; prune terminal history and old request keys."""
    begin_write(database)
    try:
        for table in ("integration_requests", "knowledge_import_requests", "integration_send_audit", "attachment_parse_cache"):
            database.execute(f"DELETE FROM {table} WHERE created_at<?", (cutoff,))
        database.execute(
            """DELETE FROM integration_deliveries WHERE status IN ('delivered','failed')
               AND next_attempt_at<? AND COALESCE(delivered_at,next_attempt_at)<?""", (cutoff, cutoff),
        )
        database.execute(
            """DELETE FROM integration_events WHERE created_at<?
               AND NOT EXISTS (SELECT 1 FROM integration_deliveries d WHERE d.event_id=integration_events.id)""",
            (cutoff,),
        )
        database.execute("DELETE FROM internal_qa_backups WHERE created_at<?", (cutoff,))
        database.execute(
            """DELETE FROM mail_jobs WHERE status IN ('failed','cancelled')
               AND COALESCE(NULLIF(failed_at,''),scheduled_at)<?""", (cutoff,),
        )
        database.commit()
    except Exception:
        database.rollback()
        raise


def run_daily_maintenance(app, now=None):
    """Publish today's ZIP atomically, then apply retention after a successful backup."""
    now = now or datetime.now(timezone.utc)
    root = Path(app.config["BACKUP_DIRECTORY"] or Path(app.instance_path) / "system_backups").resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = now.date().isoformat()
    archive = root / f"mailpilot-{stamp}.zip"
    completed = root / f"mailpilot-{stamp}.done"
    if completed.exists() and archive.exists():
        from .backup_recovery import verify_archive
        verify_archive(archive)
        return
    if not archive.exists():
        with TemporaryDirectory(dir=root) as temporary:
            directory = Path(temporary)
            _snapshot_database(app, directory)
            _snapshot_redis(app, directory)
            draft = directory / "backup.zip"
            with ZipFile(draft, "w", ZIP_DEFLATED) as backup:
                draft.chmod(0o600)
                for file in directory.iterdir():
                    if file != draft:
                        backup.write(file, file.name)
                instance = Path(app.instance_path)
                for filename in ("credential.key", "session.key", "feishu_webhook.url"):
                    if (instance / filename).is_file():
                        backup.write(instance / filename, f"instance/{filename}")
                for file in (instance / "backups").glob("knowledge-*.json"):
                    if file.is_file():
                        backup.write(file, f"instance/backups/{file.name}")
                backup.writestr("restore-settings.json", json.dumps({
                    key: app.config[key] for key in ("CREDENTIAL_KEY", "SECRET_KEY") if app.config.get(key)
                }))
            from .backup_recovery import append_manifest
            append_manifest(draft,app)
            from .backup_recovery import verify_archive
            verify_archive(draft)
            os.replace(draft, archive)
    from .backup_recovery import verify_archive
    verify_archive(archive)
    cutoff = (now - timedelta(days=app.config["HISTORY_KEEP_DAYS"])).strftime("%Y-%m-%d %H:%M:%S")
    with app.context():
        _cleanup(get_db(), cutoff)
    oldest = (now.date() - timedelta(days=app.config["BACKUP_KEEP_DAYS"] - 1)).isoformat()
    for file in root.iterdir():
        match = re.fullmatch(r"mailpilot-(\d{4}-\d{2}-\d{2})\.(zip|done)", file.name)
        if match and match[1] < oldest and file.is_file() and not file.is_symlink():
            file.unlink()
    completed.touch(mode=0o600, exist_ok=True)
