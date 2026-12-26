"""Produce a real recoverable synthetic instance and reviewed local-trial report."""
import hashlib
import json
import socket
import os
import sys
import uuid
from pathlib import Path

os.environ['RENTAL_AUTONOMOUS_ENABLED']='false'  # Explicit historical/manual contract replay.
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def fingerprints():
    paths=[p for p in ROOT.glob('.env*') if p.name!='.env.example']
    paths.extend(p for p in (ROOT/'instance').rglob('*') if p.is_file())
    return {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def main():
    before=fingerprints();blocked=[]
    def guard(event,args):
        if event!='socket.connect' or args[0].family not in (socket.AF_INET,socket.AF_INET6):return
        frame=sys._getframe(1)
        while frame:
            if frame.f_globals.get('__name__')=='socket' and frame.f_code.co_name in {'socketpair','_socketpair','_fallback_socketpair'} and args[1][0] in ('127.0.0.1','::1'):return
            frame=frame.f_back
        blocked.append(event);raise RuntimeError('P2 local exercise forbids network I/O')
    sys.addaudithook(guard)
    from tools.run_separated_demo import create_demo
    from email_system.db import get_db
    from email_system.security import encrypt_secret,decrypt_secret
    from email_system import rental_trial
    from email_system.trial_scenarios import scenario
    from email_system.maintenance import run_daily_maintenance
    from email_system.backup_recovery import restore_sqlite,verify_archive
    from fastapi.testclient import TestClient
    from asgi import create_app
    folder=ROOT/'artifacts/p2-testing'/('local-'+uuid.uuid4().hex[:12]);folder.mkdir(parents=True)
    source=create_demo();runtime=source.state.runtime
    runtime.config.update(BACKUP_DIRECTORY=str(folder/'backups'),RENTAL_TRIAL_DATABASE=str(folder/'trials.sqlite3'))
    with runtime.context():
        db=get_db();db.execute('UPDATE mail_accounts SET encrypted_password=?',(encrypt_secret('synthetic-recovery-check'),))
        db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(1,'agent@example.com','Synthetic pending','Do not send',CURRENT_TIMESTAMP,'queued')");db.commit()
        job_count=db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']
        ident=rental_trial.new_run(runtime,'P2 local reviewed journey')
        for name in ('qualification','services','fees'):
            turn=rental_trial.draft(runtime,ident,name,*scenario(name))
            rental_trial.review(runtime,ident,turn,'approved','Local tester','Synthetic evidence checked')
        rental_trial.outcome(runtime,ident,'simulated_application','Local tester','No real application')
        rental_trial.outcome(runtime,ident,'simulated_leased','Local tester','No real lease')
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==job_count
        assert not db.execute("SELECT 1 FROM rental_application_cases WHERE outcome='leased'").fetchone()
    run_daily_maintenance(runtime)
    archive=next((folder/'backups').glob('mailpilot-*.zip'));verified=verify_archive(archive)
    restored=folder/'recovered';recovery=restore_sqlite(archive,restored)
    config=json.loads((restored/'recovery-config.json').read_text());config['TESTING']=True
    app=create_app(config);client=TestClient(app)
    page=client.get('/api/ui/login').json()
    client.post('/api/ui/login',data={'csrf_token':page['csrf_token'],'password':'demo-test-password'})
    assert client.get('/health/ready').status_code==200
    work=client.get('/api/ui/rental-work').json();assert work['data']['counts']['offices']==6 and work['data']['counts']['leased']==0
    assert work['operating_mode']=='recovery'
    with app.state.runtime.context():
        db=get_db();assert decrypt_secret(db.execute('SELECT encrypted_password FROM mail_accounts').fetchone()[0])=='synthetic-recovery-check'
        assert not db.execute("SELECT 1 FROM mail_jobs WHERE status IN ('queued','sending')").fetchone()
        from email_system.worker import process_one
        assert not process_one(app.state.runtime)
    result={'stage':'P2_local_recovery_and_review','backup_verified':verified['verified'],'sqlite_restore_verified':True,
        'recovered_http_login_and_ready':True,'recovered_offices':6,'actual_leased':0,'simulated_leased':1,
        'trial_created_mail_jobs':0,'credential_decryption_verified':True,'old_jobs_quarantined':recovery['old_tasks_quarantined'],
        'redis_old_queue_replayed':False,'existing_instances_unchanged':before==fingerprints(),'blocked_external_attempts':len(blocked),
        'recovery_directory':str(restored),'source_archive_sha256':verified['archive_sha256']}
    assert not blocked and result['existing_instances_unchanged']
    (folder/'report.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    (ROOT/'artifacts/p2-testing/latest-local.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result))


if __name__=='__main__':main()
