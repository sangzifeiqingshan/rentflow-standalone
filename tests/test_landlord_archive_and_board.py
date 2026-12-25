"""Contact diagrams and physical isolation for historical reply archives."""
import io
import json
import sqlite3
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from werkzeug.datastructures import FileStorage

from email_system.db import get_db
from email_system.follow_up import contact_rental_progress
from email_system.landlord_knowledge import (archive_inbound,backfill_live,import_test,save_message,
    search,store,test_store_path as archive_path)
from email_system.rental_application import claim,run_turn
from test_rental_application import system,full_extraction,extraction
from test_rental_deal_flow import ready_case,login,ROOT


def upload(rows,name='historical-test.json'):
    return FileStorage(stream=io.BytesIO(json.dumps(rows).encode('utf-8')),filename=name)


def sample(owner='landlord@example.com',mailbox='historical-us@example.com',body='[DEMO] Suite T rent is USD 4200 per month.'):
    return {'mailbox':mailbox,'landlord_email':owner,'sender':owner,'subject':'[DEMO] Historical reply',
        'body':body,'message_id':'<'+owner+':'+mailbox+'>','received_at':'2025-01-02 12:00:00','property_reference':'Suite T'}


def test_new_application_still_has_contact_flow_with_evidence(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();case=ready_case(system,monkeypatch)
        data=contact_rental_progress(db,1,'agent@example.com')
        board=data['rental_application_progress']
        assert data['rental_application_cases']
        assert board['progress']['conversation_key']==ROOT
        assert [s['stage'] for s in board['stages']]==['quote','rental_guarantee','bills','video','door_sign','services','application','outcome']
        assert board['progress']['current_stage']=='application'
        assert board['progress']['progress_percent']<100
        assert next(s for s in board['stages'] if s['stage']=='outcome')['status']=='pending'
        assert any('USD 5000' in f['evidence'] for f in board['stage_fields']['quote'])
        assert board['stage_summaries']['outcome'][0][1]=='尚未确认租到房子'


def test_two_offices_have_switchable_boards_without_mixed_bill_state(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();ready_case(system,monkeypatch)
        body='Suite B rent is USD 4800 per month.';raw=extraction('monthly_rent',{'amount':4800,'currency':'USD','period':'month'},body)
        raw['office_reference']={'reference':'Suite B','evidence':body}
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
        run_turn(system.state.runtime,db,ROOT,'m2','A',body,[])
        data=contact_rental_progress(db,1,'agent@example.com')
        assert len(data['rental_board_cases'])==2
        for entry in data['rental_board_cases']:
            selected=contact_rental_progress(db,1,'agent@example.com',entry['conversation_key'])['rental_application_progress']
            bills=next(s for s in selected['stages'] if s['stage']=='bills')
            assert bills['status']==('waiting_customer' if entry['property_id']=='Suite B' else 'completed')
        assert contact_rental_progress(db,1,'another-owner@example.com',ROOT) is None


def test_real_incoming_reply_is_archived_even_when_model_is_unavailable(system,monkeypatch):
    from email_system import auto_reply
    from email_system.rental_contacts import save_contact
    runtime=system.state.runtime;runtime.config.update(AUTO_REPLY_ENABLED=True,MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(side_effect=RuntimeError('offline model unavailable')))
    sent=Mock();monkeypatch.setattr(auto_reply,'send_job',sent)
    mail=EmailMessage();mail['From']='agent@example.com';mail['To']='us@example.com';mail['Subject']='[DEMO] Rent reply'
    mail['Message-ID']='<archive-real-path@example.com>';mail['In-Reply-To']='thread-1';mail.set_content('[DEMO] The rent is USD 4200 per month.')
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com');db.execute("UPDATE auto_reply_threads SET peer='agent@example.com' WHERE thread_key='thread-1'");db.commit()
        account=db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone()
        auto_reply._handle_message(runtime,account,mail.as_bytes(),str(mail['Message-ID']))
        archived=search(db,'live',mailbox='us@example.com',landlord='agent@example.com')
        assert archived['total']==1 and '4200' in archived['messages'][0]['body']
        assert not archive_path(runtime).exists()
    sent.assert_not_called()


def test_saved_conditions_are_archived_with_office_and_quote_source(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();ready_case(system,monkeypatch)
        result=search(db,'live',mailbox='us@example.com',landlord='agent@example.com',q='5000')
        rent=next(i for i in result['items'] if i['field_name']=='monthly_rent')
        assert rent['property_reference']=='A' and rent['value']['amount']==5000
        assert rent['message_key']=='m1' and rent['status']=='reported'


def test_history_import_only_touches_a_separate_test_database(system):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();tables=['mail_jobs','rental_contacts','rental_application_cases','reply_knowledge','knowledge_emails','landlord_archive_messages']
        before={t:db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in tables}
        result=import_test(runtime,upload([sample()]))
        assert result['environment']=='test' and result['inserted']==1
        assert archive_path(runtime).resolve()!=Path(runtime.config['DATABASE']).resolve()
        assert {t:db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in tables}==before
        with store(runtime,'test') as archive:
            test=search(archive,'test',landlord='landlord@example.com')
            assert test['total']==1 and test['messages'][0]['source_kind']=='historical_test_import'
            assert not archive.execute("SELECT 1 FROM sqlite_master WHERE name='mail_jobs'").fetchone()


def test_identical_owner_is_isolated_by_environment_and_own_mailbox(system):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();save_message(db,sample(body='[DEMO] LIVE only USD 3000.'),source_kind='received_mail')
        import_test(runtime,upload([sample(body='[DEMO] TEST only USD 4900.'),sample(mailbox='different-us@example.com',body='[DEMO] Other mailbox USD 2000.')]))
        assert search(db,'live',q='TEST')['total']==0
        with store(runtime,'test') as archive:
            assert search(archive,'test',q='LIVE')['total']==0
            scoped=search(archive,'test',mailbox='historical-us@example.com',landlord='landlord@example.com')
            assert scoped['total']==1 and '4900' in scoped['messages'][0]['body']


def test_import_is_idempotent_and_keeps_changed_reply_revision(system):
    runtime=system.state.runtime
    assert import_test(runtime,upload([sample()]))['inserted']==1
    assert import_test(runtime,upload([sample()]))['duplicates']==1
    assert import_test(runtime,upload([sample(body='[DEMO] Revised monthly rent is USD 4500.')]))['inserted']==1
    with store(runtime,'test') as archive:assert search(archive,'test')['total']==2


def test_invalid_batch_rolls_back_messages_and_original_file(system):
    runtime=system.state.runtime
    bad=sample(owner='invalid-address')
    with pytest.raises(ValueError):import_test(runtime,upload([sample(),bad]))
    with store(runtime,'test') as archive:
        assert search(archive,'test')['total']==0
        assert archive.execute('SELECT COUNT(*) FROM landlord_archive_imports').fetchone()[0]==0


def test_eml_preserves_quote_attachments_and_original_bytes_without_registering_contact(system):
    runtime=system.state.runtime;mail=EmailMessage();mail['From']='"[DEMO] Owner" <owner@example.com>'
    mail['To']='historical-us@example.com';mail['Message-ID']='<historical-with-file@example.com>';mail['Subject']='[DEMO] Office details'
    mail.set_content('[DEMO] We can provide separate water and electricity bills.')
    mail.add_attachment(b'demo attachment only',maintype='text',subtype='plain',filename='demo-note.txt')
    raw=mail.as_bytes();result=import_test(runtime,FileStorage(stream=io.BytesIO(raw),filename='reply.eml'),'historical-us@example.com')
    with store(runtime,'test') as archive:
        row=search(archive,'test')['messages'][0]
        assert row['landlord_email']=='owner@example.com'
        assert json.loads(row['metadata_json'])['attachments']==['demo-note.txt']
        original=archive.execute('SELECT data FROM landlord_archive_imports WHERE id=?',(result['import_id'],)).fetchone()[0]
        assert bytes(original)==raw


def test_test_store_cannot_point_at_live_or_another_operational_database(system,tmp_path):
    runtime=system.state.runtime;runtime.config['LANDLORD_TEST_DATABASE']=runtime.config['DATABASE']
    with pytest.raises(ValueError,match='正式业务数据库'):import_test(runtime,upload([sample()]))
    alternate=tmp_path/'unrelated.sqlite3'
    with sqlite3.connect(alternate) as db:db.execute('CREATE TABLE mail_jobs(id INTEGER PRIMARY KEY)')
    runtime.config['LANDLORD_TEST_DATABASE']=str(alternate)
    with pytest.raises(ValueError,match='拒绝'):import_test(runtime,upload([sample()]))
    with sqlite3.connect(alternate) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='landlord_archive_messages'").fetchone()


def test_multiple_sources_link_to_one_message_and_backfill_is_repeatable(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();ready_case(system,monkeypatch)
        body,_=full_extraction();db.execute("UPDATE auto_reply_messages SET question=? WHERE message_id='m1'",(body,))
        first=backfill_live(db);second=backfill_live(db)
        assert first['inserted']==1 and second['processed']==0
        record=sample()
        a=save_message(db,record,source_kind='synchronized_reply',source_record='inbox:100')
        b=save_message(db,record,source_kind='received_mail',source_record='external:100')
        assert a[0]==b[0] and b[1] is False
        assert db.execute('SELECT COUNT(*) FROM landlord_archive_sources WHERE archive_message_id=?',(a[0],)).fetchone()[0]==2


@pytest.mark.parametrize('path',['/landlord-knowledge','/landlord-test-knowledge','/landlord-knowledge/import-template','/landlord-knowledge/test-imports/1/download'])
def test_archive_pages_and_downloads_require_login(system,path):
    assert TestClient(system).get('/api/ui'+path).json()['redirect']=='/login'


def test_test_import_route_requires_csrf_and_explicit_test_environment(system):
    client=login(system);token=client.get('/api/ui/landlord-test-knowledge').json()['csrf_token']
    data=json.dumps([sample()]).encode()
    files={'file':('history.json',data,'application/json')}
    assert client.post('/api/ui/landlord-knowledge/import-test',data={'environment':'test'},files=files).status_code==400
    response=client.post('/api/ui/landlord-knowledge/import-test',data={'csrf_token':token,'environment':'live'},files=files)
    assert response.status_code==400
    response=client.post('/api/ui/landlord-knowledge/import-test',data={'csrf_token':token,'environment':'test'},files=files)
    assert response.status_code==200,response.text
    result=response.json()['data'];assert result['is_test'] and result['total']==1
    assert client.get('/api/ui/landlord-knowledge').json()['data']['total']==0
    assert client.get('/api/ui/landlord-test-knowledge?environment=live').json()['data']['is_test'] is True
    original=client.get('/api/ui/landlord-knowledge/test-imports/1/download')
    assert original.content==data


def test_demo_inbox_api_exposes_board_and_individual_office_selection():
    from tools.run_separated_demo import create_demo
    app=create_demo();client=TestClient(app);token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'csrf_token':token,'password':'demo-test-password'})
    data=client.get('/api/ui/inbox/follow-up/1/agent@example.com').json()['data']
    assert len(data['rental_board_cases'])==2 and data['rental_application_progress']
    assert len(data['rental_application_cases'])==2
    for case in data['rental_board_cases']:
        result=client.get('/api/ui/inbox/follow-up/1/agent@example.com',params={'conversation_key':case['conversation_key']})
        assert result.status_code==200
        assert result.json()['data']['rental_application_progress']['progress']['conversation_key']==case['conversation_key']
    assert client.get('/api/ui/inbox/follow-up/1/video-agent@example.com',params={'conversation_key':data['rental_board_cases'][0]['conversation_key']}).status_code==404


def test_csv_and_excel_history_import_keep_multiline_quotes(system):
    import csv
    from openpyxl import Workbook
    buffer=io.StringIO();writer=csv.writer(buffer)
    writer.writerow(['我方邮箱','房东邮箱','发件人','主题','正文','时间'])
    writer.writerow(['csv-us@example.com','csv-owner@example.com','csv-owner@example.com','[DEMO] CSV','[DEMO] USD 4200 per month.\nSeparate water bill.','2025-01-02'])
    result=import_test(system.state.runtime,FileStorage(stream=io.BytesIO(buffer.getvalue().encode('utf-8-sig')),filename='history.csv'))
    assert result['inserted']==1
    workbook=Workbook();sheet=workbook.active
    sheet.append(['mailbox','landlord_email','sender','subject','body'])
    sheet.append(['xlsx-us@example.com','xlsx-owner@example.com','xlsx-owner@example.com','[DEMO] Excel','[DEMO] Exterior filming costs USD 80 one time.'])
    raw=io.BytesIO();workbook.save(raw);workbook.close();raw.seek(0)
    result=import_test(system.state.runtime,FileStorage(stream=raw,filename='history.xlsx'))
    assert result['inserted']==1
    with store(system.state.runtime,'test') as archive:
        assert search(archive,'test',landlord='csv-owner@example.com')['messages'][0]['body'].count('\n')==1
        assert search(archive,'test',landlord='xlsx-owner@example.com',q='80')['total']==1


def test_configured_test_library_survives_a_fresh_app_instance(system,tmp_path):
    from asgi import create_app
    path=tmp_path/'persisted-test'/'history.sqlite3'
    system.state.runtime.config['LANDLORD_TEST_DATABASE']=str(path)
    import_test(system.state.runtime,upload([sample()]))
    restarted=create_app({'TESTING':True,'RENTAL_WORKFLOW':'application','LANDLORD_TEST_DATABASE':str(path)})
    with store(restarted.state.runtime,'test') as archive:
        assert search(archive,'test')['total']==1
    with restarted.state.runtime.context():assert get_db().execute('SELECT COUNT(*) FROM landlord_archive_messages').fetchone()[0]==0
