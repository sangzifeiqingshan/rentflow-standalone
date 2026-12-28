"""Cross-path regressions for automation state and last-mile mail guards."""
import json
import pytest
from email_system.db import get_db
from email_system.rental_contacts import suppress
from email_system.rental_dispatch import guard_send, SuppressedRentalContact
from email_system.rental_extra_fees import update
from email_system.rental_materials import normalized
from email_system.rental_state import save_case_state
from test_rental_autonomy import auto_app
from test_autonomous_consolidation import execution_case


def test_fee_waiver_replaces_plural_and_legacy_aliases():
    old=update({},'Application fees are USD 75. Brokerage fees are USD 100.','one')
    assert len(old)==2
    assert update(old,'No application fee. Broker fee waived.','two')=={}
    assert update({'administration fees':{'authorized':False}},'Admin fee waived.','three')=={}


def test_address_spelling_preserves_suite_identity():
    assert normalized('120 Main Street, Suite 201')==normalized('120 Main St., #201')
    assert normalized('120 Main St., #201')!=normalized('120 Main St., #202')
    assert normalized('120 Main St.')!=normalized('120 Main St., #201')


@pytest.mark.parametrize('field',['recipients','cc','bcc'])
def test_suppression_covers_every_envelope_destination(auto_app,field):
    with auto_app.state.runtime.context():
        db=get_db()
        suppress(db,'contact','blocked@example.com','stop')
        values={'recipients':'other@example.com','cc':'','bcc':''}
        values[field]='Blocked Person <blocked@example.com>'
        ident=db.execute("INSERT INTO mail_jobs(account_id,recipients,cc,bcc,subject,body,scheduled_at) VALUES(1,?,?,?,'s','b','2000-01-01') RETURNING id",(values['recipients'],values['cc'],values['bcc'])).fetchone()['id']
        with pytest.raises(SuppressedRentalContact):
            guard_send(db,db.execute('SELECT * FROM mail_jobs WHERE id=?',(ident,)).fetchone())


def test_state_projection_updates_office_decision_and_rejects_stale_writer(auto_app):
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        state=json.loads(case['state_json']);decision=json.loads(case['plan_json'])
        state['automation']['next_action']='projection regression'
        decision['automation']=state['automation']
        save_case_state(db,case,state,decision)
        latest=json.loads(db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(case['root_key'],)).fetchone()['state_json'])
        assert latest['automation']['next_action']=='projection regression'
        office=case['conversation_key'].split('#office:',1)[1] if '#office:' in case['conversation_key'] else 'base'
        if office in latest.get('office_contexts',{}):
            assert latest['office_contexts'][office]['decision']['automation']['next_action']=='projection regression'
        db.execute("UPDATE rental_application_cases SET last_message_key='new-message' WHERE id=?",(case['id'],))
        with pytest.raises(ValueError):save_case_state(db,case,state,decision)


def test_paused_thread_blocks_already_queued_followup(auto_app):
    with auto_app.state.runtime.context():
        db=get_db();key='<queued@example.com>'
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,state) VALUES(1,?,'owner@example.com','paused')",(key,))
        ident=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,external_thread_key) VALUES(1,'owner@example.com','s','b','2000-01-01',?) RETURNING id",(key,)).fetchone()['id']
        with pytest.raises(SuppressedRentalContact):guard_send(db,db.execute('SELECT * FROM mail_jobs WHERE id=?',(ident,)).fetchone())


@pytest.mark.parametrize('reply,approved',[
    ('I confirm {email} is authorized. Code {token}',True),
    ('I do not authorize {email}. Code {token}',False),
    ('Can you confirm {email} is authorized? Code {token}',False),
    ('I confirm {email} is unauthorized. Code {token}',False),
    ('Confirm {email}, code WRONG',False)])
def test_natural_identity_confirmation_still_requires_code_and_positive_consent(auto_app,reply,approved):
    from test_autonomous_consolidation import seed_identity
    from email_system.rental_contacts import inspect_unknown,confirm_participant
    from email_system.rental_workflow import queue_task
    runtime=auto_app.state.runtime;runtime.config['AUTO_REPLY_ENABLED']=True
    with runtime.context():
        db=get_db();key,mail=seed_identity(db)
        inspect_unknown(db,1,'assistant@example.com',mail,mail.as_bytes(),mail['Message-ID'])
        candidate=db.execute('SELECT * FROM rental_contact_candidates').fetchone()
        token=db.execute('SELECT token FROM rental_contact_challenges WHERE candidate_id=?',(candidate['id'],)).fetchone()['token']
        task=db.execute('SELECT * FROM rental_tasks WHERE task_key=?',('participant:'+str(candidate['id']),)).fetchone()
        assert queue_task(runtime,db,task)
        db.execute("UPDATE mail_jobs SET status='sent' WHERE id=(SELECT job_id FROM rental_tasks WHERE id=?)",(task['id'],))
        confirm_participant(db,1,key,'broker@example.com',reply.format(email='assistant@example.com',token=token))
        status=db.execute('SELECT status FROM rental_contact_candidates WHERE id=?',(candidate['id'],)).fetchone()['status']
        assert (status=='approved')==approved


def test_office_next_action_ignores_sibling_tasks_and_display_limit(auto_app):
    from email_system.rental_workflow import workboard,task
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        db.execute("UPDATE rental_tasks SET status='done'")
        task(db,'sibling','no_reply',root=case['root_key'],case=999999,note='WRONG OFFICE')
        task(db,'own','no_reply',root=case['root_key'],case=case['id'],note='RIGHT OFFICE')
        for number in range(305):task(db,'noise'+str(number),'condition',root='other',note='unrelated')
        data=workboard(db)
        current=next(c for c in data['cases'] if c['id']==case['id'])
        assert current['next_task']['note']=='RIGHT OFFICE'


def test_unknown_required_pdf_fields_do_not_silently_disappear(auto_app):
    from test_autonomous_consolidation import pdf_form,bill_attachment
    from email_system.rental_fulfillment import prepare_forms,save_fields
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        save_fields(db,{'tenant_legal_name':''})
        inbound,_=bill_attachment(db,case,pdf_form(True))
        forms=prepare_forms(db,inbound)
        assert forms and forms[0]['missing_required']
        assert forms[0]['document_id'] is None


def test_metrics_and_phase_events_follow_authoritative_case_state(auto_app):
    from email_system.rental_metrics import summary
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        state=json.loads(case['state_json']);decision=json.loads(case['plan_json'])
        state['automation']['phase']='waiting_update';decision['automation']=state['automation']
        save_case_state(db,case,state,decision)
        metrics=summary(db)
        assert any(p['phase']=='waiting_update' and p['count']==1 for p in metrics['phases'])
        event=db.execute("SELECT payload_json FROM rental_events WHERE case_id=? AND kind='automation.phase_changed' ORDER BY id DESC LIMIT 1",(case['id'],)).fetchone()
        assert json.loads(event['payload_json'])['phase']=='waiting_update'
