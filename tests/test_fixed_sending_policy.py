from datetime import datetime,timezone
import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.auto_reply import reply_window_due
from email_system.worker import merge_work_clock,work_hours_enabled,job_timezone
from email_system.contact_timezone import working_hours_config

@pytest.mark.parametrize('instant,due',[
 ('2027-01-04T16:00:00+00:00',None),
 ('2027-01-04T15:59:59+00:00','2027-01-04 16:00:00'),
 ('2027-01-05T02:00:00+00:00','2027-01-05 16:00:00'),
 ('2027-01-09T02:00:00+00:00','2027-01-11 16:00:00'),
 ('2027-07-05T15:00:00+00:00',None),
 ('2027-07-06T01:00:00+00:00','2027-07-06 15:00:00'),
])
def test_fixed_clock_ignores_old_switch_and_honors_weekends_dst(instant,due):
 app=create_app({'TESTING':True,'RENTAL_LAUNCH_REQUIRED':True,'MAIL_WORK_HOURS_ENABLED':False,
     'MAIL_WORK_START_HOUR':0,'MAIL_WORK_END_HOUR':24,'RENTAL_SEND_TIMEZONE':'Australia/Melbourne'})
 with app.context():
  db=get_db();db.execute("INSERT INTO settings(key,value) VALUES('work_hours_send_enabled','0')");db.commit()
  now=datetime.fromisoformat(instant);result=reply_window_due(app,now)
  assert (result.strftime('%Y-%m-%d %H:%M:%S')if result else None)==due
  assert working_hours_config(app.config)==(8,18) and work_hours_enabled()
  job={'scheduled_inquiry':0,'external_case_id':'','knowledge_snapshot':''}
  assert job_timezone(job)=='America/Los_Angeles'
  assert merge_work_clock(job,now)==(due is None)

def test_overview_keeps_cancelled_audit_out_of_queue_and_effective_records():
 from email_system.overview import cards,details
 app=create_app({'TESTING':True})
 with app.context():
  d=get_db();aid=d.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('x','s@test.invalid','smtp.invalid',587,'starttls','x','x') RETURNING id").fetchone()['id']
  for status in ['queued','sent','cancelled','cancelled']:
   d.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(?,'r@test.invalid','x','x','2027-01-01',?)",(aid,status))
  counts={r['key']:r['count']for r in cards(d)}
  assert counts['pending']==1 and counts['records']==2
  assert details(d,'pending')['total']==1 and details(d,'records')['total']==2
  assert details(d,'cancelled')['total']==2
