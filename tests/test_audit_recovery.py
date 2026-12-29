"""Cross-boundary acceptance for mail recovery, disclosure and query completeness."""
import json
from datetime import datetime,timedelta,timezone
from email.message import EmailMessage
from unittest.mock import Mock
import pytest
from test_rental_autonomy import auto_app
from test_autonomous_consolidation import execution_case
from email_system.db import get_db


@pytest.mark.parametrize('headers,sanitized,expected',[
    (['mx.example.com; dmarc=pass header.from=owner.example.com'],True,'verified'),
    (['mx.example.com; dmarc=fail header.from=owner.example.com'],True,'unverified'),
    (['mx.example.com; dmarc=pass header.from=other.example.com'],True,'unverified'),
    (['evil.example.com; dmarc=pass header.from=owner.example.com'],True,'unknown'),
    (['mx.example.com; dmarc=fail header.from=owner.example.com','mx.example.com; dmarc=pass header.from=owner.example.com'],True,'unverified'),
    (['mx.example.com; dmarc=pass header.from=owner.example.com'],False,'unknown'),
])
def test_only_sanitized_first_trusted_auth_result_can_authorize_disclosure(headers,sanitized,expected):
    from email_system.mail_auth import assess
    msg=EmailMessage();msg['From']='Owner <owner@owner.example.com>'
    for value in headers:msg['Authentication-Results']=value
    assert assess({'MAIL_TRUSTED_AUTH_SERVERS':'mx.example.com','MAIL_AUTH_HEADER_SANITIZED':sanitized},msg)[0]==expected


def test_unknown_auth_blocks_company_documents_without_changing_delivery(auto_app):
    from email_system.mail_auth import require_verified,SenderAuthenticationPending
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);db.commit()
        with pytest.raises(SenderAuthenticationPending):require_verified(runtime,db,case['account_id'],case['thread_key'],case['last_message_key'])


def test_trusted_delivery_evidence_recovers_one_job_once(auto_app):
    from email_system.delivery_recovery import receive
    runtime=auto_app.state.runtime;runtime.config.update(RENTAL_OPERATING_MODE='live',MAIL_DELIVERY_RECEIPT_PROVIDER='test-log')
    with runtime.context():
        db=get_db();job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id,delivery_stage,error_message) VALUES(1,'agent@example.com','Synthetic','Body',CURRENT_TIMESTAMP,'failed','<audit@simulation.test>','unknown','投递结果待确认') RETURNING id").fetchone()['id']
        data={'account_id':1,'outbound_id':'<audit@simulation.test>','provider':'test-log','external_id':'log1','result':'accepted','evidence':'synthetic SMTP log: final 250'}
        assert not receive(runtime,db,data)['duplicate']
        assert receive(runtime,db,data)['duplicate']
        assert db.execute('SELECT status FROM mail_jobs WHERE id=?',(job,)).fetchone()['status']=='sent'
        assert db.execute('SELECT COUNT(*) n FROM auto_reply_threads WHERE thread_key=?',(data['outbound_id'],)).fetchone()['n']==1
        with pytest.raises(ValueError):receive(runtime,db,{**data,'result':'not_submitted'})
        db.commit()


def test_unconfigured_delivery_provider_cannot_release_unknown_job(auto_app):
    from email_system.delivery_recovery import receive
    runtime=auto_app.state.runtime;runtime.config['RENTAL_OPERATING_MODE']='live'
    with runtime.context():
        with pytest.raises(ValueError):receive(runtime,get_db(),{'account_id':1,'outbound_id':'<a@b.test>','provider':'fake','external_id':'1','result':'not_submitted','evidence':'not found in Sent'})


def test_pre_submission_process_crash_is_retried_without_handoff(auto_app,monkeypatch):
    from email_system import auto_reply,local_simulation as simulation
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(case['account_id'],)).fetchone()
        message=db.execute('SELECT * FROM auto_reply_messages WHERE account_id=? AND thread_key=? ORDER BY id DESC LIMIT 1',(case['account_id'],case['thread_key'])).fetchone()
        db.execute("UPDATE auto_reply_messages SET status='processing',delivery_stage='preparing',received_at='2000-01-01 00:00:00' WHERE id=?",(message['id'],))
        db.execute("UPDATE auto_reply_threads SET state='processing',pending_id=? WHERE account_id=? AND thread_key=?",(message['message_id'],case['account_id'],case['thread_key']));db.commit()
        handler=Mock(return_value=1);monkeypatch.setattr(auto_reply,'_handle_message',handler)
        assert auto_reply._retry_due_messages(runtime,account)==1
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?',(message['id'],)).fetchone()['status']=='retrying'
        assert db.execute('SELECT state FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(case['account_id'],case['thread_key'])).fetchone()['state']=='processing'


@pytest.mark.parametrize('reset',[False,True])
def test_initial_and_reset_cursor_recovers_read_linked_mail_only(auto_app,monkeypatch,reset):
    from email_system import auto_reply
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=?',(case['account_id'],)).fetchone());db.commit()
        thread=db.execute('SELECT expected_id FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(case['account_id'],case['thread_key'])).fetchone()
        if reset:
            db.execute('INSERT INTO settings(key,value) VALUES(?,?)',(f'imap_cursor:{account["id"]}:{auto_reply._imap_host(runtime,account)}','4:500'));db.commit()
        raw=[]
        for i,linked in enumerate((True,False)):
            msg=EmailMessage();msg['From']=case['recipient'];msg['To']=account['email_address'];msg['Message-ID']=f'<read-{i}@simulation.test>'
            if linked:msg['In-Reply-To']=thread['expected_id']
            msg.set_content('Read already in another client');raw.append(msg.as_bytes())
        client=Mock();client.select.return_value=('OK',[b'2']);client.response.side_effect=[('UIDVALIDITY',[b'5']),('UIDNEXT',[b'12'])]
        client.uid.side_effect=[('OK',[b'10 11']),('OK',[(b'BODY[]',raw[0])]),('OK',[(b'BODY[]',raw[1])])]
        monkeypatch.setattr(auto_reply,'open_imap_connection',lambda *a:client)
        monkeypatch.setattr(auto_reply,'decrypt_secret',lambda *a:'synthetic')
        handler=Mock(return_value=1);monkeypatch.setattr(auto_reply,'_handle_message',handler)
        assert auto_reply.poll_account(runtime,account)==1
        assert handler.call_count==1 and handler.call_args.args[3]=='<read-0@simulation.test>'
        assert client.uid.call_args_list[0].args[2]=='SINCE'
        assert '<0.' in client.uid.call_args_list[1].args[2]


def test_promises_follow_up_once_and_settle_on_matched_material(auto_app):
    from email_system.rental_workflow import task,tick
    from email_system.rental_promises import settle
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        task(db,'audit-due','promise',root=case['root_key'],case=case['id'],account=case['account_id'],recipient=case['recipient'],thread=case['thread_key'],due=datetime(2000,1,1,tzinfo=timezone.utc),payload={'field':'independent_water_bill','source_message_key':'older'})
        db.commit()
    runtime.config.update(RENTAL_OPERATING_MODE='live',RENTAL_FOLLOWUP_ENABLED=True)
    tick(runtime);tick(runtime)
    with runtime.context():
        db=get_db();promise=db.execute("SELECT * FROM rental_tasks WHERE task_key='audit-due'").fetchone()
        assert promise['status']=='following_up'
        assert db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE task_key=?",('promise-followup:'+str(promise['id']),)).fetchone()['n']==1
        child=json.loads(case['state_json'])
        db.execute("INSERT INTO rental_materials(case_id,material_type,status,filename) VALUES(?,'water_bill','content_matched','synthetic.pdf')",(case['id'],))
        settle(db,case,child,'new-bill')
        assert db.execute('SELECT status FROM rental_tasks WHERE id=?',(promise['id'],)).fetchone()['status']=='done'
        assert db.execute('SELECT status FROM rental_tasks WHERE task_key=?',('promise-followup:'+str(promise['id']),)).fetchone()['status']=='superseded'


def test_workboard_queries_beyond_first_thousand_without_blob_payload(auto_app):
    from email_system.rental_workflow import workboard
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        for i in range(1001):
            db.execute('INSERT INTO rental_application_cases(conversation_key,account_id,recipient,property_id,status,state_json,plan_json,version,last_message_key) VALUES(?,?,?,?,?,?,?,?,?)',
                       ('audit-'+str(i),case['account_id'],'audit'+str(i)+'@simulation.test','Suite '+str(i),'collecting',case['state_json'],case['plan_json'],1,'audit'))
        data=workboard(db,query='audit0@simulation.test')
        assert data['pagination']['cases']['total']==1 and data['cases'][0]['recipient']=='audit0@simulation.test'
        second=workboard(db,pages={'cases':2})
        assert len(second['cases'])==50 and second['pagination']['cases']['total']>=1001
        assert not ({c['id'] for c in second['cases']}&{c['id'] for c in workboard(db)['cases']})


def test_old_reply_lease_cannot_finalize_or_send_over_new_claim(auto_app,monkeypatch):
    from email_system import auto_reply,local_simulation as simulation
    runtime=auto_app.state.runtime;original=auto_reply._rentflow_reply
    def superseded(*args,**kwargs):
        result=original(*args,**kwargs);db=get_db()
        db.execute("UPDATE send_limits SET owner='new-claim'")
        db.execute("UPDATE auto_reply_messages SET status='retrying',error_message='new claim owns this row' WHERE status='processing'");db.commit()
        return result
    monkeypatch.setattr(auto_reply,'_rentflow_reply',superseded)
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Lease fence')
        simulation.deliver(db,runtime,ident,'qualification','first')
        data=simulation.snapshot(db,runtime,ident)
        assert not data['outbox'] and data['messages'][-1]['status']=='retrying'
        assert data['messages'][-1]['error_message']=='new claim owns this row'


def test_old_job_claim_cannot_submit_after_reclaimed_preparation(auto_app,monkeypatch):
    from email_system import worker
    runtime=auto_app.state.runtime;runtime.config.update(RENTAL_OPERATING_MODE='live',MAIL_WORK_HOURS_ENABLED=False)
    with runtime.context():
        db=get_db();db.execute("UPDATE mail_jobs SET status='cancelled'")
        job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at) VALUES(1,'agent@example.com','Synthetic','Body','2000-01-01 00:00:00') RETURNING id").fetchone()['id'];db.commit()
    def superseded(*args):
        db=get_db();db.execute("UPDATE mail_jobs SET started_at='2099-01-01 00:00:00' WHERE id=?",(job,));db.commit()
        return 'Synthetic','No stale send'
    sent=Mock();monkeypatch.setattr(worker,'opening_for_mail',superseded);monkeypatch.setattr(worker,'send_job',sent)
    assert worker.process_one(runtime)
    assert not sent.called
    with runtime.context():
        row=get_db().execute('SELECT status,started_at FROM mail_jobs WHERE id=?',(job,)).fetchone()
        assert row['status']=='sending' and row['started_at']=='2099-01-01 00:00:00'


def test_bootstrap_watermark_still_filters_history_after_first_page(auto_app,monkeypatch):
    from email_system import auto_reply
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=?',(case['account_id'],)).fetchone())
        parent=db.execute('SELECT expected_id FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(case['account_id'],case['thread_key'])).fetchone()['expected_id']
        client=Mock();client.select.return_value=('OK',[b'101'])
        client.response.side_effect=[('UIDVALIDITY',[b'9']),('UIDNEXT',[b'102'])]*2
        searches=[]
        def uid(command,*args):
            if command=='SEARCH':
                searches.append(args)
                return 'OK',[b' '.join(str(i).encode() for i in range(1,102)) if len(searches)==1 else b'101']
            number=int(args[0]);msg=EmailMessage();msg['From']=case['recipient'];msg['Message-ID']=f'<old-{number}@simulation.test>'
            if number==1:msg['In-Reply-To']=parent
            msg.set_content('Historical mail with no active reference' if number>1 else 'Linked historical reply')
            return 'OK',[(b'BODY[]',msg.as_bytes())]
        client.uid.side_effect=uid
        monkeypatch.setattr(auto_reply,'open_imap_connection',lambda *a:client);monkeypatch.setattr(auto_reply,'decrypt_secret',lambda *a:'synthetic')
        handler=Mock(return_value=1);monkeypatch.setattr(auto_reply,'_handle_message',handler)
        assert auto_reply.poll_account(runtime,account)==1
        assert auto_reply.poll_account(runtime,account)==0
        assert handler.call_count==1


def test_oversized_mail_is_quarantined_and_does_not_block_cursor(auto_app,monkeypatch):
    from email_system import auto_reply
    runtime=auto_app.state.runtime;runtime.config['MAIL_MAX_RAW_BYTES']=1024
    with runtime.context():
        db=get_db();account=dict(db.execute('SELECT * FROM mail_accounts ORDER BY id LIMIT 1').fetchone())
        client=Mock();client.select.return_value=('OK',[b'1']);client.response.side_effect=[('UIDVALIDITY',[b'5']),('UIDNEXT',[b'2'])]
        client.uid.side_effect=[('OK',[b'1']),('OK',[(b'BODY[]',b'x'*1025)])]
        monkeypatch.setattr(auto_reply,'open_imap_connection',lambda *a:client);monkeypatch.setattr(auto_reply,'decrypt_secret',lambda *a:'synthetic')
        handler=Mock();monkeypatch.setattr(auto_reply,'_handle_message',handler)
        assert auto_reply.poll_account(runtime,account)==0 and not handler.called
        assert db.execute("SELECT COUNT(*) n FROM settings WHERE key LIKE 'mail_ingest_issue:%'").fetchone()['n']==1
        cursor=db.execute('SELECT value FROM settings WHERE key=?',(f'imap_cursor:{account["id"]}:{auto_reply._imap_host(runtime,account)}',)).fetchone()['value']
        assert cursor=='5:2'


def test_empty_cc_bcc_never_hide_a_stopped_recipient_from_strict_parser(auto_app,monkeypatch):
    import email.utils
    from email_system.rental_contacts import suppress
    from email_system.rental_dispatch import guard_send,SuppressedRentalContact
    original=email.utils.getaddresses
    def strict(groups):
        assert all(value and value.strip() for value in groups),'Empty fields can invalidate the whole address list on Python 3.12'
        return original(groups)
    monkeypatch.setattr(email.utils,'getaddresses',strict)
    with auto_app.state.runtime.context():
        db=get_db();suppress(db,'contact','blocked@example.com','stop')
        ident=db.execute("INSERT INTO mail_jobs(account_id,recipients,cc,bcc,subject,body,scheduled_at) VALUES(1,'Blocked <blocked@example.com>','','','s','b','2000-01-01') RETURNING id").fetchone()['id']
        with pytest.raises(SuppressedRentalContact):guard_send(db,db.execute('SELECT * FROM mail_jobs WHERE id=?',(ident,)).fetchone())
