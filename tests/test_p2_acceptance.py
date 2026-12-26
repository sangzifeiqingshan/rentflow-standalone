"""P2 local mode, recovery and reviewed-trial contracts. Synthetic data only."""
import hashlib
import json
import sqlite3
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from email_system.db import get_db
from email_system import rental_trial
from email_system.trial_scenarios import scenario
from email_system.backup_recovery import verify_archive,restore_sqlite
from email_system.maintenance import run_daily_maintenance
from test_rental_application import system
from test_rental_deal_flow import login


@pytest.mark.parametrize('mode',['local_review','recovery'])
def test_operating_mode_disables_real_automation_before_connections(system,monkeypatch,mode):
    from email_system import auto_reply,mailer,worker,events,inbox_sync,inbox_export,rentflow
    from email_system.rental_dispatch import schedule_openings
    from email_system.rental_workflow import tick,process_candidates
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
    from email_system.notifier import notify_text
    runtime=system.state.runtime;runtime.config['RENTAL_OPERATING_MODE']=mode
    forbidden=Mock(side_effect=AssertionError('Local/recovery mode must stop before external I/O'))
    monkeypatch.setattr('smtplib.SMTP',forbidden);monkeypatch.setattr('imaplib.IMAP4_SSL',forbidden)
    monkeypatch.setattr('httpx.Client',forbidden);monkeypatch.setattr('requests.post',forbidden)
    with runtime.context():
        db=get_db();db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(1,'peer@example.com','Pending','Pending','2020-01-01','queued')");db.commit()
        account=db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone()
        for action in (lambda:mailer.connect(account),lambda:auto_reply.open_imap_connection(runtime,account),
                       lambda:OpenAICompatibleClient('https://example.invalid','fake','fake').complete([]),
                       lambda:notify_text('https://example.invalid','fake')):
            with pytest.raises(RuntimeError,match='本地演练或恢复模式'):action()
        assert not worker.process_one(runtime) and auto_reply.poll_all_accounts(runtime)==0
        assert not events.deliver_one(runtime) and not inbox_export.process_export(runtime)
        assert not inbox_sync.scan_one_account(runtime) and not inbox_sync.extract_one_reply(runtime)
        assert not rentflow.process_one(runtime) and not schedule_openings(runtime)
        assert not tick(runtime) and not process_candidates(runtime)
        assert db.execute('SELECT status FROM mail_jobs').fetchone()[0]=='queued'
    with pytest.raises(RuntimeError):auto_reply.open_imap_connection(runtime,account)
    forbidden.assert_not_called()


def test_unknown_operating_mode_is_rejected():
    from asgi import create_app
    with pytest.raises(ValueError,match='RENTAL_OPERATING_MODE'):create_app({'TESTING':True,'RENTAL_OPERATING_MODE':'typo'})


def backup(system,tmp_path):
    runtime=system.state.runtime;runtime.config.update(BACKUP_DIRECTORY=str(tmp_path/'archives'),QUEUE_BACKEND='thread')
    run_daily_maintenance(runtime,datetime(2026,12,25,tzinfo=timezone.utc))
    return tmp_path/'archives/mailpilot-2026-12-25.zip'


def test_backup_restores_credentials_and_records_but_quarantines_work(system,tmp_path):
    from asgi import create_app
    from email_system.security import encrypt_secret,decrypt_secret
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();db.execute('UPDATE mail_accounts SET encrypted_password=? WHERE id=1',(encrypt_secret('synthetic-restore-password'),))
        db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(1,'peer@example.com','Pending','Evidence','2026-12-25','queued')")
        db.execute("UPDATE auto_reply_threads SET state='processing',pending_id='m1'")
        db.execute("UPDATE auto_reply_messages SET status='retrying' WHERE message_id='m1'");db.commit()
    archive=backup(system,tmp_path);assert verify_archive(archive)['verified']
    source_hash=hashlib.sha256(Path(runtime.config['DATABASE']).read_bytes()).hexdigest()
    target=tmp_path/'new-recovery';result=restore_sqlite(archive,target)
    assert result['old_tasks_quarantined'] and not result['redis_replayed']
    config=json.loads((target/'recovery-config.json').read_text());config['TESTING']=True
    recovered=create_app(config).state.runtime
    with recovered.context():
        db=get_db();assert decrypt_secret(db.execute('SELECT encrypted_password FROM mail_accounts WHERE id=1').fetchone()[0])=='synthetic-restore-password'
        job=db.execute('SELECT * FROM mail_jobs').fetchone();assert job['status']=='failed' and '投递结果待确认' in job['error_message']
        assert db.execute('SELECT state FROM auto_reply_threads').fetchone()[0]=='paused'
        assert db.execute("SELECT status FROM auto_reply_messages WHERE message_id='m1'").fetchone()[0]=='uncertain'
        from email_system.worker import process_one
        assert not process_one(recovered)
        assert db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()[0]=='0'
    assert hashlib.sha256(Path(runtime.config['DATABASE']).read_bytes()).hexdigest()==source_hash
    assert not (target/'test-knowledge').exists()
    with ZipFile(archive) as z:assert not json.loads(z.read('manifest.json'))['test_knowledge_included']


@pytest.mark.parametrize('damage',['hash','traversal','extra','missing_manifest'])
def test_invalid_backup_cannot_create_restore_directory(system,tmp_path,damage):
    original=backup(system,tmp_path);broken=tmp_path/'broken.zip'
    with ZipFile(original) as source,ZipFile(broken,'w') as out:
        for name in source.namelist():
            if damage=='missing_manifest' and name=='manifest.json':continue
            data=source.read(name)
            if damage=='hash' and name=='database.sqlite3':data+=b'tampered'
            out.writestr(name,data)
        if damage=='traversal':out.writestr('../outside.txt','bad')
        if damage=='extra':out.writestr('unlisted.txt','bad')
    target=tmp_path/'restored'
    with pytest.raises(ValueError):restore_sqlite(broken,target)
    assert not target.exists() and not (tmp_path/'outside.txt').exists()


def test_restore_never_overwrites_existing_directory(system,tmp_path):
    archive=backup(system,tmp_path);target=tmp_path/'existing';target.mkdir();(target/'keep.txt').write_text('keep')
    with pytest.raises(FileExistsError):restore_sqlite(archive,target)
    assert (target/'keep.txt').read_text()=='keep'


def test_broken_published_backup_prevents_retention_cleanup(system,tmp_path):
    archive=backup(system,tmp_path)
    archive.write_bytes(b'corrupt')
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();db.execute("INSERT INTO integration_events(event_type,payload_json,created_at) VALUES('old','{}','2020-01-01')");db.commit()
    with pytest.raises(Exception):run_daily_maintenance(runtime,datetime(2026,12,25,tzinfo=timezone.utc))
    with runtime.context():assert get_db().execute("SELECT COUNT(*) FROM integration_events WHERE event_type='old'").fetchone()[0]==1


def test_reviewed_trial_full_local_journey_never_creates_business_outcomes(system):
    runtime=system.state.runtime;ident=rental_trial.new_run(runtime,'Synthetic complete journey')
    for name in ('qualification','services','fees'):
        content,raw=scenario(name);turn=rental_trial.draft(runtime,ident,name,content,raw)
        before=rental_trial.snapshot(runtime,ident);assert before['selected']['status']=='needs_review'
        with pytest.raises(ValueError):rental_trial.draft(runtime,ident,'too-early',content,raw)
        rental_trial.review(runtime,ident,turn,'approved','Reviewer','Matches the synthetic source')
    assert rental_trial.snapshot(runtime,ident)['selected']['status']=='human'
    with pytest.raises(ValueError):rental_trial.outcome(runtime,ident,'simulated_leased','Reviewer','Too early')
    rental_trial.outcome(runtime,ident,'simulated_application','Reviewer','Synthetic application step')
    rental_trial.outcome(runtime,ident,'simulated_leased','Reviewer','Synthetic only')
    data=rental_trial.snapshot(runtime,ident)
    assert data['metrics']['approved']==3 and data['metrics']['outcomes']=={'simulated_leased':1}
    assert data['selected']['status']=='closed' and data['counts_are_simulation_only']
    with runtime.context():
        db=get_db()
        for table in ('mail_jobs','rental_application_cases','rentflow_turns'):assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]==0


def test_rejected_proposed_facts_do_not_become_accepted_state_and_old_review_fails(system):
    runtime=system.state.runtime;ident=rental_trial.new_run(runtime,'Reject and revise');content,raw=scenario('qualification')
    first=rental_trial.draft(runtime,ident,'m1',content,raw)
    assert rental_trial.draft(runtime,ident,'m1',content,raw)==first
    with pytest.raises(ValueError):rental_trial.draft(runtime,ident,'m1','changed',raw)
    rental_trial.review(runtime,ident,first,'rejected','Reviewer','Needs correction')
    assert rental_trial.snapshot(runtime,ident)['selected']['state']=={}
    second=rental_trial.draft(runtime,ident,'m2',*scenario('stop'))
    with pytest.raises(ValueError):rental_trial.review(runtime,ident,first,'approved','Reviewer','Stale')
    rental_trial.review(runtime,ident,second,'approved','Reviewer','Respect stop')
    assert rental_trial.snapshot(runtime,ident)['selected']['status']=='stopped'
    with pytest.raises(ValueError):rental_trial.draft(runtime,ident,'m3',content,raw)


@pytest.mark.parametrize('target',['business','history','foreign'])
def test_trial_store_rejects_business_historical_and_foreign_files(system,tmp_path,target):
    runtime=system.state.runtime
    if target=='business':path=Path(runtime.config['DATABASE'])
    elif target=='history':
        from email_system.landlord_knowledge import test_store_path,store
        with store(runtime,'test'):pass
        path=test_store_path(runtime)
    else:
        path=tmp_path/'foreign.sqlite3'
        with sqlite3.connect(path) as db:db.execute('CREATE TABLE important(id INTEGER)')
    before=hashlib.sha256(path.read_bytes()).hexdigest();runtime.config['RENTAL_TRIAL_DATABASE']=str(path)
    with pytest.raises(ValueError):rental_trial.new_run(runtime,'Do not mix')
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_trial_and_ops_routes_require_login_csrf_and_keep_local_results_separate(system):
    from fastapi.testclient import TestClient
    client=TestClient(system)
    for path in ('/rental-trial','/rental-ops'):assert client.get('/api/ui'+path).json()['redirect']=='/login'
    client=login(system);page=client.get('/api/ui/rental-trial').json();token=page['csrf_token']
    assert client.post('/api/ui/rental-trial/new',data={'label':'No CSRF'}).status_code==400
    page=client.post('/api/ui/rental-trial/new',data={'csrf_token':token,'label':'Synthetic GUI journey'}).json()
    ident=page['data']['selected']['id']
    response=client.post(f'/api/ui/rental-trial/{ident}/example',data={'csrf_token':token,'client_key':page['data']['client_key'],'scenario':'phone'})
    assert response.status_code==200,response.text
    turn=response.json()['data']['turns'][0]
    response=client.post(f'/api/ui/rental-trial/{ident}/review',data={'csrf_token':token,'turn_id':turn['id'],'decision':'approved','reviewer':'Tester','note':'Explicit telephone handoff'})
    assert response.json()['data']['selected']['status']=='human'
    exported=client.get(f'/api/ui/rental-trial/{ident}/export');assert exported.status_code==200 and exported.json()['local_only']
    ops=client.get('/api/ui/rental-ops').json();assert ops['data']['counts']['mail_jobs']==0
    assert 'encrypted_password' not in json.dumps(ops)


def test_approved_draft_is_not_treated_as_a_sent_question(system):
    runtime=system.state.runtime;ident=rental_trial.new_run(runtime,'No simulated sending')
    for name in ('qualification','services','fees'):
        content,raw=scenario(name)
        raw['updates']=[u for u in raw['updates'] if u['field']!='independent_water_bill']
        turn=rental_trial.draft(runtime,ident,name,content,raw)
        rental_trial.review(runtime,ident,turn,'approved','Reviewer','Explicit source checked')
    raw={'intent':'business','questions':[],'updates':[{'field':'independent_water_bill','value':True,'source_id':'current','evidence':'Yes','correction':False}]}
    rental_trial.draft(runtime,ident,'yes','Yes',raw)
    proposed=rental_trial.snapshot(runtime,ident)['turns'][0]['output']
    assert proposed['active_plan']['status']=='collecting'
    assert 'independent_water_bill' in proposed['active_plan']['missing']


def test_local_preview_is_ready_without_redis_and_marks_local_mode():
    from tools.run_separated_demo import create_demo
    from fastapi.testclient import TestClient
    app=create_demo();client=TestClient(app)
    assert client.get('/health/ready').status_code==200
    assert client.get('/api/ui/login').json()['operating_mode']=='local_review'


def test_trial_metrics_keep_application_history_and_unknown_assessments(system):
    runtime=system.state.runtime;ident=rental_trial.new_run(runtime,'Simulated funnel')
    for i,name in enumerate(('qualification','services','fees')):
        turn=rental_trial.draft(runtime,ident,name,*scenario(name))
        rental_trial.review(runtime,ident,turn,'approved','Reviewer','Checked',True if i==0 else None,i==0)
    rental_trial.outcome(runtime,ident,'simulated_application','Reviewer','Application prepared locally')
    rental_trial.outcome(runtime,ident,'simulated_lost','Reviewer','Landlord rejected guarantee')
    report=rental_trial.snapshot(runtime,ident)
    assert report['metrics']['evaluated_incoming']==1
    assert report['metrics']['effective_incoming']==1
    assert report['metrics']['recommended_options']==1
    assert report['metrics']['simulated_applications']==1
    assert [e['outcome'] for e in report['selected']['outcome_history']]==['simulated_application','simulated_lost']
    assert report['selected']['outcome_history'][1]['note']=='Landlord rejected guarantee'


def test_explicit_instance_directory_is_isolated(tmp_path,monkeypatch):
    import email_system
    monkeypatch.setattr(email_system,'_load_dotenv',lambda path:None)
    monkeypatch.setenv('MAILPILOT_INSTANCE_PATH',str(tmp_path/'separate-instance'))
    monkeypatch.delenv('DATABASE_URL',raising=False)
    runtime=email_system.create_app({'START_WORKER':False,'QUEUE_BACKEND':'thread','DATABASE_REMOTE_ENABLED':False,'RENTAL_OPERATING_MODE':'recovery'})
    assert Path(runtime.instance_path).resolve()==(tmp_path/'separate-instance').resolve()
    assert Path(runtime.config['DATABASE']).parent.resolve()==Path(runtime.instance_path).resolve()
