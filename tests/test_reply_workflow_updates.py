import json
import random
from email.message import EmailMessage
from pathlib import Path

import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.company_library import assign_unbound_mailboxes,company_for_conversation
from email_system.rental_preferences import reply_preferences
from email_system.rental_dialogue import process_turn
from email_system.reply_resources import capture_message,inspect,public_target,property_link,view
from email_system.inbox_review import page
from email_system.call_requests import capture,page as call_page
from test_company_library import archive,account


@pytest.fixture
def runtime():
    return create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,'RENTAL_WORKFLOW':'application',
        'RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False,'RENTAL_PROGRESSIVE_DISCOVERY':True})


def message(db,aid,*,body='',status='ignored',sender='agent@sample.invalid',subject='Automatic reply'):
    return db.execute('''INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,question,status)
        VALUES(?,?,?,?,?,?) RETURNING id''',(aid,'<'+str(random.random())+'@sample.invalid>',sender,subject,body,status)).fetchone()['id']


def test_random_binding_is_one_to_one_repeat_safe_and_preserves_conversation(runtime,tmp_path):
    from email_system.company_library import import_directory
    with runtime.context():
        db=get_db();import_directory(db,archive(tmp_path/'input'),tmp_path/'storage',apply=True)
        a,b=account(db,'one@sample.invalid'),account(db,'two@sample.invalid')
        first=assign_unbound_mailboxes(db,chooser=random.Random(7))
        assert len(first)==2 and len({r['company_id'] for r in first})==2
        before=company_for_conversation(db,f'mail:{a}:thread',pin=True)
        assert assign_unbound_mailboxes(db)==[]
        assert company_for_conversation(db,f'mail:{a}:thread')['id']==before['id']
        assert company_for_conversation(db,f'mail:{b}:thread')['id']!=before['id']


def test_phone_request_preserves_business_facts_and_captures_source(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid')
        body='The property is available now. What type of business do you have? Please call me tomorrow on +1 212 555 0199.'
        raw={'intent':'human','updates':[{'field':'rental_available','value':True,'source_id':'current','evidence':'The property is available now.','correction':False}],'questions':['What type of business do you have?']}
        state,_,out=process_turn({},raw,{'current':body},'m','office',preferences={'tenant_business_activity':'Software consulting'})
        assert state['facts']['rental_available']['value'] is True
        assert 'Software consulting' in out['reply'] and 'call has been noted' not in out['reply']
        assert 'arrange a call' in out['reply'] or 'follow up' in out['reply']
        assert capture(db,aid,'<call@sample.invalid>','thread','agent@sample.invalid',body)
        assert not capture(db,aid,'<call@sample.invalid>','thread','agent@sample.invalid',body)
        r=call_page(db)['requests'][0]
        assert r['phone_numbers']==['+1 212 555 0199'] and r['message_id']=='<call@sample.invalid>'
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0


def test_semantic_repairs_and_unrestricted_preferences(runtime):
    with runtime.context():
        for text in ("I don't have any office space that small available",'We do not have any available offices'):
            _,_,out=process_turn({}, {'intent':'business','updates':[],'questions':[]},{'current':text},'m','office')
            assert out['active_plan']['status']=='waiting_options'
            assert 'Is the property currently available' not in out['reply']
        state,_,out=process_turn({}, {'intent':'wait','updates':[],'questions':[]},{'current':"Why not? That's not normal"},'m','office',preferences={'company_profile':{'legal_name':'Example LLC','business_activity':'Consulting'}})
        assert state['intent']=='business' and 'Example LLC' in out['reply'] and 'wait for' not in out['reply']
        _,_,out=process_turn({}, {'intent':'business','updates':[],'questions':[]},{'current':'Please confirm locations of preference. What size?'},'m','office',preferences={'search_area':'不限城市','office_size':'面积不限'})
        assert 'do not restrict the city' in out['reply'] and 'no fixed minimum' in out['reply']
        _,_,out=process_turn({}, {'intent':'business','updates':[],'questions':[]},{'current':'What'},'m','office')
        assert 'USD 5,000' in out['reply'] and 'preferences we have not yet confirmed' not in out['reply']


def test_archived_pdf_and_html_link_are_read_without_changing_delivery(runtime,monkeypatch):
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid');ident=message(db,aid)
        mail=EmailMessage();mail.set_content('See the attached details.')
        mail.add_alternative('<p>Office options</p><a href="https://files.sample.invalid/view/abcdef">Download flyer</a><a href="https://sample.invalid/unsubscribe">Download preferences</a>',subtype='html')
        mail.add_attachment(b'%PDF-fixture',maintype='application',subtype='pdf',filename='office.pdf')
        capture_message(db,ident,mail,'See the attached details.')
        def parse(detail,**kwargs):
            return ([{'id':'attachment-0','label':a['filename'],'text':'For Lease. Suite B-11. Lease rate USD 2000/month.'} for a in detail['attachment_contents']],[])
        monkeypatch.setattr('email_system.attachment_text.attachment_sources',parse)
        fetched=[]
        def reader(url):fetched.append(url);return url,'application/pdf',b'%PDF-linked-fixture'
        result=inspect(runtime,db,ident,reader=reader)
        assert result['has_property_content'] and len(result['sources'])==2
        assert fetched==['https://files.sample.invalid/view/abcdef']
        assert view(db,ident)['files'][0]['filename']=='office.pdf'
        assert page(db,view='useful')['total']==1
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?',(ident,)).fetchone()['status']=='ignored'
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0


@pytest.mark.parametrize('url',['http://127.0.0.1/a.pdf','https://[::1]/a.pdf','https://169.254.169.254/x','https://user:pass@example.com/a.pdf','file:///x.pdf','https://example.com:8443/a.pdf'])
def test_resource_reader_rejects_internal_or_unsupported_targets(url):
    with pytest.raises(ValueError):public_target(url)


def test_links_exclude_account_actions_and_social_tracking():
    assert property_link('https://properties.sample.invalid/office')
    assert not property_link('https://sample.invalid/unsubscribe?brochure=1')
    assert not property_link('https://linkedin.com/company/property')


def test_exact_detail_and_attachment_are_scoped_to_message(runtime):
    from asgi import create_app as http_app
    from fastapi.testclient import TestClient
    from test_fastapi_frontend import login
    app=http_app(runtime=runtime);client=TestClient(app)
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid')
        one=message(db,aid,body='First exact original',status='retrying',subject='Office')
        two=message(db,aid,body='Second exact original',status='retrying',subject='Office')
        mail=EmailMessage();mail.set_content('first');mail.add_attachment(b'private',maintype='application',subtype='pdf',filename='office.pdf')
        capture_message(db,one,mail,'First exact original');fid=view(db,one)['files'][0]['id'];db.commit()
    assert client.get(f'/api/ui/inbox/replies/{one}').json()['redirect']=='/login'
    login(client)
    response=client.get(f'/api/ui/inbox/replies/{one}').json()
    assert response['page']=='reply_detail' and response['data']['question']=='First exact original'
    assert response['data']['inbox_href']==f'/inbox/replies/{one}#original'
    assert response['data']['progress_href']==f'/inbox/replies/{one}#contact-progress'
    assert client.get(f'/api/ui/inbox/replies/{one}/files/resource/{fid}').content==b'private'
    assert client.get(f'/api/ui/inbox/replies/{two}/files/resource/{fid}').status_code==404
    assert client.post(f'/api/ui/inbox/replies/{one}/resources').status_code==400
