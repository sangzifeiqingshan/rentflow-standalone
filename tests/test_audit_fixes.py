"""Audit reproductions only: isolated fixtures, no mail/model/network access."""
import json
import pytest
from email_system.rental_requirements import RequirementsError
from test_rental_autonomy import auto_app
from test_autonomous_consolidation import execution_case,receipt
from email_system.db import get_db


def test_audit_explicit_negative_bill_cannot_be_accepted_as_true():
    from email_system.rental_requirements import apply_extraction
    evidence='We cannot provide separate water bills for this office.'
    with pytest.raises(RequirementsError):
        state=apply_extraction({}, {'intent':'business','questions':[],'updates':[
        {'field':'independent_water_bill','value':True,'source_id':'current','evidence':evidence,'correction':False}
    ]},{'current':evidence},'audit-negation')


def test_audit_video_scope_is_checked_against_quote():
    from email_system.rental_requirements import apply_extraction
    from email_system.rental_autonomy import _fee
    quote='Indoor video costs USD 80 one time.'
    with pytest.raises(RequirementsError):
        state=apply_extraction({}, {'intent':'business','questions':[],'updates':[
        {'field':'video_fee','value':{'items':[{'scope':'all','amount':80,'currency':'USD','unit':'one time','quote':quote}]},'source_id':'current','evidence':quote,'correction':False}
    ]},{'current':quote},'audit-scope')


def test_audit_receipt_during_model_call_is_preserved(auto_app,monkeypatch):
    from email_system import local_simulation as simulation
    from email_system.rental_execution import receive
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);db.commit()
        ident=db.execute('SELECT id FROM local_simulation_runs WHERE peer=?',(case['recipient'],)).fetchone()['id']
        contract=receipt(case,'contract_signed','audit-race',contract_id='AUDIT1',all_parties_signed=True,currency='USD',monthly_rent_usd=4800,deposit_usd=4800,prepaid_rent_usd=4800)
        original=OpenAICompatibleClient.complete;called=[]
        def interleaved(client,messages):
            if not called:
                called.append(True)
                receive(runtime,db,contract);db.commit()
                current=json.loads(db.execute('SELECT state_json FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()['state_json'])
                assert current['automation']['phase']=='awaiting_handover'
            return original(client,messages)
        monkeypatch.setattr(OpenAICompatibleClient,'complete',interleaved)
        simulation.deliver(db,runtime,ident,'questions','race-after-snapshot')
        current=json.loads(db.execute('SELECT state_json FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()['state_json'])
        assert called and db.execute('SELECT COUNT(*) n FROM rental_execution_receipts WHERE case_id=?',(case['id'],)).fetchone()['n']==1
        assert current['automation'].get('execution_receipts')
        assert current['automation']['phase']=='awaiting_handover'
        assert simulation.snapshot(db,runtime,ident)['messages'][-1]['status']=='retrying'
        simulation.deliver(db,runtime,ident,'','resume-race',False,True)
        assert simulation.snapshot(db,runtime,ident)['messages'][-1]['status']=='replied'


def test_audit_due_promise_without_link_is_blocked(auto_app,monkeypatch):
    from email_system.rental_workflow import task,tick
    from email_system.rental_autonomy import schedule_applications
    runtime=auto_app.state.runtime;runtime.config['RENTAL_OPERATING_MODE']='live'
    monkeypatch.setattr('email_system.rental_autonomy.schedule_applications',lambda *a:0)
    with runtime.context():
        db=get_db();task(db,'audit-promise','promise',due=__import__('datetime').datetime(2000,1,1,tzinfo=__import__('datetime').timezone.utc));db.commit()
    tick(runtime)
    with runtime.context():
        db=get_db()
        assert db.execute("SELECT status FROM rental_tasks WHERE task_key='audit-promise'").fetchone()['status']=='blocked'


def test_audit_valid_execution_receipt_http_passes_machine_auth(auto_app):
    from fastapi.testclient import TestClient
    runtime=auto_app.state.runtime
    runtime.config.update(INTEGRATION_API_KEY='synthetic-audit-only')
    with runtime.context():
        db=get_db();case=execution_case(db,runtime);db.commit()
        contract=receipt(case,'contract_signed','audit-http',contract_id='AUDIT2',all_parties_signed=True,currency='USD',monthly_rent_usd=4800,deposit_usd=4800,prepaid_rent_usd=4800)
    runtime.config['RENTAL_OPERATING_MODE']='live'
    with TestClient(auto_app) as client:
        response=client.post('/api/v1/rental-execution/receipts',headers={'X-API-Key':'synthetic-audit-only'},json=contract)
        assert response.status_code==200,response.text
        assert client.post('/api/v1/rental-execution/receipts',headers={'X-API-Key':'synthetic-audit-only'},json=contract).json()['duplicate']
        assert client.post('/api/v1/rental-execution/receipts',json=contract).status_code==401
        assert client.post('/api/ui/rental-work/company-fields',json={}).status_code==400
    with runtime.context():
        assert get_db().execute('SELECT 1 FROM rental_execution_receipts WHERE external_id=?',('audit-http',)).fetchone()


def test_audit_uncertain_mail_job_is_counted_by_operations(auto_app,monkeypatch):
    from email_system.worker import process_one
    from email_system.mailer import DeliveryUncertain
    from email_system.local_ops import diagnostics
    runtime=auto_app.state.runtime
    runtime.config.update(RENTAL_OPERATING_MODE='live',MAIL_WORK_HOURS_ENABLED=False)
    with runtime.context():
        db=get_db()
        db.execute("UPDATE mail_jobs SET status='cancelled'")
        job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at) VALUES(1,'agent@example.com','Audit only','Synthetic','2000-01-01 00:00:00') RETURNING id").fetchone()['id'];db.commit()
    def interrupted(*args):raise DeliveryUncertain('SMTP提交时连接中断，投递结果待确认')
    monkeypatch.setattr('email_system.worker.send_job',interrupted)
    assert process_one(runtime)
    with runtime.context():
        db=get_db();row=db.execute('SELECT status,error_message FROM mail_jobs WHERE id=?',(job,)).fetchone()
        assert row['status']=='failed' and '投递结果待确认' in row['error_message']
        data=diagnostics(runtime,db)
        row=next(c for c in data['checks'] if c['name']=='投递结果不确定')
        assert row['status']=='warning' and row['detail'].startswith('1封')

