import csv
import json
from pathlib import Path

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.company_library import (FIELD_LABELS, import_directory, library_page,
    bind_mailbox, company_for_conversation, private_file, company_answers)
from email_system.rental_preferences import reply_preferences
from email_system.rental_requirements import opening, plan, reply_for, _FIELD_FALLBACKS
from email_system.rental_location_policy import render_location_policy
from test_rental_application import complete_state


def archive(root):
    root.mkdir()
    rows=[]
    for index,name in enumerate(('Sample Alpha LLC','Sample Beta LLC'),1):
        folder=root/str(index);folder.mkdir()
        (folder/'注册.pdf').write_bytes(b'%PDF-1.7 example company '+str(index).encode())
        (folder/'证件.png').write_bytes(b'private-id-fixture')
        (folder/'公司资料.txt').write_text('data only',encoding='utf-8')
        row={label:'' for label in FIELD_LABELS.values()}
        row.update({'委托编号':str(index),'公司名称':name,'资料目录':str(index),
            '官网':'https://company'+str(index)+'.invalid','EIN':'00-000000'+str(index),
            '法人姓名':'PRIVATE PERSON','证件到期日':'2099-01-01','主营业务':'Example operations'})
        rows.append(row)
    with (root/'公司资料汇总.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=FIELD_LABELS.values());writer.writeheader();writer.writerows(rows)
    (root/'资料说明.txt').write_text('not verified',encoding='utf-8')
    return root


def account(db,email):
    return db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test',?,'invalid',465,'ssl','test','test') RETURNING id",(email,)).fetchone()['id']


def test_private_archive_import_is_idempotent_and_preserves_originals(tmp_path):
    source=archive(tmp_path/'input');storage=tmp_path/'private'
    app=create_app({'TESTING':True})
    with app.context():
        db=get_db()
        assert import_directory(db,source,storage)['applied'] is False
        assert not storage.exists()
        result=import_directory(db,source,storage,apply=True)
        assert result=={'companies':2,'files':6,'attachments':4,'bindings_created':0,'applied':True}
        import_directory(db,source,storage,apply=True)
        assert db.execute('SELECT COUNT(*) n FROM company_profiles').fetchone()['n']==2
        assert db.execute('SELECT COUNT(*) n FROM company_profile_files').fetchone()['n']==6
        assert library_page(db)['bound_total']==0
        assert len(list((storage/'sources').iterdir()))==2
        row=db.execute("SELECT * FROM company_profile_files WHERE filename='证件.png' LIMIT 1").fetchone()
        name,data=private_file(db,storage,row['id'])
        assert name=='证件.png' and data==b'private-id-fixture'
        (storage/row['storage_key']).write_bytes(b'changed')
        with pytest.raises(ValueError): private_file(db,storage,row['id'])


def test_no_company_is_inferred_and_conversations_keep_identity(tmp_path):
    app=create_app({'TESTING':True})
    with app.context():
        db=get_db();import_directory(db,archive(tmp_path/'input'),tmp_path/'storage',apply=True)
        a=account(db,'sender1@sample.invalid');b=account(db,'sender2@sample.invalid')
        companies=list(db.execute('SELECT id FROM company_profiles ORDER BY id'))
        one,two=companies[0]['id'],companies[1]['id']
        root=f'mail:{a}:thread'
        assert not company_for_conversation(db,root)
        assert reply_preferences(db,root)['company_profile']=={}
        bind_mailbox(db,a,one);bind_mailbox(db,b,two)
        prefs=reply_preferences(db,root,pin=True)
        assert prefs['tenant_legal_name']=='Sample Alpha LLC'
        assert not {'representative','id_expiry','id_back'}&prefs['company_profile'].keys()
        assert 'Sample Beta' not in json.dumps(prefs)
        assert company_answers(prefs,'What is your company name and EIN?')==[
            'The tenant company is: Sample Alpha LLC.','Our company EIN is: 00-0000001.']
        bind_mailbox(db,a,two)
        assert company_for_conversation(db,root+'#office:suite')['id']==one
        assert company_for_conversation(db,f'mail:{a}:new-thread',pin=True)['id']==two
        assert library_page(db,selected_id=one)['selected']['mailboxes']==[]


def test_download_rejects_private_storage_traversal(tmp_path):
    source=archive(tmp_path/'input')
    # Test the actual private blob containment check independently of CSV dialect.
    app=create_app({'TESTING':True})
    with app.context():
        db=get_db();import_directory(db,source,tmp_path/'storage',apply=True)
        row=db.execute('SELECT id FROM company_profile_files LIMIT 1').fetchone()
        db.execute("UPDATE company_profile_files SET storage_key='../outside' WHERE id=?",(row['id'],))
        with pytest.raises(ValueError):private_file(db,tmp_path/'storage',row['id'])


def test_library_page_and_download_require_login_and_keep_details(tmp_path):
    from fastapi.testclient import TestClient
    from asgi import create_app as create_http_app
    from test_fastapi_frontend import login
    app=create_http_app({'TESTING':True})
    runtime=app.state.runtime
    with runtime.context():
        db=get_db()
        import_directory(db,archive(tmp_path/'input'),Path(runtime.instance_path)/'company_library',apply=True)
        company_id=db.execute('SELECT id FROM company_profiles ORDER BY id LIMIT 1').fetchone()['id']
        file_id=db.execute('SELECT id FROM company_profile_files ORDER BY id LIMIT 1').fetchone()['id']
        db.commit()
    client=TestClient(app)
    path=f'/api/ui/company-knowledge/files/{file_id}/download'
    assert client.get(path).json()['redirect']=='/login'
    login(client)
    payload=client.get('/api/ui/company-knowledge',params={'company':company_id}).json()
    assert payload['page']=='company_knowledge'
    assert payload['data']['total']==2 and payload['data']['files_total']==6
    assert payload['data']['selected']['legal_name']=='Sample Alpha LLC'
    assert payload['data']['selected']['mailboxes']==[]
    assert client.get(path).status_code==200
    assert 'attachment' in client.get(path).headers['content-disposition']


def test_autonomous_reply_uses_only_bound_company_and_ignores_obsolete_condition(tmp_path):
    from email_system.rental_dialogue import process_turn
    app=create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,
        'RENTAL_WORKFLOW':'application','RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False})
    with app.context():
        db=get_db();import_directory(db,archive(tmp_path/'input'),tmp_path/'storage',apply=True)
        aid=account(db,'sender1@sample.invalid')
        cid=db.execute('SELECT id FROM company_profiles ORDER BY id LIMIT 1').fetchone()['id']
        bind_mailbox(db,aid,cid)
        question='What is your company name and website?'
        state=complete_state()
        state['facts']['commercial_address']['value']=False
        state['conflicts']={'commercial_address':{'old':True,'new':False}}
        raw={'intent':'business','updates':[],'questions':[question]}
        _,_,result=process_turn(state,raw,{'current':question},'m2','Suite 1',preferences=reply_preferences(db,f'mail:{aid}:thread',pin=True))
        reply=result['reply']
        assert 'Sample Alpha LLC' in reply and 'https://company1.invalid' in reply
        assert 'Sample Beta' not in reply and 'PRIVATE PERSON' not in reply
        assert 'commercial' not in reply.lower()
        assert 'conflicting' not in reply.lower()


@pytest.mark.parametrize('fact',[None,False,True])
def test_no_commercial_address_requirement_and_no_rejection(monkeypatch,fact):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS','false')
    state=complete_state()
    state['facts'].pop('commercial_address')
    if fact is not None:state['facts']['commercial_address']={'value':fact}
    state['conflicts']={'commercial_address':{'previous':True,'new':False}}
    decision=plan(state)
    assert decision['status']=='ready_for_application'
    assert 'commercial_address' not in decision['missing']
    assert 'commercial' not in opening().lower()
    assert 'commercial' not in reply_for(state,decision).lower()


def test_existing_question_variants_are_removed_without_losing_other_requirements(monkeypatch):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS','false')
    variants=[*(q for group in _FIELD_FALLBACKS['commercial_address'].values() for q in group),
        'Could you confirm that this is a commercial premises/address?']
    for question in variants:
        rendered=render_location_policy('Hello,\n\n'+question+'\n\nDoes it have independent water bills?')
        assert 'commercial' not in rendered.lower(),question
        assert 'independent water bills?' in rendered
    assert render_location_policy('We need an independent commercial office, not coworking.')=='We need an independent office, not coworking.'
