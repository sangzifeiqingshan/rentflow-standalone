"""California day boundaries, exact drilldowns and non-mutating projections."""
from datetime import datetime, timezone
import json
from urllib.parse import urlparse, parse_qs

import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.overview_dashboard import dashboard, details, day_window, METRICS

NOW = datetime(2026, 12, 30, 18, tzinfo=timezone.utc)


@pytest.fixture
def board_db():
    app = create_app({'TESTING': True, 'RENTAL_AUTONOMOUS_ENABLED': True, 'RENTAL_WORKFLOW': 'application',
                      'OUTREACH_DAILY_LIMIT_ENABLED': True, 'OUTREACH_DAILY_TOTAL': 2400, 'OUTREACH_DAILY_PER_ACCOUNT': 60})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','sender@sender.test','smtp.invalid',587,'starttls','test','DO-NOT-LEAK')")
        account = db.execute('SELECT id FROM mail_accounts').fetchone()['id']
        yield app, db, account


def job(db, account, status='queued', **kwargs):
    fields = dict(account_id=account, recipients='broker@broker.test', subject='literal_100% suite', body='body',
                  status=status, scheduled_at='2026-12-30 16:00:00', campaign_send=1,
                  created_at='2026-12-30 17:00:00')
    fields.update(kwargs)
    db.execute('INSERT INTO mail_jobs(' + ','.join(fields) + ') VALUES(' + ','.join('?' for _ in fields) + ')', tuple(fields.values()))


def mail(db, account, number, **kwargs):
    fields = dict(account_id=account, message_id=str(number), sender='broker@broker.test',
                  subject='Office available', status='retrying', question='One suite is available.',
                  received_at='2026-12-30 17:00:00')
    fields.update(kwargs)
    db.execute('INSERT INTO auto_reply_messages(' + ','.join(fields) + ') VALUES(' + ','.join('?' for _ in fields) + ')', tuple(fields.values()))


def case(db, account, key, **kwargs):
    fields = dict(conversation_key=key, account_id=account, recipient='broker@broker.test',
                  status='collecting', state_json='{}', plan_json='{}', version=1, last_message_key='m')
    fields.update(kwargs)
    db.execute('INSERT INTO rental_application_cases(' + ','.join(fields) + ') VALUES(' + ','.join('?' for _ in fields) + ')', tuple(fields.values()))


def test_california_calendar_days_include_dst_not_fixed_utc_offsets():
    assert day_window('2026-12-30') == ('2026-12-30', '2026-12-30 08:00:00', '2026-12-31 08:00:00')
    assert day_window('2026-03-08')[1:] == ('2026-03-08 08:00:00', '2026-03-09 07:00:00')
    assert day_window('2026-11-01')[1:] == ('2026-11-01 07:00:00', '2026-11-02 08:00:00')


def test_every_card_matches_its_exact_drilldown_without_side_effects(board_db):
    _, db, account = board_db
    for status, args in [('sent', {'sent_at':'2026-12-30 08:00:00'}), ('sent', {'sent_at':'2026-12-31 08:00:00'}),
                         ('queued', {}), ('queued', {'attempts':1}), ('failed', {'delivery_stage':'unknown','started_at':'2026-12-30 16:00:00'})]:
        job(db, account, status, **args)
    mail(db, account, 1)
    mail(db, account, 2, status='replied', replied_at='2026-12-30 18:00:00')
    mail(db, account, 3, sender='mailer-daemon@example.test', subject='Undelivered Mail Returned to Sender', status='ignored')
    mail(db, account, 4, status='uncertain')
    case(db, account, 'suite1')
    case(db, account, 'suite2', state_json=json.dumps({'automation':{'phase':'application_sent'}}))
    case(db, account, 'suite3', outcome='leased')
    db.execute("INSERT INTO rental_call_requests(account_id,message_id,thread_key,recipient,phone_numbers_json,request_text) VALUES(?,'call','thread','broker@broker.test','[]','Call me')", (account,))
    db.execute("INSERT INTO inbox_sync_state(account_id,error_message) VALUES(?,'sync unavailable')", (account,))
    db.execute("INSERT INTO auto_reply_poll_state(account_id,next_poll_at,last_error_at) VALUES(?,'2026-12-30 18:00:00','2026-12-30 17:00:00')", (account,))
    db.commit()
    statements=[]
    db.set_trace_callback(statements.append)
    data = dashboard(db, scheduled_enabled=True, auto_reply_enabled=True, now=NOW)
    values={c['key']:c['count'] for group in ('today','business','replies','issues') for c in data[group]}
    assert values['day_submitted']==1
    assert values['day_pending']==1 and values['day_retry']==1
    assert values['business_mail']==3 and values['negotiating']==1
    assert values['applications_open']==1 and values['leased_offices']==1
    assert values['sync_issues']==1 and values['delivery_unknown']==2
    for group in ('today','business','replies','issues'):
        for card in data[group]:
            selected=parse_qs(urlparse(card['href']).query).get('date',[None])[0]
            drill=details(db,card['key'],day=selected,now=NOW)
            if card['key']=='business_mail':
                # The card counts mails; the drilldown merges one contact into one row.
                assert drill['message_total']==card['count'] and drill['total']==1
            else:
                assert drill['total']==card['count']
    db.set_trace_callback(None)
    assert not any(s.lstrip().upper().startswith(('INSERT','UPDATE','DELETE','COMMIT','BEGIN','ALTER','CREATE')) for s in statements)
    assert 'DO-NOT-LEAK' not in json.dumps(data)
    assert all('body' not in r and 'evidence_json' not in r and 'resource_json' not in r for r in data['recent'])


def test_proactive_today_excludes_replies_future_and_cancelled_jobs(board_db):
    _, db, a=board_db
    job(db,a,'sent',sent_at='2026-12-30 07:59:59')
    job(db,a,'sent',sent_at='2026-12-30 08:00:00')
    job(db,a,'sent',sent_at='2026-12-30 09:00:00',external_thread_key='reply-thread')
    job(db,a,scheduled_at='2026-12-31 16:00:00')
    job(db,a,'cancelled')
    mail(db,a,1,status='replied',replied_at='2026-12-30 08:00:00')
    assert details(db,'day_submitted',now=NOW)['total']==1
    assert details(db,'day_pending',now=NOW)['total']==0
    assert details(db,'reply_today',now=NOW)['total']==1
    assert details(db,'day_submitted','literal_100%',now=NOW)['total']==1
    assert details(db,'day_submitted',"' OR 1=1 --",now=NOW)['total']==0
    assert details(db,'day_submitted','literal_100X',now=NOW)['total']==0


def test_dashboard_recent_and_business_mail_group_same_contact(board_db):
    _,db,a=board_db
    db.execute("INSERT INTO rental_contact_links(alias,canonical,source) VALUES('alias@cresa.com','rscott@cresa.com','operator')")
    for number,sender,subject,status,received_at in [
        (1,'rscott@cresa.com','First question','replied','2026-12-30 17:00:00'),
        (2,' RScott@Cresa.COM ','Second question','replied','2026-12-30 17:10:00'),
        (3,'rscott@cresa.com','Latest question','uncertain','2026-12-30 17:20:00'),
        (4,'other@cresa.com','Other contact','replied','2026-12-30 17:15:00'),
        (5,'alias@cresa.com','Alias follow-up','replied','2026-12-30 17:25:00'),
    ]:
        mail(db,a,number,sender=sender,subject=subject,status=status,received_at=received_at)
    db.commit()
    ids={r['subject']:r['id'] for r in db.execute('SELECT id,subject FROM auto_reply_messages')}
    data=dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,now=NOW)
    recent=data['recent']
    assert [r['subject'] for r in recent]==['Alias follow-up','Other contact']
    contact=recent[0]
    assert contact['id']==ids['Alias follow-up'] and contact['message_count']==4
    assert contact['message_ids']==[ids[s] for s in ('Alias follow-up','Latest question','Second question','First question')]
    assert [m['subject'] for m in contact['messages']]==['Alias follow-up','Latest question','Second question','First question']
    assert recent[1]['message_count']==1
    assert all('body' not in r and 'evidence_json' not in r for r in recent)
    detail=details(db,'business_mail',now=NOW)
    assert detail['total']==2 and detail['message_total']==5 and detail['unit']=='条'
    assert '按联系人合并' in detail['definition']
    assert any(c['key']=='message_count' and c['label']=='来信数' for c in detail['columns'])
    merged=next(r for r in detail['rows'] if r['group_key'].startswith('contact:'))
    assert merged['message_count']==4 and merged['id']==ids['Alias follow-up']
    found=details(db,'business_mail',query='First question',now=NOW)
    assert found['total']==1 and found['rows'][0]['message_count']==4
    # The card keeps counting mails; the drilldown counts merged contact records.
    cards={c['key']:c['count'] for c in data['business']}
    assert cards['business_mail']==5


def test_business_progress_excludes_bounces_pure_autoreplies_and_unconfirmed_leases(board_db):
    _,db,a=board_db
    mail(db,a,1,status='ignored',subject='Automatic reply: on vacation',error_message='系统邮箱或自动邮件')
    mail(db,a,2,status='ignored',evidence_json='{"stop_contact":true}')
    mail(db,a,3,status='replied')
    case(db,a,'ready',status='ready_for_application')
    case(db,a,'lost',outcome='lost')
    assert details(db,'business_mail',now=NOW)['total']==1
    assert details(db,'leased_offices',now=NOW)['total']==0
    assert details(db,'applications_open',now=NOW)['total']==0
    assert details(db,'negotiating',now=NOW)['total']==1


def test_running_state_honestly_reports_schedule_heartbeat_and_circuit_breaker(board_db):
    _,db,_=board_db
    data=dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,now=NOW)
    assert data['within_hours'] and not data['heartbeat_fresh']
    assert data['send_state']=='工作时段内，等待后台执行'
    db.execute("INSERT INTO settings(key,value) VALUES('dispatch_heartbeat','2026-12-30 17:59:30')")
    data=dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,now=NOW)
    assert data['heartbeat_fresh'] and data['send_state']=='工作时段内，调度活跃'
    assert dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,campaign={'status':'paused'},now=NOW)['send_state']=='异常自动暂停'
    data=dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,now=datetime(2027,1,2,20,tzinfo=timezone.utc))
    assert not data['within_hours'] and data['send_state']=='等待加州工作时段'
    assert data['next_window']=='01-04 08:00 PST'
    assert dashboard(db,scheduled_enabled=False,auto_reply_enabled=False,now=NOW)['reply_state']=='已暂停'


def test_paging_is_bounded_and_preserves_selected_day(board_db):
    _,db,a=board_db
    for n in range(53):job(db,a,'sent',sent_at='2026-12-30 12:00:00')
    data=details(db,'day_submitted',day='2026-12-30',page=2)
    assert data['total']==53 and len(data['rows'])==3 and data['date']=='2026-12-30'
    assert details(db,'day_submitted',day='2026-12-31')['total']==0
    with pytest.raises(ValueError):details(db,'unknown_metric')
    with pytest.raises(ValueError):details(db,'day_submitted',day='bad-date')


def test_unknown_reply_is_not_misreported_as_confirmed_failure(board_db):
    app,db,a=board_db
    mail(db,a,1,status='failed',delivery_stage='unknown')
    assert details(db,'delivery_unknown',now=NOW)['total']==1
    assert details(db,'reply_failed',now=NOW)['total']==0
    app.config['RENTAL_OPERATING_MODE']='local_review'
    data=dashboard(db,scheduled_enabled=True,auto_reply_enabled=True,now=NOW)
    assert data['send_state']==data['reply_state']=='本地模式，外发已禁用'


def test_new_dashboard_drilldowns_require_auth_and_return_selected_date(board_db):
    from asgi import create_app as create_asgi
    from fastapi.testclient import TestClient
    app,db,a=board_db
    job(db,a,'sent',sent_at='2026-12-30 12:00:00')
    db.commit()
    client=TestClient(create_asgi(runtime=app))
    assert client.get('/api/ui/overview/day_submitted').json()['redirect']=='/login'
    setup=client.get('/api/ui/setup').json()
    assert client.post('/api/ui/setup',data={'password':'isolated-test-password','confirm':'isolated-test-password','csrf_token':setup['csrf_token']}).json()['redirect']=='/login'
    token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'password':'isolated-test-password','csrf_token':token})
    for metric in METRICS:
        response=client.get('/api/ui/overview/'+metric+'?date=2026-12-30')
        assert response.status_code==200, response.text
        assert response.json()['data']['metric']==metric
        assert response.headers['cache-control']=='no-store'
        assert 'DO-NOT-LEAK' not in response.text
    data=client.get('/api/ui/overview/day_submitted?date=2026-12-30&q=literal_100%25&page=2').json()['data']
    assert data['total']==1 and data['date']=='2026-12-30'
    assert client.get('/api/ui/overview/day_submitted?date=invalid').status_code==404


def test_reply_drilldown_labels_received_time_as_california_and_keeps_stored_utc(board_db):
    _,db,a=board_db
    mail(db,a,1)
    data=details(db,'reply_waiting',now=NOW)
    columns={c['key']:c['label'] for c in data['columns']}
    assert columns['received_at']=='收件时间（加州时间）'
    assert columns['next_retry_at']=='继续处理时间（UTC）'
    assert data['rows'][0]['received_at']=='2026-12-30 17:00:00'
