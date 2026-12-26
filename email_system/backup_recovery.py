"""Verify complete snapshots and restore only into a new, paused local directory."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path,PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

MAX_BYTES=8*1024**3


def file_digest(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for data in iter(lambda:stream.read(1024*1024),b''):digest.update(data)
    return digest.hexdigest()


def append_manifest(path,app):
    # Reopen after finalizing the central directory (also normalizes Windows names).
    with ZipFile(path,'a') as backup:
        files={}
        for info in backup.infolist():
            digest=hashlib.sha256()
            with backup.open(info) as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
            files[info.filename]={'bytes':info.file_size,'sha256':digest.hexdigest()}
        backup.writestr('manifest.json',json.dumps({'format_version':1,
            'database':'postgresql' if app.config.get('DATABASE_URL') else 'sqlite',
            'queue_snapshot_included':'redis.rdb' in files,'test_knowledge_included':False,'files':files},sort_keys=True))


def verify_archive(path):
    with ZipFile(path) as backup:
        infos=backup.infolist();names=[i.filename for i in infos]
        if len(names)!=len(set(names)):raise ValueError('备份有重复文件名')
        if sum(i.file_size for i in infos)>MAX_BYTES:raise ValueError('备份解压数据超过本地恢复上限')
        for info in infos:
            name=PurePosixPath(info.filename)
            if name.is_absolute() or '..' in name.parts or '\\' in info.filename or ':' in info.filename or stat.S_ISLNK(info.external_attr>>16):
                raise ValueError('备份包含不安全路径或链接')
            if not (info.filename in {'database.sqlite3','postgres.sql','redis.rdb','restore-settings.json','manifest.json',
                    'instance/credential.key','instance/session.key','instance/feishu_webhook.url'}
                    or re.fullmatch(r'instance/backups/knowledge-[A-Za-z0-9_.-]+\.json',info.filename)):
                raise ValueError('备份包含未支持的文件')
        if 'manifest.json' not in names or backup.getinfo('manifest.json').file_size>4*1024**2:
            raise ValueError('备份缺少有效校验清单；旧版备份需独立人工核对')
        manifest=json.loads(backup.read('manifest.json'))
        if manifest.get('format_version')!=1 or manifest.get('database') not in {'sqlite','postgresql'}:
            raise ValueError('备份清单版本或数据库类型无效')
        files=manifest.get('files')
        if not isinstance(files,dict) or set(files)!=(set(names)-{'manifest.json'}):raise ValueError('备份文件与清单不一致')
        expected='database.sqlite3' if manifest['database']=='sqlite' else 'postgres.sql'
        if expected not in files or ({'database.sqlite3','postgres.sql'}-{expected})&set(files):raise ValueError('备份数据库文件不完整或混用')
        for name,entry in files.items():
            if not isinstance(entry,dict) or entry.get('bytes')!=backup.getinfo(name).file_size or not re.fullmatch(r'[0-9a-f]{64}',str(entry.get('sha256',''))):
                raise ValueError('备份校验条目无效')
            digest=hashlib.sha256()
            with backup.open(name) as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
            if digest.hexdigest()!=entry['sha256']:raise ValueError('备份文件校验失败：'+name)
    return {'verified':True,'format_version':1,'database':manifest['database'],'files':len(files),
            'bytes':sum(e['bytes'] for e in files.values()),'queue_snapshot_included':'redis.rdb' in files,
            'test_knowledge_included':False,'archive_sha256':file_digest(path)}


def pause_restored_database(db):
    """Restored work is evidence to inspect, never an instruction to resend."""
    for key in ('auto_reply_enabled','scheduled_inquiry_enabled','rental_followup_enabled'):
        db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,'0'))
    note='恢复副本：投递结果待确认，已隔离旧任务，禁止自动重发'
    db.execute("UPDATE mail_jobs SET status='failed',error_message=? WHERE status IN ('queued','sending')",(note,))
    db.execute("UPDATE auto_reply_messages SET status='uncertain',error_message=?,next_retry_at=NULL WHERE status IN ('processing','retrying')",(note,))
    db.execute("UPDATE auto_reply_threads SET state='paused',manual_handoff=1,pending_id='' WHERE state<>'paused'")
    db.execute("UPDATE rental_tasks SET status='uncertain',note=? WHERE status='queued'",(note,))
    db.execute("UPDATE integration_deliveries SET status='failed' WHERE status IN ('queued','sending')")
    db.commit()


def restore_sqlite(archive,target):
    verified=verify_archive(archive)
    if verified['database']!='sqlite':raise ValueError('该命令只恢复SQLite；PostgreSQL请先在全新隔离数据库演练')
    target=Path(target).resolve()
    if target.exists():raise FileExistsError('恢复只允许使用尚不存在的新目录，不覆盖原实例')
    target.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='.rentflow-restore-',dir=target.parent) as temporary:
        draft=Path(temporary)/'recovered';draft.mkdir(mode=0o700)
        with ZipFile(archive) as backup:
            for info in backup.infolist():
                if info.filename=='manifest.json':continue
                destination=draft/('instance/mailhub.sqlite3' if info.filename=='database.sqlite3' else info.filename)
                destination.parent.mkdir(parents=True,exist_ok=True)
                with backup.open(info) as source,destination.open('xb') as output:shutil.copyfileobj(source,output)
                destination.chmod(0o600)
        database=draft/'instance/mailhub.sqlite3'
        with closing(sqlite3.connect(database)) as db:
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('恢复后的数据库完整性检查失败')
            pause_restored_database(db)
        settings=json.loads((draft/'restore-settings.json').read_text(encoding='utf-8'))
        config={'DATABASE':str(target/'instance/mailhub.sqlite3'),'DATABASE_URL':'','QUEUE_BACKEND':'thread',
                'RENTAL_OPERATING_MODE':'recovery','AUTO_REPLY_ENABLED':False,'RENTAL_FOLLOWUP_ENABLED':False,
                'LANDLORD_TEST_DATABASE':str(target/'test-knowledge/landlord-replies.sqlite3')}
        if settings.get('CREDENTIAL_KEY'):config['CREDENTIAL_KEY']=settings['CREDENTIAL_KEY']
        elif (draft/'instance/credential.key').exists():config['CREDENTIAL_KEY']=(draft/'instance/credential.key').read_text().strip()
        (draft/'recovery-config.json').write_text(json.dumps(config,indent=2),encoding='utf-8');(draft/'recovery-config.json').chmod(0o600)
        # Redis bytes are kept as evidence; old Celery messages are never loaded.
        summary={**verified,'restored':True,'mode':'recovery','old_tasks_quarantined':True,'redis_replayed':False}
        (draft/'recovery-report.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
        if target.exists():raise FileExistsError('恢复目录已被创建，请换用新目录')
        os.rename(draft,target)
    return summary
