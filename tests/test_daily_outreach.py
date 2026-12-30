from datetime import datetime,timezone,timedelta
import pytest
from email_system import create_app
from email_system.db import get_db
from email_system import daily_outreach as daily
from email_system.outreach_quota import eligible,reserve_outreach,finish_outreach

@pytest.fixture
def system(monkeypatch):
 app=create_app({'TESTING':True,'OUTREACH_DAILY_LIMIT_ENABLED':True,'OUTREACH_DAILY_TOTAL':2400,'OUTREACH_DAILY_PER_ACCOUNT':60})
 time=[datetime(2026,12,29,16,tzinfo=timezone.utc)]
 monkeypatch.setattr(daily,'clock',lambda now=None:(time[0],time[0].astimezone(daily.ZONE).date().isoformat()))
 with app.context():
  d=get_db()
  for i in range(2):d.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,'invalid',587,'starttls','x','x')",(str(i),f's{i}@test.invalid'))
  d.commit()
 return app,time

def job(d,account,email='p@test.invalid',thread=''):
 ident=d.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,campaign_send,external_thread_key) VALUES(?,?,'x','x','2026-12-29 16:00:00',1,?) RETURNING id",(account,email,thread)).fetchone()['id']
 return dict(d.execute('SELECT * FROM mail_jobs WHERE id=?',(ident,)).fetchone())

def test_recipient_one_per_day_then_other_sender_next_day(system):
 app,time=system
 with app.context():
  d=get_db();first=job(d,1);second=job(d,2)
  assert eligible(d,first);reserve_outreach(d,first);finish_outreach(d,first,True)
  assert not eligible(d,second)
  row=d.execute('SELECT status,scheduled_at FROM mail_jobs WHERE id=?',(second['id'],)).fetchone()
  assert row['status']=='queued' and row['scheduled_at']=='2026-12-30 16:00:00'
  assert eligible(d,{**second,'external_thread_key':'conversation'})
  time[0]+=timedelta(days=1)
  assert eligible(d,second);reserve_outreach(d,second);finish_outreach(d,second,True)
  assert d.execute("SELECT COUNT(*) n FROM outreach_daily_limits WHERE state='sent'").fetchone()['n']==2

def test_unknown_holds_day_but_explicit_failure_releases_it(system):
 app,_=system
 with app.context():
  d=get_db();first=job(d,1);second=job(d,2)
  reserve_outreach(d,first);finish_outreach(d,first)
  assert eligible(d,second);reserve_outreach(d,second);finish_outreach(d,second,uncertain=True)
  assert not eligible(d,first)

def test_total_and_sender_caps_defer_instead_of_delete(system):
 app,_=system;app.config.update(OUTREACH_DAILY_TOTAL=2,OUTREACH_DAILY_PER_ACCOUNT=1)
 with app.context():
  d=get_db();first=job(d,1,'a@test.invalid');second=job(d,1,'b@test.invalid');third=job(d,2,'c@test.invalid');fourth=job(d,2,'d@test.invalid')
  reserve_outreach(d,first);assert not eligible(d,second)
  assert eligible(d,third);reserve_outreach(d,third);assert not eligible(d,fourth)
  assert d.execute("SELECT COUNT(*) n FROM mail_jobs WHERE status='queued'").fetchone()['n']==4

def test_backfill_is_idempotent_and_does_not_send(system):
 app,_=system
 with app.context():
  d=get_db();first=job(d,1);d.execute("UPDATE mail_jobs SET status='sent',sent_at='2026-12-29 16:05:00' WHERE id=?",(first['id'],))
  daily.backfill(d);daily.backfill(d)
  assert d.execute('SELECT COUNT(*) n FROM outreach_daily_limits').fetchone()['n']==1
  assert daily.summary(d)['sent']==1

def test_next_workday_skips_weekend_and_observes_dst():
 assert daily.next_day(datetime(2027,1,9,1,tzinfo=timezone.utc))=='2027-01-11 16:00:00'
 assert daily.next_day(datetime(2027,7,6,0,tzinfo=timezone.utc))=='2027-07-06 15:00:00'

def test_logs_redact_secrets_and_keep_history(system):
 from email_system.operation_logs import redact,page
 app,_=system;app.config['LLM_API_KEY']='very-private-key'
 with app.context():
  assert 'very-private-key'not in redact('Bearer very-private-key')
  d=get_db();daily.event(d,'launch.paused',{'reason':'temporary DNS failure'})
  result=page(d);assert result['total']==1 and 'DNS'in result['rows'][0]['detail']

@pytest.mark.parametrize('harder_pause',[False,True])
def test_independent_monitor_recovery_preserves_newer_hard_pause(system,monkeypatch,harder_pause):
 from email_system import launch_campaign as launch
 app,time=system
 with app.context():
  d=get_db();launch.configure(d,'2026-12-29');launch.pause(d,launch.current(d),'temporary network',True,time[0]);d.commit()
  def probe(*args,**kwargs):
   assert not d.in_transaction
   if harder_pause:
    launch.pause(d,launch.current(d),'unknown delivery',False,time[0]);d.commit()
   return True
  monkeypatch.setattr('email_system.mailer.test_account',probe)
  result=launch.recover_from_monitor(app,time[0]+timedelta(minutes=31))
  assert result is (not harder_pause)
  assert launch.current(d)['status']==('paused'if harder_pause else'running')

def test_paused_dispatch_does_not_scan_thousands_of_unattempted_jobs(system,monkeypatch):
 from email_system import launch_campaign as launch,celery_app
 app,time=system
 with app.context():
  d=get_db();launch.configure(d,'2026-12-29');launch.pause(d,launch.current(d),'network',True,time[0]);job(d,1);d.commit()
 monkeypatch.setattr(celery_app,'runtime',app)
 monkeypatch.setattr(celery_app,'process_one',lambda *a:pytest.fail('paused queue must not enter full claim scans'))
 assert celery_app.dispatch_due_jobs.run()==0
