from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from email_system.db import get_db
from email_system.call_excel import export
from email_system.call_requests import update,EXPORT_HEADERS
from test_call_briefing import runtime,call,broker,brochure
from test_company_library import account
from test_fastapi_frontend import login


def reopen(data):
    assert data.startswith(b'PK')
    return load_workbook(BytesIO(data))


def test_default_system_download_is_formatted_excel_from_current_database(runtime):
    from asgi import create_app
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');broker(db)
        ident,reply=call(db,aid);brochure(db,reply);db.commit()
        changes=db.execute('SELECT total_changes() n').fetchone()['n']
        direct=export(db)
        assert db.execute('SELECT total_changes() n').fetchone()['n']==changes
    client=TestClient(create_app(runtime=runtime))
    assert client.get('/api/ui/call-requests/export').json()['redirect']=='/login'
    login(client)
    response=client.get('/api/ui/call-requests/export')
    assert response.status_code==200 and '.xlsx' in response.headers['content-disposition']
    assert response.headers['content-type'].startswith('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    for data in (direct,response.content):
        book=reopen(data);assert book.sheetnames==['业务员交接','完整资料29列']
        brief=book.worksheets[0];full=book.worksheets[1]
        assert [c.value for c in full[1]]==EXPORT_HEADERS
        assert brief['B2'].value=='Taylor Broker' and brief['C2'].value=='Example Agency'
        assert brief['E2'].value=='120 Sample Road, Example City, California 91789'
        assert {brief.cell(row,6).value for row in (2,3)}=={'B-11','B-18'}
        assert full.max_row==3 and full.max_column==29 and book.active==brief
        assert brief['L2'].value==reply and brief['L2'].hyperlink.target=="#'完整资料29列'!A2"
        for sheet in book:
            assert sheet.freeze_panes=='C2' and sheet.row_dimensions[1].height>=30
            assert sheet.column_dimensions['B'].width>=18
            assert sheet['B1'].font.bold and sheet['B2'].alignment.wrap_text
            assert len(sheet.tables)==1
        book.close()
    with runtime.context():
        db=get_db();assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?',(reply,)).fetchone()['status']=='uncertain'


def test_filtered_system_download_includes_newly_saved_supplements_without_file_cache(runtime):
    from asgi import create_app
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');ident,_=call(db,aid);call(db,aid,key='other');db.commit()
    client=TestClient(create_app(runtime=runtime));token=login(client)
    assert reopen(client.get('/api/ui/call-requests/export').content).worksheets[1].max_row==3
    saved=client.post(f'/api/ui/call-requests/{ident}',data={'csrf_token':token,'status':'assigned',
        'assignee':'Sales One','broker_name':'Casey Agent','broker_company':'New Agency','property_address':'88 Updated Street',
        'suite':'201','area':'900 SF','rent_quote':'USD 2800 per month; extra fees to confirm'})
    assert saved.status_code==200
    book=reopen(client.get('/api/ui/call-requests/export?status=assigned&q=Updated').content)
    sheet=book.worksheets[0]
    assert sheet.max_row==2 and sheet['B2'].value=='Casey Agent' and sheet['E2'].value=='88 Updated Street'
    assert sheet['F2'].value=='201' and sheet['G2'].value=='900 SF'
    assert sheet['J2'].value=='Sales One' and sheet['I2'].value=='已分配'
    assert client.get('/api/ui/call-requests/export?format=pdf').status_code==400


def test_empty_export_has_both_complete_headers_and_no_fake_records(runtime):
    with runtime.context():book=reopen(export(get_db()))
    assert book.worksheets[0].max_row==book.worksheets[1].max_row==1
    assert book.worksheets[1].max_column==29
    assert not book.worksheets[0].tables and book.worksheets[0].auto_filter.ref=='A1:L1'


@pytest.mark.parametrize('text',['=HYPERLINK("https://sample.invalid","run")','+12345678901','@SUM(1,2)','\x00Bad\x0btext'])
def test_customer_and_manual_content_is_literal_excel_text_not_a_formula(runtime,text):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid');ident,_=call(db,aid)
        db.execute('UPDATE rental_call_requests SET request_text=? WHERE id=?',(text,ident))
        update(db,ident,'pending',details={'broker_name':'=1+1','property_address':'=9+1'})
        book=reopen(export(db));main,full=book.worksheets
        assert main['B2'].value=='=1+1' and main['B2'].data_type=='s'
        assert main['E2'].value=='=9+1' and main['E2'].data_type=='s'
        assert full['P2'].data_type=='s'
        assert not any(cell.data_type=='f' for sheet in book for row in sheet for cell in row)


def test_excel_export_contains_records_beyond_screen_limit(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'tenant@sample.invalid')
        for i in range(503):
            db.execute('''INSERT INTO rental_call_requests(account_id,message_id,thread_key,recipient,phone_numbers_json,request_text)
                VALUES(?,?,?,'agent@sample.invalid','[]','Please call')''',(aid,f'm{i}',f't{i}'))
        book=reopen(export(db))
        assert book.worksheets[0].max_row==book.worksheets[1].max_row==504
