"""Persistent storage only for explicitly marked synthetic preview instances."""
import secrets
import sqlite3
from pathlib import Path
from cryptography.fernet import Fernet


def configuration(directory):
    root=Path(directory).resolve();root.mkdir(parents=True,exist_ok=True)
    database=root/'mailhub.sqlite3';credential=root/'credential.key';session=root/'session.key'
    if database.exists():
        with sqlite3.connect(database.as_uri()+'?mode=ro',uri=True) as db:
            try:row=db.execute("SELECT value FROM settings WHERE key='isolated_demo_marker'").fetchone()
            except sqlite3.Error:row=None
        if not row or row[0]!='synthetic-local-v1':raise ValueError('拒绝把已有业务数据库当作演示实例')
        if not credential.is_file():raise ValueError('演示凭据密钥丢失，禁止静默生成新密钥')
    if not credential.exists():credential.write_bytes(Fernet.generate_key());credential.chmod(0o600)
    if not session.exists():session.write_text(secrets.token_hex(32));session.chmod(0o600)
    return {'DATABASE':str(database),'CREDENTIAL_KEY':credential.read_text().strip(),'SECRET_KEY':session.read_text().strip()}
