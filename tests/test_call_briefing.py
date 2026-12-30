import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from email_system import create_app
from email_system.db import get_db
from email_system.call_requests import capture,page,update,export
from email_system.call_briefing import document_properties
from email_system.broker_directory import synchronize_profiles
from test_broker_directory import source,profile
from test_company_library import account
from test_fastapi_frontend import login


@pytest.fixture
def runtime():
    return create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,'RENTAL_WORKFLOW':'application',
        'RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False})


def call(db,aid,peer='one@broker.test',key='first',body='Please call me at +1 212 555 0199.'):
    mid=f'<{key}@sample.invalid>'
    reply=db.execute('''INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,question,status)
        VALUES(?,?,?,?,?,?,'uncertain') RETURNING id''',(aid,mid,key,peer,'Office inquiry '+key,body)).fetchone()['id']
    assert capture(db,aid,mid,key,peer,body)
    ident=db.execute('SELECT id FROM rental_call_requests WHERE account_id=? AND message_id=?',(aid,mid)).fetchone()['id']
    return ident,reply


def broker(db,email='one@broker.test',name='Taylor Broker',company='Example Agency',office='999 Broker Street'):
    profile(db,email,[source(full_name=name,company_name=company,business_email=email,office_address=office,
        mobile_phone='+12125550199',office_phone='+12125550222')]);synchronize_profiles(db)


def brochure(db,reply):
    data={'sources':[{'label':'office.pdf','text':
        'For Lease\nSample Plaza\n120 Sample Road\nExample City, California 91789\n'
        'AVAILABLE SPACES\nB-11 867 SF NNN ($0.72) $1.75 SF/month\nB-18 927 SF NNN ($0.72) $1.75 SF/month\n'
        'Legal notices\nContact our brokers\nTaylor Broker\nNot a new listing\nTelephone\nFooter\nCopyright\nLegal\n999 Broker Street'}],
        'warnings':['Photo OCR partial']}
    db.execute("INSERT INTO reply_resources(reply_id,status,result_json) VALUES(?,'done',?)",(reply,json.dumps(data)))


def csv_rows(data):
    assert data.startswith(b'\xef\xbb\xbf')
    return list(csv.DictReader(io.StringIO(data.decode('utf-8-sig'))))


def test_names_company_document_suites_and_sources_are_enriched_without_writes(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');broker(db)
        ident,reply=call(db,aid);brochure(db,reply);db.commit()
        changes=db.execute('SELECT total_changes() n').fetchone()['n']
        item=page(db)['requests'][0];result=csv_rows(export(db))
        assert item['broker_name']=='Taylor Broker' and item['broker_company']=='Example Agency'
        assert len(item['phone_numbers'])==2  # US country-code spelling deduplicated.
        assert item['broker_office_address']=='999 Broker Street'
        assert {p['suite'] for p in item['properties']}=={'B-11','B-18'}
        assert all(p['address']=='120 Sample Road, Example City, California 91789' for p in item['properties'])
        assert all('999 Broker Street' not in p['address'] for p in item['properties'])
        assert item['source_href']==f'/inbox/replies/{reply}' and item['warnings']
        assert len(result)==2 and {r['房号/套间'] for r in result}=={'B-11','B-18'}
        assert all(r['中介姓名']=='Taylor Broker' and r['来源邮件编号']==str(reply) for r in result)
        assert all('非确认全包' in key for key in result[0] if key.startswith('报价/'))
        assert db.execute('SELECT total_changes() n').fetchone()['n']==changes
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?',(reply,)).fetchone()['status']=='uncertain'


def test_missing_property_never_falls_back_to_broker_headquarters(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');broker(db)
        call(db,aid,body='Please call me.\nOur office is at 999 Broker Street.')
        item=page(db)['requests'][0];result=csv_rows(export(db))[0]
        assert not item['properties'] and item['broker_office_address']=='999 Broker Street'
        assert result['房源地址']=='尚未提供' and result['中介办公地址（非房源）']=='999 Broker Street'


def test_manual_details_persist_only_for_the_selected_call_and_reach_export(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');broker(db)
        first,_=call(db,aid);second,_=call(db,aid,key='other')
        original=db.execute('SELECT names_json FROM broker_contact_profiles').fetchone()['names_json']
        update(db,first,'assigned','Sales One','Call after reviewing brochure',{
            'broker_name':'Verified contact','property_address':'77 Confirmed Avenue','suite':'201',
            'area':'900 SF','rent_quote':'USD 2400/month; utilities to confirm','talking_points':'Confirm permitted use'})
        data={r['id']:r for r in page(db,'all')['requests']}
        assert data[first]['broker_name']=='Verified contact' and data[first]['assignee']=='Sales One'
        assert data[first]['properties'][0]['suite']=='201'
        assert data[second]['broker_name']=='Taylor Broker' and not data[second]['properties']
        result=csv_rows(export(db,'assigned'))
        assert len(result)==1 and result[0]['房源地址']=='77 Confirmed Avenue'
        assert result[0]['状态']=='已分配' and result[0]['待沟通事项']=='Confirm permitted use'
        assert db.execute('SELECT names_json FROM broker_contact_profiles').fetchone()['names_json']==original
        update(db,first,'done',details={'broker_name':''})
        assert page(db,'done')['requests'][0]['broker_name']=='Taylor Broker'
        assert db.execute("SELECT COUNT(*) n FROM rental_events WHERE kind='call.briefing_updated'").fetchone()['n']==2


@pytest.mark.parametrize('details',[{'unknown':'x'},{'broker_name':'x'*201},{'area':'bad\x00value'},{'suite':[]}])
def test_invalid_manual_fields_cannot_partially_update_status(runtime,details):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');ident,_=call(db,aid)
        with pytest.raises(ValueError):update(db,ident,'done',details=details)
        assert db.execute('SELECT status FROM rental_call_requests WHERE id=?',(ident,)).fetchone()['status']=='pending'


def test_property_cases_and_attachments_do_not_cross_mailbox_thread_or_contact(runtime):
    from test_mail_detail_boards import save_case
    with runtime.context():
        db=get_db();a=account(db,'one@sample.invalid');b=account(db,'two@sample.invalid')
        _,reply=call(db,a);_,other=call(db,b,key='second');brochure(db,other)
        for aid,root,ref,peer in [(a,f'mail:{a}:first','Correct office','one@broker.test'),
            (a,f'mail:{a}:second','Wrong thread','one@broker.test'),(b,f'mail:{b}:first','Wrong mailbox','one@broker.test'),
            (a,f'mail:{a}:first#office:other','Wrong contact','other@broker.test')]:
            save_case(db,aid,root,ref,peer)
        first=next(r for r in page(db,'all')['requests'] if r['reply_id']==reply)
        assert [p['address'] for p in first['properties']]==['Correct office']


def test_multiple_document_locations_never_share_unscoped_suite_rows():
    props=document_properties({'label':'multiple.pdf','text':
        'For Lease\n10 First Road\nFor Lease\n20 Second Street\nB-11 867 SF $1.75 SF/month'})
    assert len(props)==2 and all(not p['suite'] for p in props)
    assert all(not p['rent_quote'] for p in props)


def test_suite_quotes_exclude_other_suites_and_demographic_money():
    props=document_properties({'label':'office.pdf','text':
        'For Lease\n120 Sample Road\nB-09 2167 SF NNN ($0.72) $3.00 SF/month\n'
        'B-11 867 SF NNN ($0.72) $1.75 SF/month\n'
        'AVERAGE HH INCOME $93261\nAVERAGE HOUSE VALUE $557058\nPopulation 14804'})
    by_suite={p['suite']:p for p in props}
    assert '$3.00' in by_suite['B-09']['rent_quote'] and '$1.75' not in by_suite['B-09']['rent_quote']
    assert '$1.75' in by_suite['B-11']['rent_quote'] and '$3.00' not in by_suite['B-11']['rent_quote']
    assert all('INCOME' not in p['rent_quote'] and '557058' not in p['rent_quote'] for p in props)


def test_search_and_filtered_export_match_names_addresses_status_and_phone(runtime):
    with runtime.context():
        db=get_db();a=account(db,'tenant@sample.invalid');broker(db);first,reply=call(db,a);brochure(db,reply)
        second,_=call(db,a,peer='another@sample.invalid',key='second');update(db,second,'done')
        assert len(page(db,'all','Sample Road')['requests'])==1
        assert len(page(db,'all','Example Agency')['requests'])==1
        assert len(page(db,'all','212 555 0199')['requests'])==2
        assert len(csv_rows(export(db,'pending','Taylor')))==2  # Two suites, one call.
        assert not csv_rows(export(db,'done','Taylor'))


def test_export_does_not_silently_truncate_at_screen_limit_and_escapes_formulas(runtime):
    with runtime.context():
        db=get_db();a=account(db,'tenant@sample.invalid')
        for i in range(503):
            db.execute('''INSERT INTO rental_call_requests(account_id,message_id,thread_key,recipient,phone_numbers_json,request_text)
                VALUES(?,?,?,'agent@sample.invalid','[]',?)''',(a,f'm{i}',f't{i}','  =danger()'))
        data=page(db,'all');result=csv_rows(export(db))
        assert len(data['requests'])==500 and data['has_more']
        assert len(result)==503 and all(r['原始请求'].startswith("'  =") for r in result)


def test_routes_require_login_csrf_and_export_saved_details(runtime):
    from asgi import create_app as http_app
    with runtime.context():
        db=get_db();a=account(db,'tenant@sample.invalid');ident,_=call(db,a);db.commit()
    client=TestClient(http_app(runtime=runtime))
    assert client.get('/api/ui/call-requests').json()['redirect']=='/login'
    assert client.get('/api/ui/call-requests/export').json()['redirect']=='/login'
    token=login(client)
    assert client.post(f'/api/ui/call-requests/{ident}',data={'status':'done'}).status_code==400
    response=client.post(f'/api/ui/call-requests/{ident}',data={'csrf_token':token,'status':'assigned',
        'broker_name':'Casey Agent','property_address':'50 Lease Road','suite':'A-1','assignee':'Sales'})
    assert response.json()['redirect']=='/call-requests?status=all'
    payload=client.get('/api/ui/call-requests?status=assigned&q=Lease').json()['data']
    assert payload['requests'][0]['broker_name']=='Casey Agent'
    result=client.get('/api/ui/call-requests/export?format=csv&status=assigned&q=Casey')
    assert 'attachment' in result.headers['content-disposition']
    assert csv_rows(result.content)[0]['房号/套间']=='A-1'
