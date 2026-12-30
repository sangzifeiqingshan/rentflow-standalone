"""Bounded, restart-safe openings and staged negotiation, without external mail."""
from collections import Counter
from datetime import datetime,timezone
import json
import pytest

from email_system import create_app
from email_system.db import get_db
from email_system import launch_campaign as launch
from email_system.rental_dispatch import schedule_openings,contact_zone

BEFORE=datetime(2026,12,29,6,tzinfo=timezone.utc)
WORK=datetime(2026,12,29,16,tzinfo=timezone.utc)


@pytest.fixture
def launch_app():
    app=create_app({'TESTING':True,'RENTAL_WORKFLOW':'application','RENTAL_AUTONOMOUS_ENABLED':True,
        'RENTAL_SEND_TIMEZONE':'America/Los_Angeles','RENTAL_PROGRESSIVE_DISCOVERY':True,
        'RENTAL_OPERATING_MODE':'live','RENTFLOW_MANAGES_MAIL':True})
    with app.context():
        db=get_db();db.execute('DELETE FROM knowledge_emails');db.execute('DELETE FROM knowledge_records')
        for i in range(20):
            db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,'smtp.invalid',587,'starttls','test','unused')",(str(i),f'sender{i}@sender.test'))
        for i in range(250):
            db.execute("INSERT INTO rental_contacts(email,timezone) VALUES(?,'Australia/Melbourne')",(f'broker{i:03}@broker.test',))
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        launch.configure(db,'2026-12-29');db.commit()
    return app


def test_repeated_scheduler_hard_cap_balanced_senders_and_california_time(launch_app):
    app=launch_app
    assert [schedule_openings(app,BEFORE)for _ in range(4)]==[200,0,0,0]
    with app.context():
        db=get_db();report=launch.summary(db)
        assert report['reserved']==200 and len(report['per_account'])==20
        assert all(r['n']==10 for r in report['per_account'])
        rows=db.execute('SELECT * FROM mail_jobs').fetchall()
        assert len(rows)==200 and len({r['recipients']for r in rows})==20
        by_recipient={}
        for row in db.execute('SELECT recipient,account_id FROM rental_launch_openings').fetchall():
            by_recipient.setdefault(row['recipient'],set()).add(row['account_id'])
        assert len(by_recipient)==20 and all(len(accounts)==10 for accounts in by_recipient.values())
        assert all(r['scheduled_at']=='2026-12-29 16:00:00'for r in rows)
        assert all(json.loads(r['knowledge_snapshot'])['recipient_timezone']['timezone']=='America/Los_Angeles'for r in rows)
        assert contact_zone(db,'broker000@broker.test',{},app.config)['timezone']=='America/Los_Angeles'
        db.execute('DELETE FROM mail_jobs WHERE id=?',(rows[0]['id'],));db.commit()
    assert schedule_openings(app,BEFORE)==0
    with app.context():assert launch.summary(get_db())['reserved']==200


def test_work_window_expiry_and_no_unbudgeted_opening(launch_app):
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();job=dict(db.execute('SELECT * FROM mail_jobs ORDER BY id LIMIT 1').fetchone())
        with pytest.raises(launch.CampaignHold):launch.guard(db,job,BEFORE)
        launch.guard(db,job,WORK)
        with pytest.raises(launch.CampaignCancelled):launch.guard(db,{**job,'id':999999},WORK)
        launch.guard(db,{**job,'external_thread_key':'reply-thread'},WORK)
        with pytest.raises(ValueError):launch.configure(db,'2026-12-29',201)
    assert schedule_openings(app,datetime(2026,12,30,16,tzinfo=timezone.utc))==0
    with app.context():
        db=get_db();assert launch.current(db)['status']=='expired'
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n']==0


def test_quick_retries_preserved_then_three_failures_pause_claiming(launch_app):
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();jobs=db.execute('SELECT * FROM mail_jobs ORDER BY id LIMIT 3').fetchall()
        db.execute('UPDATE mail_jobs SET attempts=1 WHERE id=?',(jobs[0]['id'],))
        launch.observe(db,jobs[0],RuntimeError('network'),WORK)
        assert launch.current(db)['status']=='scheduled'
        for job in jobs:
            db.execute("UPDATE mail_jobs SET attempts=4,status='queued',scheduled_at='2000-01-01 00:00:00' WHERE id=?",(job['id'],))
            launch.observe(db,job,RuntimeError('network'),WORK)
        assert launch.current(db)['status']=='paused'
        assert launch.current(db)['resume_after']=='2026-12-29 16:30:00'
        db.commit()
        from email_system.worker import claim_one_job
        assert claim_one_job(db)is None


def test_unknown_delivery_pauses_without_blind_automatic_resume(launch_app):
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();job=db.execute('SELECT * FROM mail_jobs LIMIT 1').fetchone()
        db.execute("UPDATE mail_jobs SET status='failed',delivery_stage='unknown' WHERE id=?",(job['id'],))
        launch.check_reply_health(db,launch.current(db),WORK)
        assert launch.current(db)['status']=='paused' and launch.current(db)['resume_after']==''


def test_missing_required_campaign_cannot_fall_back_to_unlimited_outreach(launch_app):
    app=launch_app;app.config['RENTAL_LAUNCH_REQUIRED']=True
    with app.context():
        db=get_db();db.execute("DELETE FROM settings WHERE key='rental_launch_campaign'");db.commit()
        with pytest.raises(launch.CampaignCancelled):launch.guard(db,{'id':999,'external_thread_key':''},WORK)
    assert schedule_openings(app,BEFORE)==0


def test_verified_smtp_probe_resumes_after_cooldown(launch_app,monkeypatch):
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();launch.pause(db,launch.current(db),'temporary network',True,WORK)
        monkeypatch.setattr('email_system.mailer.test_account',lambda *a,**k:True)
        launch.maybe_resume(app,db,launch.current(db),datetime(2026,12,29,16,31,tzinfo=timezone.utc))
        assert launch.current(db)['status']=='running'


def test_contact_stop_cancellation_does_not_trip_transport_circuit(launch_app):
    from email_system.rental_dispatch import SuppressedRentalContact
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db()
        for job in db.execute('SELECT * FROM mail_jobs ORDER BY id LIMIT 3').fetchall():
            db.execute("UPDATE mail_jobs SET status='cancelled' WHERE id=?",(job['id'],))
            launch.observe(db,job,SuppressedRentalContact('unsubscribe'),WORK)
        assert launch.current(db)['status']=='scheduled'
        assert db.execute('SELECT COUNT(*) n FROM rental_launch_events').fetchone()['n']==0


def test_circuit_stops_new_recipients_but_preserves_short_retry_round(launch_app):
    from email_system.worker import _ACTIVE_JOB
    app=launch_app;schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();jobs=[dict(r)for r in db.execute('SELECT * FROM mail_jobs ORDER BY id LIMIT 4')]
        for job in jobs[:3]:
            db.execute('UPDATE mail_jobs SET attempts=1 WHERE id=?',(job['id'],))
            launch.observe(db,job,RuntimeError('network'),WORK)
        assert launch.current(db)['status']=='paused'
        eligible={r['id']for r in db.execute('SELECT * FROM mail_jobs WHERE '+_ACTIVE_JOB)}
        assert jobs[3]['id']not in eligible and jobs[0]['id']in eligible
        launch.guard(db,{**jobs[0],'attempts':2},WORK)
        with pytest.raises(launch.CampaignHold):launch.guard(db,{**jobs[3],'attempts':1},WORK)


def test_all_style_ids_open_without_bills_or_video_and_stage_questions(launch_app):
    from email_system.rental_requirements import opening,plan
    from email_system.rental_autonomy import decide
    from email_system.rentflow_agent.styles import STYLES
    with launch_app.context():
        for style in STYLES:
            body=opening({},style['id']).lower()
            assert '5,000'in body and not any(w in body for w in ['water','electric','bill','video','mail forwarding'])
        state={'facts':{},'intent':'business'}
        decision=plan(state);assert decision['next_fields']==['rental_available']
        state={'facts':{'rental_available':{'value':True}},'intent':'business'}
        decision=plan(state);decision,questions=decide(state,decision,{},'launch-test')
        assert set(decision['next_fields'])<={'commercial_address','shared_office','independent_office','monthly_rent'}
        assert not any('bill'in q.lower()for q in questions)
        state={'facts':{k:{'value':v}for k,v in {'rental_available':True,'commercial_address':True,'shared_office':False,'independent_office':True,'monthly_rent':{'amount':4800,'currency':'USD','period':'month'}}.items()},'intent':'business'}
        assert plan(state)['next_fields']==['independent_water_bill','independent_electricity_bill']


def test_progressive_alternative_request_does_not_frontload_bills(launch_app):
    from email_system.rental_dialogue import process_turn
    content='The office is no longer available.'
    raw={'intent':'business','updates':[{'field':'rental_available','value':False,'source_id':'current','evidence':content,'correction':False}],'questions':[]}
    with launch_app.context():
        _,_,out=process_turn({},raw,{'current':content},'not-available','contact')
        assert 'bill'not in out['reply'].lower() and '5,000'in out['reply']


def legacy_job(db,email,account=1,status='queued',attempts=0,stage='',outbound=''):
    return db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,attempts,delivery_stage,outbound_id,sent_at) "
        "VALUES(?,?,'legacy','legacy','2026-12-29 06:00:00',?,?,?,?,?) RETURNING id",
        (account,email,status,attempts,stage,outbound,'2026-12-29 06:00:00'if status=='sent'else None)).fetchone()['id']


def test_legacy_repair_preserves_200_slots_and_same_sender_counts(launch_app):
    app=launch_app;schedule_openings(app,BEFORE);schedule_openings(app,BEFORE)
    with app.context():
        db=get_db();campaign=launch.current(db);launch.pause(db,campaign,'incident')
        accepted=[legacy_job(db,'old1@broker.test',1,'sent',1,'accepted','<1@test>'),
                  legacy_job(db,'old2@broker.test',7,'sent',1,'accepted','<2@test>')]
        queued=[legacy_job(db,f'legacy{i}@broker.test')for i in range(3)]
        with pytest.raises(ValueError):launch.assert_clean_queue(db,campaign)
        result=launch.reconcile_legacy_queue(db,accepted)
        assert result['quarantined_count']==5
        assert len(result['adopted'])==2
        report=launch.summary(db)
        assert report['reserved']==200 and report['sent']==2
        assert all(r['n']==10 for r in report['per_account'])
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n']==198
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='cancelled'").fetchone()['n']==5
        assert db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE status='blocked' AND job_id IS NULL").fetchone()['n']==2
        assert launch.current(db)['status']=='paused'
        assert launch.reconcile_legacy_queue(db,accepted)=={'adopted':[],'quarantined_count':0}
        launch.assert_clean_queue(db,campaign);db.commit()
    assert schedule_openings(app,BEFORE)==0


@pytest.mark.parametrize('stage,attempts,outbound',[('unknown',1,'<unknown@test>'),('submitting',1,'<pending@test>'),('',1,'')])
def test_legacy_repair_refuses_uncertain_or_attempted_mail(launch_app,stage,attempts,outbound):
    with launch_app.context():
        db=get_db();launch.pause(db,launch.current(db),'incident')
        legacy_job(db,'uncertain@broker.test',attempts=attempts,stage=stage,outbound=outbound)
        with pytest.raises(ValueError):launch.reconcile_legacy_queue(db,[])


def test_scheduler_pauses_instead_of_expanding_legacy_backlog(launch_app):
    with launch_app.context():
        db=get_db();legacy_job(db,'old@broker.test');db.commit()
    assert schedule_openings(launch_app,BEFORE)==0
    with launch_app.context():
        db=get_db();assert launch.current(db)['status']=='paused'
        assert launch.summary(db)['reserved']==0


def test_failure_window_counts_recipients_not_retry_attempts(launch_app):
    schedule_openings(launch_app,BEFORE)
    with launch_app.context():
        db=get_db();campaign=launch.current(db)
        jobs=db.execute('SELECT * FROM mail_jobs ORDER BY id LIMIT 20').fetchall()
        for index,job in enumerate(jobs):
            result='failed'if index%4==0 else'sent'
            db.execute('INSERT INTO rental_launch_events(campaign_id,job_id,attempt,result) VALUES(?,?,1,?)',(campaign['id'],job['id'],result))
        last=jobs[-1]
        for attempt in range(2,25):
            db.execute("INSERT INTO rental_launch_events(campaign_id,job_id,attempt,result) VALUES(?,?,?,'sent')",(campaign['id'],last['id'],attempt))
        db.execute("UPDATE mail_jobs SET status='sent',attempts=25 WHERE id=?",(last['id'],))
        launch.observe(db,last,now=WORK)
        assert launch.current(db)['status']=='paused'


@pytest.mark.parametrize('hard_pause',[False,True])
def test_exhausted_model_retries_pause_openings_without_weakening_hard_pause(launch_app,hard_pause):
    with launch_app.context():
        db=get_db()
        if hard_pause:launch.pause(db,launch.current(db),'unknown delivery')
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,status,retry_count,error_message,received_at) "
            "VALUES(1,'<model@test>','retrying',4,'模型或接口链路暂时故障，系统将在30～60分钟后自动继续','2026-12-29 16:01:00')")
        launch.check_reply_health(db,launch.current(db),WORK)
        campaign=launch.current(db);assert campaign['status']=='paused'
        assert campaign['resume_after']==(''if hard_pause else'2026-12-29 16:30:00')


@pytest.mark.parametrize('changes',[{'cc':'extra@broker.test'},{'bcc':'extra@broker.test'},
    {'recipients':'different@broker.test'},{'account_id':999}])
def test_opening_envelope_cannot_be_changed_to_bypass_ledger(launch_app,changes):
    schedule_openings(launch_app,BEFORE)
    with launch_app.context():
        db=get_db();job=dict(db.execute('SELECT * FROM mail_jobs LIMIT 1').fetchone())
        with pytest.raises(launch.CampaignCancelled):launch.guard(db,{**job,**changes},WORK)
