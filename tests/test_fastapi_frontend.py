"""FastAPI/Vue JSON contracts over the existing business layer, no real IO."""
import json
import socket
from io import BytesIO
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from asgi import create_app
from email_system.db import get_db


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import sys
    original = socket.socket.connect
    def blocked(*args, **kwargs):
        frame = sys._getframe(1)
        while frame:
            # Windows implements socketpair with a loopback connection in socket.py.
            if frame.f_globals.get('__name__') == 'socket' and frame.f_code.co_name in {
                'socketpair', '_socketpair', '_fallback_socketpair',
            }:
                return original(*args, **kwargs)
            frame = frame.f_back
        raise AssertionError('No real SMTP/IMAP/model/Redis connections')
    monkeypatch.setattr(socket.socket, 'connect', blocked)


@pytest.fixture
def app(tmp_path):
    app = create_app({'TESTING': True, 'DATABASE_URL': '', 'DATABASE': str(tmp_path/'asgi.sqlite3'),
                       'SESSION_COOKIE_SECURE': False, 'INTEGRATION_API_KEY': 'test-key',
                       'RENTFLOW_MANAGES_MAIL': True})
    with app.state.business_app.context():
        db=get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('demo','demo@example.com','smtp.example.com',587,'starttls','demo@example.com','unused')")
        db.commit()
    return app


def login(client):
    payload=client.get('/api/ui/setup').json()
    r=client.post('/api/ui/setup', data={'password':'test-password','confirm':'test-password','csrf_token':payload['csrf_token']})
    assert r.json()['redirect']=='/login'
    token=client.get('/api/ui/login').json()['csrf_token']
    assert client.post('/api/ui/login', data={'password':'test-password','csrf_token':token}).json()['redirect']=='/'
    return client.get('/api/ui/').json()['csrf_token']


@pytest.mark.parametrize('path,page', [('/', 'dashboard'),('/accounts','accounts'),('/accounts/new','account_form'),
    ('/accounts/import','account_import'),('/quick-send','quick_send'),('/jobs','jobs'),
    ('/auto-reply/logs','auto_reply_logs'),('/knowledge','knowledge'),('/reply-knowledge','reply_knowledge'),
    ('/inbox','inbox'),('/inbox/sent','inbox_sent'),('/inbox/follow-up','follow_up'),('/backups','backups')])
def test_pages_use_json_without_rendering_jinja(app, path, page, monkeypatch):
    client=TestClient(app);login(client)
    assert not hasattr(app.state.runtime, 'wsgi_app')
    r=client.get('/api/ui'+path)
    assert r.status_code==200, r.text
    assert r.json()['page']==page and r.json()['authenticated'] is True
    assert r.headers['cache-control']=='no-store'
    assert 'mail_worker' not in app.state.business_app.extensions


def test_sessions_csrf_credentials_and_login_isolation(app):
    client=TestClient(app);csrf=login(client)
    engine=app.state.business_app
    with engine.context():
        db=get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','sender@example.com','smtp.example.com',587,'starttls','sender@example.com','DO-NOT-LEAK')")
        db.commit()
    assert 'DO-NOT-LEAK' not in client.get('/api/ui/accounts').text
    assert client.post('/api/ui/auto-reply/toggle',data={'enabled':'1'}).status_code==400
    other=TestClient(app)
    assert other.get('/api/ui/accounts').json()['redirect']=='/login'
    assert client.post('/api/ui/auto-reply/toggle',data={'enabled':'0','csrf_token':csrf}).status_code==200
    assert client.get('/api/ui/').json()['data']['auto_reply_enabled'] is False


def test_json_qa_crud_and_upload_keep_business_rules(app):
    client=TestClient(app);csrf=login(client)
    r=client.post('/api/ui/reply-knowledge',data={'csrf_token':csrf,'action':'save','title':'公司资料',
        'question':'company information','answer':'We are a new company.','enabled':'1'})
    assert r.json()['redirect']=='/reply-knowledge'
    row=client.get('/api/ui/reply-knowledge').json()['data']['rows'][0]
    assert row['title']=='公司资料'
    client.post('/api/ui/reply-knowledge',data={'csrf_token':csrf,'action':'delete','id':row['id']})
    assert client.get('/api/ui/reply-knowledge').json()['data']['total']==0
    records={'records':[{'emails':['agent@example.com'],'address':'10 Main St'}],'mode':'append'}
    r=client.post('/api/integrations/knowledge/import',headers={'X-API-Key':'test-key','Idempotency-Key':'asgi-import'},json=records)
    assert r.status_code in (200,201),r.text
    again=client.post('/api/integrations/knowledge/import',headers={'X-API-Key':'test-key','Idempotency-Key':'asgi-import'},json=records)
    assert r.json()==again.json()
    assert client.get('/api/integrations/knowledge/export').status_code==401


def test_multipart_upload_through_fastapi(app):
    client=TestClient(app);csrf=login(client)
    r=client.post('/api/ui/reply-knowledge',data={'action':'import','csrf_token':csrf},
        files={'file':('qa.json',BytesIO(json.dumps([{'title':'租赁','question':'rent','answer':'below USD 5000'}]).encode()),'application/json')})
    assert r.status_code==200,r.text
    assert client.get('/api/ui/reply-knowledge').json()['data']['total']==1


def test_static_vue_and_legacy_remain_available(app):
    client=TestClient(app)
    r=client.get('/accounts')
    assert r.status_code==200 and '<div id="app">' in r.text
    assert client.get('/legacy/login').status_code==404


def test_response_file_stream_survives_native_api(app):
    client=TestClient(app);login(client)
    from pathlib import Path
    directory=Path(app.state.runtime.instance_path)/'backups'
    directory.mkdir(exist_ok=True)
    payload=b'{"records":[]}'
    (directory/'knowledge-native-download.json').write_bytes(payload)
    r=client.get('/api/ui/backups/knowledge-native-download.json/download')
    assert r.content==payload
    assert 'knowledge-native-download.json' in r.headers['content-disposition']


def test_vue_campaign_only_enqueues_and_replay_does_not_duplicate(app, monkeypatch):
    client=TestClient(app);csrf=login(client)
    smtp=Mock(side_effect=AssertionError('Must not deliver from HTTP'))
    monkeypatch.setattr('email_system.worker.send_job',smtp)
    with app.state.business_app.context():
        db=get_db()
        db.execute("INSERT INTO knowledge_records(code,address,price) VALUES('SPA-TEST','10 Main St, CA','USD 4200/month')")
        row=db.execute("SELECT id FROM knowledge_records WHERE code='SPA-TEST'").fetchone()
        db.execute("INSERT INTO knowledge_emails(record_id,email) VALUES(?,'agent-spa@example.com')",(row['id'],))
        db.commit()
    payload=client.get('/api/ui/quick-send').json()['data']
    data={'csrf_token':csrf,'campaign_token':payload['campaign_token'],'account_id':'0',
          'start_email':'agent-spa@example.com','end_email':'agent-spa@example.com',
          'selected_emails':'agent-spa@example.com'}
    assert client.post('/api/ui/quick-send',data=data).status_code==200
    with app.state.business_app.context():
        first=get_db().execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]
    assert first==1
    client.post('/api/ui/quick-send',data=data)
    with app.state.business_app.context():
        assert get_db().execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==first
    smtp.assert_not_called()


def test_demo_factory_uses_temporary_data_and_fake_inbox(monkeypatch):
    from email_system import routes
    from tools.run_separated_demo import create_demo, external_network_forbidden
    monkeypatch.setattr(routes,'read_inbox',routes.read_inbox)
    monkeypatch.setattr(routes,'summarize_message',routes.summarize_message)
    demo=create_demo()
    client=TestClient(demo)
    token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'password':'demo-test-password','csrf_token':token})
    accounts=client.get('/api/ui/accounts').json()
    assert accounts['demo'] is True
    assert accounts['data']['accounts'][0]['email_address']=='demo@example.com'
    inbox=client.get('/api/ui/inbox?account_id=1&uid=1&validity=1').json()
    assert 'USD 4200' in inbox['data']['detail']['body']
    with pytest.raises(RuntimeError,match='模拟模式禁止'):
        external_network_forbidden('socket.connect',(Mock(family=socket.AF_INET),('smtp.example.com',465)))


def test_manual_compose_is_removed_without_creating_tasks(app):
    client=TestClient(app);csrf=login(client)
    assert client.get('/api/ui/compose').status_code==404
    assert client.post('/api/ui/compose',data={'csrf_token':csrf,'recipients':'agent@example.com'}).status_code in (404,405)
    with app.state.runtime.context():
        assert get_db().execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0


def test_follow_up_contact_rows_and_grouped_details(app):
    from email_system.knowledge import replace_knowledge
    client = TestClient(app)
    login(client)
    with app.state.runtime.context():
        db = get_db()
        replace_knowledge(db, [{'address': '10 Main St', 'emails': ['known@example.com']}])
        for validity, uid, sender, text in [(7, 1, 'known@example.com', '第一封的问题'),
                                           (7, 2, 'known@example.com', '第二封的问题'),
                                           (8, 1, 'known@example.com', '新邮箱周期的问题'),
                                           (7, 3, 'unknown@example.com', '不应显示')]:
            item = {'sender': sender, 'subject': text, 'date': '2026-12-22 10:00:00',
                    'status': 'ready', 'uid': 999, 'validity': 999,
                    'questions': [{'text': text}], 'materials': [], 'information': []}
            db.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(1,?,?,?)',
                       (validity, uid, json.dumps(item)))
        db.commit()
    listing = client.get('/api/ui/inbox/follow-up').json()['data']
    assert listing['result_count'] == 1
    assert listing['contacts'][0]['reply_count'] == 3
    assert {(r['validity'], r['uid']) for r in listing['contacts'][0]['replies']} == {(7,1),(7,2),(8,1)}
    detail = client.get('/api/ui/inbox/follow-up/1/known@example.com')
    assert detail.status_code == 200
    assert detail.json()['page'] == 'follow_up_detail'
    data = detail.json()['data']
    assert {q['text'] for q in data['contact']['questions']} == {'第一封的问题','第二封的问题','新邮箱周期的问题'}
    assert data['rental_progress_cases'] == []
    assert data['rental_progress'] is None
    assert data['rental_progress_events'] == []
    assert client.get('/api/ui/inbox/follow-up/1/unknown@example.com').status_code == 404
    assert client.get('/api/ui/inbox/follow-up/2/known@example.com').status_code == 404
    assert client.get('/api/ui/inbox/follow-up?q=known@').json()['data']['result_count'] == 1
    assert TestClient(app).get('/api/ui/inbox/follow-up/1/known@example.com').json()['redirect'] == '/login'


def test_follow_up_progress_reads_only_the_selected_contact_conversation(app):
    from email_system.knowledge import replace_knowledge

    client = TestClient(app)
    login(client)
    with app.state.runtime.context():
        db = get_db()
        replace_knowledge(db, [{'address': '10 Main St', 'emails': ['known@example.com', 'other@example.com']}])
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                      VALUES('second','second@example.com','smtp.example.com',587,'starttls','second@example.com','unused')""")
        for account_id, uid, peer in [(1, 1, 'known@example.com'), (1, 2, 'other@example.com'), (2, 1, 'known@example.com')]:
            db.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(?,7,?,?)',
                       (account_id, uid, json.dumps({'sender': peer, 'status': 'ready', 'information': []})))
        db.commit()

    def submit(key, property_id, account_id, recipient, evidence, version=1):
        result = client.post('/api/v1/integrations/rentflow/progress/turns', headers={'X-API-Key': 'test-key'}, json={
            'conversation_key': key, 'message_key': f'm-{version}', 'turn_version': version,
            'case_id': 'shared-case-id', 'property_id': property_id, 'account_id': account_id,
            'recipient': recipient, 'statuses': {'quote': 'completed', 'rental': 'completed', 'bills': 'in_progress'},
            'facts': {'quote': 3200, 'quote_currency': 'USD', 'rental': True},
            'updates': [{'item': 'bills', 'status': 'in_progress', 'evidence': evidence}],
            'artifact_hints': [
                {'artifact_type': 'utility_bill', 'status': 'received', 'branch': 'direct', 'file_name': f'{property_id}.pdf'},
                {'artifact_type': 'internet_bill', 'status': 'in_progress', 'branch': 'tip_agreed', 'tip_amount': 50},
                {'artifact_type': 'garbage_bill', 'status': 'blocked', 'branch': 'refused_even_with_tip'},
            ],
        })
        assert result.status_code == 200, result.text

    detail_url = '/api/ui/inbox/follow-up/1/known@example.com'
    first_key = 'mail:1:<first@example.com>'
    second_key = 'case:second'
    submit(first_key, 'P-1', 1, 'KNOWN@example.com', 'First property evidence')
    one = client.get(detail_url).json()['data']
    assert one['rental_progress']['progress']['conversation_key'] == first_key
    assert [stage['stage'] for stage in one['rental_progress']['stages']] == [
        'quote', 'rental_guarantee', 'bills', 'video', 'door_sign', 'payment', 'receipt',
    ]
    assert one['rental_progress']['progress']['facts']['quote'] == 3200
    artifacts = {a['artifact_type']: a for a in one['rental_progress']['artifacts']}
    assert artifacts['utility_bill']['status'] == 'received' and artifacts['utility_bill']['verified'] == 0
    assert artifacts['internet_bill']['branch'] == 'tip_agreed' and artifacts['internet_bill']['status'] != 'received'
    assert artifacts['garbage_bill']['status'] == 'blocked'
    assert [e['evidence'] for e in one['rental_progress_events']] == ['First property evidence']

    submit(second_key, 'P-2', 1, 'known@example.com', 'Second property evidence')
    submit('case:other-account', 'P-3', 2, 'known@example.com', 'Other mailbox evidence')
    submit('case:other-contact', 'P-4', 1, 'other@example.com', 'Other contact evidence')
    many = client.get(detail_url).json()['data']
    assert {c['property_id'] for c in many['rental_progress_cases']} == {'P-1', 'P-2'}
    assert many['rental_progress'] is None and many['rental_progress_events'] == []
    for key, expected in [(first_key, 'P-1'), (second_key, 'P-2')]:
        response = client.get(detail_url, params={'conversation_key': key})
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        selected = response.json()['data']
        assert selected['rental_progress']['progress']['property_id'] == expected
        assert selected['rental_progress']['artifacts'][0]['file_name'] == f'{expected}.pdf'
        assert {e['conversation_key'] for e in selected['rental_progress_events']} == {key}
    for key in ['case:other-account', 'case:other-contact', 'case:missing']:
        assert client.get(detail_url, params={'conversation_key': key}).status_code == 404

    submit(second_key, 'P-2', 1, 'known@example.com', 'Updated evidence', version=2)
    refreshed = client.get(detail_url, params={'conversation_key': second_key}).json()['data']
    assert refreshed['rental_progress']['progress']['state_version'] == 2
    assert refreshed['rental_progress_events'][-1]['evidence'] == 'Updated evidence'


def test_auto_projected_progress_reaches_follow_up_board(app, monkeypatch):
    from email_system.knowledge import replace_knowledge
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
    from email_system.rentflow_agent.service import run_turn

    client = TestClient(app)
    login(client)
    app.state.runtime.config.update({'LLM_API_KEY': 'simulation', 'LLM_BASE_URL': 'https://llm.example/v1',
                                     'LLM_MODEL': 'mock'})
    monkeypatch.setattr(OpenAICompatibleClient, 'complete', Mock(return_value={
        'reply': 'Hello,\n\nThank you for confirming. Is the space still available?',
        'action': 'ask', 'audience': 'customer',
        'updates': [{'item': 'quote', 'value': 3200, 'status': 'completed',
                     'evidence': 'USD 3200 per month', 'correction': False}],
        'confidence': 1, 'reason': 'simulation',
    }))
    with app.state.runtime.context():
        db = get_db()
        replace_knowledge(db, [{'address': '10 Main St', 'emails': ['known@example.com']}])
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status) "
                   "VALUES(1,'ui-1','thread-ui','known@example.com','received')")
        item = {'sender': 'known@example.com', 'subject': 'Rent question', 'date': '2026-12-24 10:00:00',
                'status': 'ready', 'uid': 1, 'validity': 7,
                'questions': [{'text': 'How much is the rent?'}], 'materials': [], 'information': []}
        db.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) '
                   'VALUES(1,7,1,?)', (json.dumps(item),))
        db.commit()
        run_turn(app.state.business_app, db, 'mail:1:thread-ui', 'ui-1', 'P-UI',
                 'The rent is USD 3200 per month.', [])
    data = client.get('/api/ui/inbox/follow-up/1/known@example.com').json()['data']
    assert data['rental_progress_cases'][0]['conversation_key'] == 'mail:1:thread-ui'
    progress = data['rental_progress']['progress']
    assert progress['current_stage'] == 'rental_guarantee'
    assert progress['statuses']['quote'] == 'completed'
    assert progress['facts']['quote'] == 3200
    assert data['rental_progress_events'][0]['evidence'] == 'USD 3200 per month'
    assert {stage['stage']: stage['status'] for stage in data['rental_progress']['stages']}['quote'] == 'completed'


@pytest.mark.parametrize('path,key', [('/jobs','jobs'),('/auto-reply/logs','logs'),
    ('/inbox/follow-up','contacts'),('/knowledge','records'),('/reply-knowledge','rows'),('/accounts','accounts')])
def test_management_lists_have_50_rows_and_clamp_page_numbers(app, path, key):
    client=TestClient(app)
    login(client)
    with app.state.runtime.context():
        db=get_db()
        db.execute('DELETE FROM knowledge_emails')
        db.execute('DELETE FROM knowledge_records')
        for i in range(101):
            if i:
                db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,'smtp.example.com',587,'starttls',?,'unused')", (f'sender{i}',f'sender{i}@example.com',f'sender{i}@example.com'))
            record=db.execute('INSERT INTO knowledge_records(address) VALUES(?) RETURNING id',(f'{i} Main St',)).fetchone()['id']
            peer=f'client{i}@example.com'
            db.execute('INSERT INTO knowledge_emails(record_id,email) VALUES(?,?)',(record,peer))
            db.execute("INSERT INTO reply_knowledge(title,answer) VALUES(?,'reference')",(f'qa{i}',))
            db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(1,?,?,'mock','2026-12-22 00:00:00','sent')",(peer,f'subject{i}'))
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status) VALUES(1,?,?,?,'ignored')",(f'mock{i}',peer,f'subject{i}'))
            item={'sender':peer,'subject':f'subject{i}','status':'ready','date':'2026-12-22 10:00:00','questions':[],'materials':[],'information':[]}
            db.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(1,7,?,?)',(i+1,json.dumps(item)))
        db.commit()
    collected=[]
    for number, expected in [(1,50),(2,50),(3,1)]:
        response=client.get(f'/api/ui{path}?page={number}')
        assert response.status_code==200,response.text
        data=response.json()['data']
        assert data['page']==number and (data.get('pages') or data.get('page_count'))==3
        assert len(data[key])==expected
        collected.extend((r.get('id') or r.get('peer')) for r in data[key])
    assert len(set(collected))==101
    for value,expected in [('999',3),('-5',1),('bad',1)]:
        assert client.get(f'/api/ui{path}?page={value}').json()['data']['page']==expected
    if path=='/inbox/follow-up':
        filtered=client.get('/api/ui/inbox/follow-up?q=client100@&page=99').json()['data']
        assert filtered['page']==1 and len(filtered['contacts'])==1 and filtered['result_count']==1
    if path=='/accounts':
        data=client.get('/api/ui/accounts?page=2&audit_page=3').json()['data']
        assert data['page']==2 and len(data['accounts'])==50 and data['audit_page']==3
        assert len(data['audit'])==1 and data['audit_total']==101
