import json
from concurrent.futures import ThreadPoolExecutor
from time import sleep
from email_system import create_app
from email_system.db import get_db


def test_received_only_board_has_bounded_queries_and_ignores_unrelated_queue():
 from email_system.follow_up import follow_up_contacts
 app=create_app({'TESTING':True,'RENTAL_WORKFLOW':'application','RENTAL_AUTONOMOUS_ENABLED':True})
 with app.context():
  d=get_db();d.execute('DELETE FROM knowledge_emails');d.execute('DELETE FROM knowledge_records')
  aid=d.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('x','s@test.invalid','invalid',993,'ssl','x','x') RETURNING id").fetchone()['id']
  d.execute("INSERT INTO rental_contacts(email) VALUES('p@test.invalid')")
  d.executemany("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at) VALUES(?,'p@test.invalid','x','x','2030-01-01')",[(aid,)]*1000)
  statements=[];d.set_trace_callback(statements.append)
  assert follow_up_contacts(d,received_only=True)==[]
  d.set_trace_callback(None)
  assert len(statements)<20
  assert not any('FROM mail_jobs'in s for s in statements)
  value=json.dumps({'sender':'p@test.invalid','status':'ready','information':[],'date':'2026-12-30 01:00:00'})
  d.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(?,1,1,?)',(aid,value))
  statements=[];d.set_trace_callback(statements.append)
  rows=follow_up_contacts(d,received_only=True);d.set_trace_callback(None)
  assert len(rows)==1 and len(rows[0]['sent'])==1000
  assert len(statements)<20
  d.execute("INSERT INTO rental_contact_links(alias,canonical,source) VALUES('alias@test.invalid','p@test.invalid','operator')")
  d.execute("INSERT INTO rental_contact_links(alias,canonical,source,account_id,thread_key) VALUES('scoped@test.invalid','p@test.invalid','known_correspondent_cc',?,'other-thread')",(aid,))
  for uid,sender in [(2,'alias@test.invalid'),(3,'scoped@test.invalid')]:
   payload=json.dumps({'sender':sender,'status':'ready','information':[]})
   d.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(?,1,?,?)',(aid,uid,payload))
  rows=follow_up_contacts(d,received_only=True)
  assert len(rows)==1 and rows[0]['reply_count']==2  # Scoped links never become global aliases.


def test_original_mail_cache_coalesces_reads_and_separates_accounts(monkeypatch):
 from email_system import inbox
 app=create_app({'TESTING':True});calls=[]
 def read(*args):
  calls.append(args[1]['id']);sleep(.03);return ([{'uid':1}],{'body':'original'},'',123,None)
 monkeypatch.setattr(inbox,'_read_inbox_uncached',read)
 account={'id':1,'email_address':'s@test.invalid'}
 with ThreadPoolExecutor(max_workers=4)as pool:
  results=list(pool.map(lambda _:inbox.read_inbox(app,account,uid=1,validity=123),range(4)))
 assert calls==[1]
 results[0][1]['body']='changed'
 assert inbox.read_inbox(app,account,uid=1,validity=123)[1]['body']=='original'
 inbox.read_inbox(app,{**account,'id':2},uid=1,validity=123)
 inbox.read_inbox(app,account,uid=1,validity=124)
 assert calls==[1,2,1]
