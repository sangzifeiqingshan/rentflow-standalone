import json
import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.inbox_review import classify,page


def record(sender='agent@test.invalid',subject='Office available',status='received',body=True,error='',evidence=None):
 return {'sender':sender,'subject':subject,'status':status,'has_body':body,'error_message':error,'evidence_json':json.dumps(evidence or{})}


def test_bounces_and_pure_auto_notices_are_archived_not_successful_replies():
 r=classify(record(sender='mailer-daemon@test.invalid',status='ignored'))
 assert r['review_bucket']=='archived' and '退信'in r['review_label']
 r=classify(record(subject='Automatic reply: Out of office',status='ignored',error='系统邮箱或自动邮件'))
 assert r['review_bucket']=='archived' and '无需自动回复'in r['processing_label']


def test_business_body_is_visible_even_when_extraction_or_delivery_is_uncertain():
 r=classify(record(status='uncertain'))
 assert r['review_bucket']=='useful' and '投递待确认'in r['processing_label']
 assert '不代表房源'in r['review_reason']
 assert classify(record(body=False))['review_bucket']=='pending'
 assert classify(record(subject='Re: Automatic reply: Office',status='replied'))['review_bucket']=='useful'


def test_automatic_notice_with_evidence_can_still_supply_useful_contacts():
 evidence={'information':[{'text':'Returns Monday','evidence':'I return Monday'}]}
 assert classify(record(subject='Automatic reply',evidence=evidence))['review_bucket']=='useful'
 assert classify(record(subject='Automatic reply',evidence={'information':None}))['review_bucket']=='archived'
 assert classify(record(evidence={'stop_contact':True}))['review_bucket']=='archived'


def test_cards_filters_and_pagination_use_saved_mail_without_network():
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('x','s@test.invalid','invalid',993,'ssl','x','x') RETURNING id").fetchone()['id']
  for i in range(55):
   db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question) VALUES(?,?,'agent@test.invalid','Office','A useful business reply')",(aid,str(i)))
  for sender,subject in [('mailer-daemon@test.invalid','Failure'),('agent@test.invalid','Automatic reply'),('empty@test.invalid','Office')]:
   db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject) VALUES(?,?,?,?)",(aid,subject+sender,sender,subject))
  before=db.total_changes
  result=page(db)
  assert result['review_counts']=={'all':58,'useful':55,'archived':2,'pending':1}
  assert result['total']==55 and len(result['rows'])==50
  assert len(page(db,page=2)['rows'])==5
  assert page(db,view='archived')['total']==2
  assert page(db,view='pending')['total']==1
  assert page(db,view='all',query='empty@test.invalid')['total']==1
  assert db.total_changes==before


def test_business_categories_cover_audit_five_states_and_do_not_misread_useful_count():
 from email_system.inbox_review import BUSINESS_CATEGORIES
 r=classify(record(status='uncertain'))
 assert r['business_category']=='delivery_check' and r['business_category_label']=='待投递核对'
 r=classify(record(status='replied',evidence={'reply':'The tenant identity details are still pending confirmation on our side.'}))
 assert r['business_category']=='identity_pending' and r['business_category_label']=='身份待补'
 r=classify(record(status='replied',evidence={'reply':'Based on the figures you provided, this is an estimate only.','quotes':[{'reference':'Example Plaza'}]}))
 assert r['business_category']=='quoted' and r['business_category_label']=='已有房源报价'
 r=classify(record(status='replied',evidence={'requirements':{'status':'waiting_options'}}))
 assert r['business_category']=='no_match' and r['business_category_label']=='无当前匹配'
 r=classify(record(status='replied',evidence={'requirements':{'status':'review_required'}}))
 assert r['business_category']=='clarify' and r['business_category_label']=='需澄清'
 assert classify(record(sender='mailer-daemon@test.invalid',status='ignored'))['business_category']==''
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('x','s@test.invalid','invalid',993,'ssl','x','x') RETURNING id").fetchone()['id']
  db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status,evidence_json) VALUES(?,?,?,?,?,?,?)",(aid,'q1','agent@test.invalid','Office','Quote','replied',json.dumps({'quotes':[{'reference':'Example Plaza'}]})))
  db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?)",(aid,'q2','agent@test.invalid','Office','Uncertain','uncertain'))
  result=page(db)
  assert result['review_counts']['useful']==2
  assert result['business_category_counts']=={**{k:0 for k in BUSINESS_CATEGORIES},'quoted':1,'delivery_check':1}
  assert set(result['business_category_labels'])=={'identity_pending','quoted','clarify','no_match','delivery_check'}
  assert '不是合格房源数' in result['definition']
