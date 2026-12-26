"""Run inside the isolated P2 container. Only its fixed local DB/Redis are allowed."""
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('phase',choices=['seed','probe','await-probe','backup','state']);parser.add_argument('--marker',default='');parser.add_argument('--submit-only',action='store_true')
    args=parser.parse_args()
    url=os.environ.get('DATABASE_URL','');redis_url=os.environ.get('REDIS_URL','')
    target=urlsplit(url)
    if target.hostname not in {'postgres','127.0.0.1'} or target.path!='/rentflow_p2' or urlsplit(redis_url).hostname not in {'redis','127.0.0.1'} or os.environ.get('RENTAL_OPERATING_MODE')!='local_review':
        raise RuntimeError('This tool only runs in the isolated P2 compose project')
    from email_system import create_app
    from email_system.db import get_db
    from email_system.security import encrypt_secret,decrypt_secret
    from email_system.backup_recovery import verify_archive,pause_restored_database
    import redis
    runtime=create_app({'START_WORKER':False})
    reports=Path(os.environ.get('P2_REPORT_DIRECTORY','/p2-reports'));reports.mkdir(exist_ok=True)
    def save(name,data):
        (reports/name).write_text(json.dumps(data,indent=2),encoding='utf-8');print(json.dumps(data),flush=True)
    with runtime.context():
        db=get_db()
        if args.phase=='seed':
            from email_system.security import hash_password
            db.execute("INSERT INTO settings(key,value) VALUES('admin_password',?) ON CONFLICT(key) DO NOTHING",(hash_password('p2-local-password'),));db.commit()
            if db.execute("SELECT value FROM settings WHERE key='p2_environment'").fetchone():
                save('seed.json',{'seeded':True,'reused_local_fixture':True});return
            if db.execute('SELECT COUNT(*) n FROM mail_accounts').fetchone()['n']:
                raise RuntimeError('Refuse to seed over existing mailbox accounts')
            db.execute("INSERT INTO settings VALUES('p2_environment','synthetic-local-only')")
            account=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('P2 synthetic','tenant@example.test','smtp.invalid',587,'starttls','tenant@example.test',?) RETURNING id",(encrypt_secret('synthetic-no-real-password'),)).fetchone()['id']
            root='<p2-opening@example.test>'
            db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(?,?, 'landlord@example.test',?,'waiting_customer')",(account,root,root));db.commit()
            from email_system.knowledge import replace_knowledge
            replace_knowledge(db,[{'address':'Synthetic commercial office','emails':['landlord@example.test']}])
            from email_system.rental_dialogue import process_turn
            from email_system.rental_application import save_projection
            from email_system.trial_scenarios import scenario
            state={}
            for number,name in enumerate(('qualification','services','fees'),1):
                body,raw=scenario(name);key=f'<p2-turn-{number}@example.test>'
                db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,question) VALUES(?,?,?,'landlord@example.test','received',?)",(account,key,root,body))
                state,_,output=process_turn(state,raw,{'current':body},key,'P2-OFFICE')
            save_projection(db,'mail:'+str(account)+':'+root,key,'P2-OFFICE',3,state,output['active_plan'],root_key='mail:'+str(account)+':'+root)
            inbound=db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(?,?, '<p2-attachment@example.test>','landlord@example.test','Synthetic material','Local test only') RETURNING id",(account,root)).fetchone()['id']
            db.execute("INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction) VALUES(?,'synthetic.txt','text/plain',13,?,'received')",(inbound,b'P2 attachment'))
            db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,status,scheduled_at) VALUES(?,'landlord@example.test','Pending synthetic mail','Do not send','queued',CURRENT_TIMESTAMP)",(account,));db.commit()
            from email_system.landlord_knowledge import store,save_message
            with store(runtime,'test') as archive:
                save_message(archive,{'mailbox':'tenant@example.test','landlord_email':'history@example.test','body':'Synthetic test archive only'},source_kind='p2_synthetic')
            from email_system import rental_trial
            ident=rental_trial.new_run(runtime,'P2 synthetic reviewed journey')
            for name in ('qualification','services','fees'):
                turn=rental_trial.draft(runtime,ident,name,*scenario(name));rental_trial.review(runtime,ident,turn,'approved','P2 tester','Synthetic source matches')
            rental_trial.outcome(runtime,ident,'simulated_application','P2 tester','Simulated only')
            rental_trial.outcome(runtime,ident,'simulated_leased','P2 tester','Simulated only')
            assert not db.execute("SELECT 1 FROM rental_application_cases WHERE outcome='leased'").fetchone()
            assert db.execute("SELECT to_regclass('public.trial_runs') table_name").fetchone()['table_name'] is None
            from email_system.worker import process_one
            assert not process_one(runtime)
            with redis.from_url(redis_url) as client:client.set('p2:restore-marker','synthetic-persistent-value')
            save('seed.json',{'seeded':True,'database':'postgresql','source_offices':1,'simulated_leased':1,'actual_leased':0,'pending_mail_not_claimed':True,'test_archive_separate':True})
        elif args.phase in {'probe','await-probe'}:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',args.marker):raise ValueError('Valid marker required')
            from email_system.celery_app import local_probe,celery
            started=time.monotonic()
            task=(celery.AsyncResult(json.loads((reports/('pending-'+args.marker+'.json')).read_text())['task_id'])
                  if args.phase=='await-probe' else local_probe.delay(args.marker))
            if args.submit_only:
                assert not task.ready()
                save('pending-'+args.marker+'.json',{'task_id':task.id,'queued_while_worker_stopped':True});return
            result=task.get(timeout=45)
            count=db.execute('SELECT COUNT(*) n FROM settings WHERE key=?',('p2-probe:'+args.marker,)).fetchone()['n']
            assert result['mail_sent'] is False and count==1
            assert result['worker_pid']!=os.getpid()
            save('queue-'+args.marker+'.json',{'redis_celery_delivery':True,'marker':args.marker,'persisted_rows':count,'worker_pid':result['worker_pid'],'seconds':round(time.monotonic()-started,2)})
        elif args.phase=='backup':
            from email_system.maintenance import run_daily_maintenance
            location=reports/('backups-'+secrets.token_hex(4));runtime.config['BACKUP_DIRECTORY']=str(location)
            run_daily_maintenance(runtime)
            archive=next(location.glob('mailpilot-*.zip'));verified=verify_archive(archive)
            assert verified['database']=='postgresql' and verified['queue_snapshot_included'] and not verified['test_knowledge_included']
            import psycopg
            from psycopg import sql
            from psycopg.conninfo import conninfo_to_dict,make_conninfo
            name='rentflow_p2_restore_'+secrets.token_hex(4)
            with psycopg.connect(url,autocommit=True) as admin:admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
            params=conninfo_to_dict(url);env=os.environ.copy();env['PGPASSWORD']=params.pop('password');params['dbname']=name
            with ZipFile(archive) as source,TemporaryDirectory(dir=runtime.instance_path) as temporary:
                dump=Path(temporary)/'postgres.sql'
                with source.open('postgres.sql') as inp,dump.open('wb') as out:shutil.copyfileobj(inp,out)
                subprocess.run(['psql','--no-password','--single-transaction','--set','ON_ERROR_STOP=1','--dbname',make_conninfo(**params),'-f',str(dump)],env=env,capture_output=True,check=True,timeout=120)
                with source.open('redis.rdb') as inp,(reports/'redis-recovery.rdb').open('wb') as out:shutil.copyfileobj(inp,out)
                credential=(source.read('instance/credential.key').decode().strip() if 'instance/credential.key' in source.namelist()
                            else json.loads(source.read('restore-settings.json'))['CREDENTIAL_KEY'])
            from urllib.parse import urlunsplit
            recovered_url=urlunsplit((target.scheme,target.netloc,'/'+name,'',''))
            restored=create_app({'START_WORKER':False,'DATABASE_URL':recovered_url,'QUEUE_BACKEND':'thread','RENTAL_OPERATING_MODE':'recovery','CREDENTIAL_KEY':credential,
                'LANDLORD_TEST_DATABASE':str(reports/(name+'-test-knowledge.sqlite3')),'RENTAL_TRIAL_DATABASE':str(reports/(name+'-trial.sqlite3'))})
            with restored.context():
                recovered=get_db();pause_restored_database(recovered)
                assert decrypt_secret(recovered.execute('SELECT encrypted_password FROM mail_accounts').fetchone()['encrypted_password'])=='synthetic-no-real-password'
                assert bytes(recovered.execute('SELECT data FROM external_attachments').fetchone()['data'])==b'P2 attachment'
                assert recovered.execute('SELECT COUNT(*) n FROM rental_application_cases').fetchone()['n']==1
                assert recovered.execute('SELECT status FROM mail_jobs').fetchone()['status']=='failed'
                assert recovered.execute('SELECT state FROM auto_reply_threads').fetchone()['state']=='paused'
                assert not process_one_safe(restored)
            assert db.execute('SELECT status FROM mail_jobs').fetchone()['status']=='queued'
            save('recovery.json',{'archive_verified':True,'postgres_restored_to_new_database':True,'restored_database':name,
                'office_and_attachment_preserved':True,'credential_decryption_verified':True,'restored_jobs_quarantined':True,
                'source_pending_job_unchanged':True,'test_archive_in_backup':False,'redis_snapshot_saved_for_isolated_check':True,
                'old_celery_messages_replayed':False,'archive':str(archive.relative_to(reports))})
        else:
            heartbeat=db.execute("SELECT value FROM settings WHERE key='dispatch_heartbeat'").fetchone()
            save('state.json',{'dispatch_heartbeat_observed':bool(heartbeat),'heartbeat':heartbeat['value'] if heartbeat else '',
                'pending_jobs':db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n'],
                'actual_leased':db.execute("SELECT COUNT(*) n FROM rental_application_cases WHERE outcome='leased'").fetchone()['n']})


def process_one_safe(app):
    from email_system.worker import process_one
    return process_one(app)


if __name__=='__main__':main()
