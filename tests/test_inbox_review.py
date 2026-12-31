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
   db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question) VALUES(?,?,?,'Office','A useful business reply')",(aid,str(i),f'agent{i}@test.invalid'))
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
  db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status,evidence_json) VALUES(?,?,?,?,?,?,?)",(aid,'q1','first@test.invalid','Office','Quote','replied',json.dumps({'quotes':[{'reference':'Example Plaza'}]})))
  db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?)",(aid,'q2','second@test.invalid','Office','Uncertain','uncertain'))
  result=page(db)
  assert result['review_counts']['useful']==2
  assert result['business_category_counts']=={**{k:0 for k in BUSINESS_CATEGORIES},'quoted':1,'delivery_check':1}
  assert set(result['business_category_labels'])=={'identity_pending','quoted','clarify','no_match','delivery_check'}
  assert '不是合格房源数' in result['definition']


def _account(db):
 return db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('x','s@test.invalid','invalid',993,'ssl','x','x') RETURNING id").fetchone()['id']


def test_same_contact_replies_merge_into_one_row_and_keep_every_message():
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=_account(db)
  ids=[]
  for message_id,sender,subject,status in [
   ('m1','rscott@cresa.com','First question','replied'),
   ('m2',' RScott@Cresa.COM ','Second question','replied'),
   ('m3','rscott@cresa.com','Latest question','uncertain')]:
   ids.append(db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?) RETURNING id",
    (aid,message_id,sender,subject,'Body '+subject,status)).fetchone()['id'])
  other=db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?) RETURNING id",
   (aid,'m4','other@cresa.com','Other contact','Body other','replied')).fetchone()['id']
  result=page(db)
  assert result['total']==2 and result['review_counts']=={'all':2,'useful':2,'archived':0,'pending':0}
  contact=next(r for r in result['rows'] if r['id']==ids[-1])
  assert contact['message_count']==3 and contact['message_ids']==[ids[-1],ids[1],ids[0]]
  assert contact['subject']=='Latest question' and contact['sender']=='rscott@cresa.com'
  assert [m['id'] for m in contact['messages']]==contact['message_ids']
  assert [m['subject'] for m in contact['messages']]==['Latest question','Second question','First question']
  assert contact['business_category']=='delivery_check'  # Representative = latest message.
  assert any(r['id']==other and r['message_count']==1 for r in result['rows'])
  assert result['rows'][0]['id']==other  # Newest record (other contact's latest reply) stays first.
  assert [r['id'] for r in result['rows']][1]==ids[-1]
  # Searching an older reply's subject still finds the merged contact record.
  found=page(db,query='First question')
  assert found['total']==1 and found['rows'][0]['message_count']==3
  # The detail page history also lists every reply of this contact across case/whitespace variants.
  from email_system.reply_details import detail_page
  detail=detail_page(app,ids[-1])
  assert [item['id'] for item in detail['history']]==list(reversed(ids))


def test_bounces_and_automatic_notices_are_not_merged_into_contacts():
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=_account(db)
  for message_id,sender,subject,status,error in [
   ('b1','mailer-daemon@cresa.com','Delivery Status Notification (Failure)','ignored',''),
   ('b2','MAILER-DAEMON@cresa.com','Undelivered Mail Returned to Sender','ignored',''),
   ('a1','rscott@cresa.com','Automatic reply: Out of office','ignored','系统邮箱或自动邮件'),
   ('a2','rscott@cresa.com','Automatic reply: Out of office again','ignored','系统邮箱或自动邮件'),
   ('c1','rscott@cresa.com','Real question one','replied',''),
   ('c2','rscott@cresa.com','Real question two','replied','')]:
   db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status,error_message) VALUES(?,?,?,?,?,?,?)",
    (aid,message_id,sender,subject,'Body' if status=='replied' else '',status,error))
  result=page(db,view='all')
  bounces=[r for r in result['rows'] if r['message_kind']=='退信通知']
  notices=[r for r in result['rows'] if r['message_kind']=='自动邮件']
  contacts=[r for r in result['rows'] if r['message_kind']=='业务来信']
  assert len(bounces)==2 and all(r['message_count']==1 for r in bounces)
  assert len(notices)==2 and all(r['message_count']==1 for r in notices)
  assert len(contacts)==1 and contacts[0]['message_count']==2
  assert result['total']==5 and result['review_counts']=={'all':5,'useful':1,'archived':4,'pending':0}
  assert result['archive_breakdown']=={'bounce':2,'automatic':2,'stopped':0}
  archived=page(db,view='archived')
  assert archived['total']==4 and all(r['message_count']==1 for r in archived['rows'])
  assert page(db,view='useful')['total']==1
  assert page(db,view='pending')['total']==0


def test_operator_contact_links_merge_aliases_and_pagination_counts_contacts():
 app=create_app({'TESTING':True})
 with app.context():
  db=get_db();aid=_account(db)
  db.execute("INSERT INTO rental_contact_links(alias,canonical,source) VALUES('alias@cresa.com','main@cresa.com','operator')")
  for message_id,sender,subject in [('l1','alias@cresa.com','Alias reply'),('l2','MAIN@cresa.com','Canonical reply')]:
   db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?)",(aid,message_id,sender,subject,'Body','replied'))
  merged=page(db,view='useful')
  assert merged['total']==1 and merged['rows'][0]['message_count']==2
  # Pagination is by merged contact records: 60 contacts with two replies each => 60 rows.
  for i in range(60):
   for j in range(2):
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status) VALUES(?,?,?,?,?,?)",
     (aid,f'p{i}-{j}',f'contact{i}@cresa.com',f'Reply {i}-{j}','Body','replied'))
  first=page(db,view='useful',page=1);second=page(db,view='useful',page=2)
  assert first['total']==61 and first['pages']==2 and len(first['rows'])==50 and len(second['rows'])==11
  assert all(r['message_count']==2 for r in first['rows']+second['rows'] if r['sender']!='MAIN@cresa.com' and 'main@cresa.com' not in r['sender'].lower())
  assert not ({r['id'] for r in first['rows']} & {r['id'] for r in second['rows']})
