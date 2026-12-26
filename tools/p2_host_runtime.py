"""Windows/local Python entrypoint for the isolated P2 Docker databases only."""
import base64
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def configure():
    directory=ROOT/'artifacts/p2-testing';directory.mkdir(parents=True,exist_ok=True)
    values=dict(line.split('=',1) for line in (directory/'local.env').read_text().splitlines() if '=' in line)
    keyfile=directory/'host-secrets.json'
    if not keyfile.exists():
        keyfile.write_text(json.dumps({'SECRET_KEY':secrets.token_hex(32),'CREDENTIAL_KEY':base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}),encoding='utf-8')
        keyfile.chmod(0o600)
    env={**json.loads(keyfile.read_text()),'DATABASE_URL':'postgresql://rentflow_p2:'+values['P2_POSTGRES_PASSWORD']+'@127.0.0.1:'+values.get('P2_POSTGRES_PORT','15439')+'/rentflow_p2',
         'REDIS_URL':'redis://127.0.0.1:'+values.get('P2_REDIS_PORT','16389')+'/0','MAILPILOT_INSTANCE_PATH':str(directory/'host-instance'),
         'P2_REPORT_DIRECTORY':str(directory),
         'RENTAL_OPERATING_MODE':'local_review','QUEUE_BACKEND':'celery','AUTO_REPLY_ENABLED':'false','RENTAL_FOLLOWUP_ENABLED':'false',
         'LLM_API_KEY':'','FEISHU_WEBHOOK_URL':'','DATABASE_REMOTE_ENABLED':'false','APP_TIMEZONE':'UTC'}
    os.environ.update(env)


configure()


def create_app():
    from asgi import create_app as factory
    return factory()


def __getattr__(name):
    if name=='celery':
        from email_system.celery_app import celery
        return celery
    raise AttributeError(name)


if __name__=='__main__':
    # pg_dump / redis-cli stay inside the owned local containers; no host install.
    import runpy
    from unittest.mock import patch
    from psycopg.conninfo import conninfo_to_dict
    import email_system.maintenance as maintenance
    original_run=subprocess.run
    def execute(args,**kwargs):
        command=args[0]
        if command not in {'pg_dump','redis-cli','psql'}:return original_run(args,**kwargs)
        if command=='psql':
            database=conninfo_to_dict(args[args.index('--dbname')+1])['dbname']
            if not database.startswith('rentflow_p2_restore_'):raise RuntimeError('Only new P2 restore databases are permitted')
            sqlfile=Path(args[args.index('-f')+1])
            return original_run(['docker','exec','-i','rentflow-p2-local-postgres-1','psql','-U','rentflow_p2','-d',database,'--single-transaction','--set','ON_ERROR_STOP=1'],
                                input=sqlfile.read_bytes(),capture_output=True,check=True,timeout=120)
        name='/tmp/p2-'+secrets.token_hex(6)+('.sql' if command=='pg_dump' else '.rdb')
        destination=Path(args[args.index('--file' if command=='pg_dump' else '--rdb')+1])
        container='rentflow-p2-local-postgres-1' if command=='pg_dump' else 'rentflow-p2-local-redis-1'
        tool=['pg_dump','-U','rentflow_p2','-d','rentflow_p2','--format=plain','--file',name] if command=='pg_dump' else ['redis-cli','--rdb',name]
        original_run(['docker','exec',container,*tool],capture_output=True,check=True,timeout=120)
        try:original_run(['docker','cp',container+':'+name,str(destination)],capture_output=True,check=True,timeout=120)
        finally:original_run(['docker','exec',container,'rm','-f',name],capture_output=True,check=True,timeout=15)
        return subprocess.CompletedProcess(args,0,b'',b'')
    with patch.object(maintenance.subprocess,'run',side_effect=execute):
        runpy.run_path(str(ROOT/'tools/p2_container_check.py'),run_name='__main__')
