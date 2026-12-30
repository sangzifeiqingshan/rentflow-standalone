import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.reply_details import read_detail,message_kind


@pytest.fixture
def detail_app():
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','sender@test.invalid','invalid',993,'ssl','test','unused') RETURNING id").fetchone()['id']
  ident=db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message) VALUES(?,'<bounce@test.invalid>','mailer-daemon@test.invalid','Delivery Status Notification (Failure)','ignored','系统邮箱或自动邮件') RETURNING id",(aid,)).fetchone()['id'];db.commit()
 return app,ident


def test_historical_body_is_fetched_and_cached_without_changing_processing_state(detail_app,monkeypatch):
 app,ident=detail_app;calls=[]
 def fetch(*args):calls.append(args[-1]);return 'Recipient address rejected: mailbox does not exist.',91,22
 monkeypatch.setattr('email_system.reply_details.fetch_original',fetch)
 with app.context():
  first=read_detail(app,ident);second=read_detail(app,ident)
  assert first['question']==second['question'] and 'rejected'in first['question']
  assert first['message_kind']=='退信通知'and 'uid=91'in first['inbox_href']
  assert len(calls)==1
  assert get_db().execute('SELECT status FROM auto_reply_messages WHERE id=?',(ident,)).fetchone()['status']=='ignored'
  assert get_db().execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0


def test_unavailable_original_is_explained_and_retryable(detail_app,monkeypatch):
 app,ident=detail_app
 def fail(*args):raise OSError('offline')
 monkeypatch.setattr('email_system.reply_details.fetch_original',fail)
 with app.context():
  result=read_detail(app,ident)
  assert result['body_error']and result['inbox_href']
  assert get_db().execute('SELECT COUNT(*) n FROM reply_detail_cache').fetchone()['n']==0


def test_saved_body_needs_no_mailbox_connection(detail_app,monkeypatch):
 app,ident=detail_app
 monkeypatch.setattr('email_system.reply_details.fetch_original',lambda *a:pytest.fail('unnecessary network access'))
 with app.context():
  d=get_db();d.execute('UPDATE auto_reply_messages SET question=? WHERE id=?',('Original body',ident));d.commit()
  assert read_detail(app,ident)['question']=='Original body'


def test_message_classification_distinguishes_automatic_mail():
 assert message_kind({'sender':'agent@test.invalid','subject':'Automatic reply: office','error_message':'系统邮箱或自动邮件'})=='自动邮件'
 assert message_kind({'sender':'agent@test.invalid','subject':'Office available','error_message':''})=='业务来信'
