"""No-human workflow, scoped identity, real attachment bytes and execution evidence."""
import copy
import json
from email.message import EmailMessage
from unittest.mock import Mock

import httpx
import pytest
import pymupdf
from fastapi.testclient import TestClient

from email_system.db import get_db
from email_system import local_simulation as simulation
from email_system.rental_contacts import (save_contact,link_actor,canonical,participant_thread,inspect_unknown,
    confirm_participant,suppress,suppression)
from email_system.rental_dialogue import process_turn
from email_system.rental_fulfillment import (save_document,save_fields,package,authorized_attachments,
    fill_pdf,requested_documents,document_payload)
from email_system.rental_autonomy import save_policy,decide,schedule_applications
from email_system.rental_execution import receive
from test_rental_autonomy import auto_app,journey,state_until_services
from test_rental_application import complete_state


def login(app):
    client=TestClient(app);token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'csrf_token':token,'password':'demo-test-password'})
    return client


def test_consolidated_routes_preserve_archives_and_isolated_history(auto_app):
    client=login(auto_app)
    assert client.get('/api/ui/rental-applications').json()['redirect']=='/rental-work?view=applications'
    alias=client.get('/api/ui/landlord-knowledge?mailbox=us@example.com&landlord=owner@example.com&q=rent').json()['redirect']
    assert alias.startswith('/rental-contacts?tab=archive') and 'owner%40example.com' in alias
    archive=client.get('/api/ui/rental-contacts?tab=archive').json()
    assert archive['page']=='landlord_knowledge' and not archive['data']['is_test']
    assert client.get('/api/ui/landlord-test-knowledge?environment=live').json()['data']['is_test']
    data=client.get('/api/ui/rental-work').json()['data']
    assert {'company_documents','execution_services','cases','tasks','receipts'}<=set(data)
    assert all(not c['configured'] for c in data['execution_services'])


def test_old_manual_results_and_material_approval_cannot_advance_auto_mode(auto_app):
    client=login(auto_app);token=client.get('/api/ui/rental-work').json()['csrf_token']
    assert client.post('/api/ui/rental-work/materials',data={'csrf_token':token,'status':'verified','owner':'x','note':'x'}).status_code==400
    assert client.post('/api/ui/rental-work/cases/1',data={'csrf_token':token,'action':'leased','owner':'x','note':'x'}).status_code==400


def seed_identity(db):
    save_contact(db,'broker@example.com',timezone='America/New_York',owner_account_id=1)
    key='<broker-opening@example.com>'
    db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(1,?,'broker@example.com',?,'waiting_customer')",(key,key))
    db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id) VALUES(1,'broker@example.com','Office','Opening','2000-01-01 00:00:00','sent',?)",(key,))
    mail=EmailMessage();mail['From']='assistant@example.com';mail['Message-ID']='<assistant-new@example.com>';mail['In-Reply-To']=key;mail.set_content('I can provide the lease documents.')
    return key,mail


def test_new_participant_requires_actual_sent_confirmation_and_original_peer(auto_app):
    from email_system.rental_workflow import queue_task
    r=auto_app.state.runtime;r.config['AUTO_REPLY_ENABLED']=True
    with r.context():
        db=get_db();key,mail=seed_identity(db)
        inspect_unknown(db,1,'assistant@example.com',mail,mail.as_bytes(),mail['Message-ID'])
        candidate=db.execute("SELECT * FROM rental_contact_candidates WHERE sender='assistant@example.com'").fetchone()
        assert candidate['status']=='awaiting_confirmation'
        token=db.execute('SELECT token FROM rental_contact_challenges WHERE candidate_id=?',(candidate['id'],)).fetchone()['token']
        task=db.execute('SELECT * FROM rental_tasks WHERE task_key=?',('participant:'+str(candidate['id']),)).fetchone()
        assert queue_task(r,db,task)
        phrase='AUTHORIZE assistant@example.com '+token
        confirm_participant(db,1,key,'broker@example.com',phrase)
        assert canonical(db,'assistant@example.com',1,key)=='assistant@example.com'
        db.execute("UPDATE mail_jobs SET status='sent' WHERE id=(SELECT job_id FROM rental_tasks WHERE id=?)",(task['id'],))
        confirm_participant(db,1,key,'stranger@example.com',phrase)
        assert not participant_thread(db,1,'assistant@example.com',mail)
        confirm_participant(db,1,key,'broker@example.com',phrase)
        assert participant_thread(db,1,'assistant@example.com',mail)==key
        assert canonical(db,'assistant@example.com',1,key)=='broker@example.com'
        assert canonical(db,'assistant@example.com',2,key)=='assistant@example.com'
        assert canonical(db,'assistant@example.com',1,'another-thread')=='assistant@example.com'
        assert not db.execute("SELECT 1 FROM rental_contact_links WHERE alias='assistant@example.com'").fetchone()
        suppress(db,'contact','broker@example.com','Stop')
        assert suppression(db,'assistant@example.com','mail:1:'+key)
        db.execute("UPDATE rental_contacts SET active=0 WHERE email='broker@example.com'")
        assert not participant_thread(db,1,'assistant@example.com',mail)


def test_normal_information_and_replayed_messages_do_not_exhaust_negotiation(auto_app):
    with auto_app.state.runtime.context():
        state=complete_state();state['facts']['monthly_rent'].update(value={'amount':5500,'currency':'USD','period':'month'},message_key='expensive')
        state['automation']={}
        from email_system.rental_requirements import plan
        decide(state,plan(state),{},'expensive')
        assert state['automation']['negotiation_topics']['monthly_rent']['rounds']==1
        for i in range(8):
            decide(state,plan(state),{},'extra-information-'+str(i))
        assert state['automation']['phase']=='negotiating'
        assert state['automation']['negotiation_topics']['monthly_rent']['rounds']==1
        for i in range(4):
            key='rent-refusal-'+str(i);state['facts']['monthly_rent']['message_key']=key;decide(state,plan(state),{},key)
        assert state['automation']['phase']=='waiting_options'


def test_legacy_automatic_participant_links_are_migrated_without_global_authority(auto_app):
    from email_system.rental_contacts import migrate_participant_links,registered
    with auto_app.state.runtime.context():
        db=get_db();key,_=seed_identity(db)
        db.execute('INSERT INTO rental_contact_links(alias,canonical,account_id,thread_key,source) VALUES(?,?,?,?,?)',('helper@example.com','broker@example.com',1,key,'known_correspondent_cc'))
        assert not registered(db,'helper@example.com')
        migrate_participant_links(db)
        assert canonical(db,'helper@example.com',1,key)=='broker@example.com'
        assert not registered(db,'helper@example.com') and canonical(db,'helper@example.com',2,key)=='helper@example.com'
        assert not db.execute("SELECT 1 FROM rental_contact_links WHERE alias='helper@example.com'").fetchone()


def test_additional_fees_never_use_video_or_mail_authorization(auto_app):
    from email_system.rental_extra_fees import update
    with auto_app.state.runtime.context():
        state=complete_state();state['automation']={};state['unapproved_charges']=update({},'Application fee is USD 75.','fee')
        from email_system.rental_requirements import plan
        result,questions=decide(state,plan(state),{},'fee')
        assert state['automation']['phase']=='negotiating' and not state['automation'].get('application_proposed')
        assert 'waive' in questions[0]
        state['unapproved_charges']=update(state['unapproved_charges'],'The application fee is waived.','waive')
        decide(state,plan(state),{},'waive')
        assert not state['unapproved_charges'] and state['automation']['phase']=='awaiting_application_configuration'


def test_requested_documents_keep_roles_and_require_actual_request(auto_app):
    with auto_app.state.runtime.context():
        db=get_db();tenant=save_document(db,'tenant','registration','tenant.txt',b'Synthetic tenant registration')
        guarantor=save_document(db,'guarantor','registration','guarantor.txt',b'Synthetic guarantor registration')
        state={'automation':{'application_proposed':True,'phase':'application_preparing'}}
        assert package(db,state,'Thanks')['references']==[]
        result=package(db,state,'Please provide Company B registration documents.')
        assert [r['id'] for r in result['references']]==[tenant]
        assert guarantor not in [r['id'] for r in result['references']]
        assert not requested_documents('Company A is tenant. Please send Company A tenant registration.')
        assert requested_documents('Please provide Company A registration.')[0]['role']=='guarantor'
        db.execute('UPDATE rental_company_documents SET enabled=0 WHERE id=?',(tenant,))
        with pytest.raises(ValueError):authorized_attachments(db,result['references'])


def test_company_document_upload_requires_once_only_authorization_and_csrf(auto_app):
    client=login(auto_app);token=client.get('/api/ui/rental-work').json()['csrf_token']
    path='/api/ui/rental-work/company-documents'
    fields={'role':'tenant','category':'registration'}
    assert client.post(path,data={**fields,'authorized':'1'},files={'file':('synthetic.txt',b'example')}).status_code==400
    assert client.post(path,data={**fields,'csrf_token':token},files={'file':('synthetic.txt',b'example')}).status_code==400
    result=client.post(path,data={**fields,'csrf_token':token,'authorized':'1'},files={'file':('synthetic.txt',b'example')})
    assert result.status_code==200
    files=client.get('/api/ui/rental-work?view=materials').json()['data']['company_documents']
    assert len(files)==1 and 'data' not in files[0]


def test_actual_local_reply_attaches_only_requested_file_and_records_after_success(auto_app,monkeypatch):
    from email_system import auto_reply,trial_scenarios
    r=auto_app.state.runtime;original_scenario=trial_scenarios.scenario;original_send=auto_reply.send_job;sent=[]
    def scenario(name):
        if name=='documents':return 'Please provide Company B registration documents.',{'intent':'business','updates':[],'questions':[]}
        return original_scenario(name)
    def send(account,job):
        if job.get('attachments'):sent.extend(job['attachments'])
        return original_send(account,job)
    monkeypatch.setattr(trial_scenarios,'scenario',scenario);monkeypatch.setattr(auto_reply,'send_job',send)
    with r.context():
        db=get_db();save_policy(db,{'company_profile':'Synthetic tenant profile'});document=save_document(db,'tenant','registration','tenant.txt',b'Synthetic tenant registration')
        save_document(db,'guarantor','registration','guarantor.txt',b'Do not attach without a request');db.commit()
        ident=simulation.create(db,r,'Actual attachment test');journey(db,r,ident)
        simulation.deliver(db,r,ident,'documents','documents')
        data=simulation.snapshot(db,r,ident)
        assert data['messages'][-1]['status']=='replied'
        assert [a['data'] for a in sent]==[b'Synthetic tenant registration']
        assert db.execute('SELECT document_id FROM rental_document_deliveries WHERE case_id=?',(data['cases'][0]['id'],)).fetchone()['document_id']==document
        simulation.deliver(db,r,ident,'documents','documents')
        assert len(sent)==1


def pdf_form(unknown_required=False):
    with pymupdf.open() as pdf:
        page=pdf.new_page()
        page.insert_text((40,25),'Commercial Rental Application - SYNTHETIC TEST ONLY')
        for number,name in enumerate(['TenantCompany','GuarantorCompany','TenantSignature',*(['UnspecifiedRequired'] if unknown_required else [])]):
            w=pymupdf.Widget();w.field_name=name;w.field_type=pymupdf.PDF_WIDGET_TYPE_TEXT;w.rect=pymupdf.Rect(40,40+number*50,300,75+number*50)
            if name=='UnspecifiedRequired':w.field_flags=2
            page.add_widget(w)
        return pdf.tobytes()


def test_pdf_application_fills_known_roles_but_never_signs_or_invents_required_data():
    data,report=fill_pdf(pdf_form(True),{'tenant_legal_name':'Synthetic B LLC','guarantor_legal_name':'Synthetic A LLC'})
    assert report['missing_required']==['UnspecifiedRequired'] and not report['signed']
    assert report['signature_fields']==['TenantSignature']
    with pymupdf.open(stream=data,filetype='pdf') as pdf:
        values={w.field_name:w.field_value for w in pdf[0].widgets()}
        assert values['TenantCompany']=='Synthetic B LLC' and values['GuarantorCompany']=='Synthetic A LLC'
        assert not values['TenantSignature'] and not values['UnspecifiedRequired']


def execution_case(db,runtime):
    save_policy(db,{'company_profile':'Synthetic B LLC'});save_fields(db,{'tenant_legal_name':'Synthetic B LLC'})
    ident=simulation.create(db,runtime,'Execution result isolation');data=journey(db,runtime,ident)
    assert data['messages'][-1]['status']=='replied',data['messages'][-1]['error_message']
    assert data['cases'][0]['automation'].get('application_delivered'),data['messages'][-1]
    case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(data['cases'][0]['id'],)).fetchone()
    runtime.config['RENTAL_RECEIPT_PROVIDERS']={kind:'test-connector' for kind in ('application_received','contract_signed','payment_settled','handover_verified')}
    return dict(case)


def receipt(case,kind,ident,**evidence):
    return {'case_id':case['id'],'provider':'test-connector','external_id':ident,'kind':kind,'status':'verified',
        'evidence':{'tenant_company':'Synthetic B LLC','office_reference':case['office_reference'] or case['property_id'],**evidence}}


def test_real_outcome_requires_matching_signed_paid_and_delivered_receipts(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r)
        contract=receipt(case,'contract_signed','contract',contract_id='C1',all_parties_signed=True,currency='USD',monthly_rent_usd=4800,deposit_usd=4800,prepaid_rent_usd=4800)
        assert receive(r,db,contract)['outcome']==''
        previous=json.loads(db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(case['root_key'],)).fetchone()['state_json'])
        assert previous['automation']['execution_receipts'][0]['kind']=='contract_signed'
        next_state,_,output=process_turn(previous,{'intent':'business','updates':[],'questions':[]},{'current':'Thank you for the application information.'},'after-signing',case['property_id'])
        assert next_state['automation']['phase']=='awaiting_handover'
        assert receive(r,db,contract)['duplicate']
        changed=copy.deepcopy(contract);changed['evidence']['monthly_rent_usd']=4000
        with pytest.raises(ValueError):receive(r,db,changed)
        for purpose in ('deposit','rent'):
            receive(r,db,receipt(case,'payment_settled',purpose,contract_id='C1',currency='USD',purpose=purpose,period='2026-12',amount_usd=4800))
        assert db.execute('SELECT outcome FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()['outcome']==''
        handover=receipt(case,'handover_verified','handover',contract_id='C1',possession_confirmed=True,required_materials_checked=True)
        assert receive(r,db,handover)['outcome']=='leased'
        assert not db.execute('SELECT assigned_to FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()['assigned_to']


@pytest.mark.parametrize('change',[{'monthly_rent_usd':6000},{'deposit_usd':9600},{'additional_fees_usd':50},{'tenant_company':'Wrong tenant'},{'office_reference':'Other office'},{'all_parties_signed':False}])
def test_execution_rejects_unapproved_costs_wrong_office_company_and_partial_signature(auto_app,change):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r)
        data=receipt(case,'contract_signed','bad-contract',contract_id='C1',all_parties_signed=True,currency='USD',monthly_rent_usd=4800,deposit_usd=4800,prepaid_rent_usd=4800)
        data['evidence'].update(change)
        with pytest.raises(ValueError):receive(r,db,data)
        assert not db.execute('SELECT 1 FROM rental_execution_receipts WHERE case_id=?',(case['id'],)).fetchone()


def test_unconfigured_or_unauthenticated_service_cannot_mark_leased(auto_app):
    client=login(auto_app)
    assert client.post('/api/v1/rental-execution/receipts',json={'kind':'handover_verified'}).status_code in {400,401}
    with auto_app.state.runtime.context():
        with pytest.raises(ValueError):receive(auto_app.state.runtime,get_db(),{'case_id':1,'provider':'mail','external_id':'fake','kind':'contract_signed','status':'verified','evidence':{}})


def test_protocol_disconnection_is_classified_for_durable_model_recovery():
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient,LLMTemporaryError
    def fail(request):raise httpx.RemoteProtocolError('synthetic disconnection')
    client=OpenAICompatibleClient('https://model.example.com','synthetic','test',httpx.MockTransport(fail),connect_retries=0)
    with pytest.raises(LLMTemporaryError):client.complete([{'role':'user','content':'test'}])


def bill_attachment(db,case,data=b'synthetic readable bill'):
    inbound=db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(?,?,?,?,?,?) RETURNING id",(case['account_id'],case['thread_key'],'<bill-'+str(case['id'])+'@example.com>',case['recipient'],'Bill','Attached bill')).fetchone()['id']
    attachment=db.execute("INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction) VALUES(?,'water.pdf','application/pdf',?,?,'received') RETURNING id",(inbound,len(data),data)).fetchone()['id']
    return inbound,attachment


def parsed_bill(attachment,address,complete=True):
    fields={'provider':'Synthetic Water Utility','service_address':address,'billing_period':'December 2026','account_holder':'Synthetic Owner LLC','invoice_number':'W-2026-001'}
    text='Water invoice\n'+'\n'.join(fields.values())
    source={'id':'attachment-'+str(attachment),'label':'water.pdf','text':text,'analysis':{'status':'success' if complete else 'partial'}}
    raw={'materials':[{'source_id':'attachment_0','kinds':['water'],'fields':{k:{'value':v,'source_id':'attachment_0','quote':v} for k,v in fields.items()},'evidence':[{'source_id':'attachment_0','quote':text}]}]}
    return {'sources':[source],'warnings':[] if complete else ['Incomplete scan']},raw


@pytest.mark.parametrize('matching,complete,status',[(True,True,'content_matched'),(False,True,'needs_clarification'),(True,False,'needs_clarification')])
def test_bill_content_matches_actual_bytes_and_office_but_never_claims_authenticity(auto_app,matching,complete,status):
    from email_system.rental_materials import process
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r);address='123 Synthetic Street Suite 101'
        db.execute('UPDATE rental_application_cases SET office_reference=? WHERE id=?',(address,case['id']));case['office_reference']=address
        inbound,attachment=bill_attachment(db,case);context,raw=parsed_bill(attachment,address if matching else '999 Other Street',complete)
        reports=process(db,inbound,[case],context,raw)
        assert reports[0]['status']==status
        material=db.execute('SELECT * FROM rental_materials WHERE case_id=? AND attachment_id=?',(case['id'],attachment)).fetchone()
        assert material['status']==status and not material['verified_by']
        assert bool(reports[0]['question'])==(status=='needs_clarification')


def test_bill_with_unquoted_facts_or_different_attachment_source_is_not_accepted(auto_app):
    from email_system.rental_materials import process
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r);inbound,attachment=bill_attachment(db,case)
        context,raw=parsed_bill(attachment,'Wrong office')
        raw['materials'][0]['fields']['service_address']['value']='Invented correct office'
        reports=process(db,inbound,[case],context,raw)
        assert reports[0]['status']=='needs_clarification'
        assert not db.execute("SELECT 1 FROM rental_materials WHERE case_id=? AND status='content_matched'",(case['id'],)).fetchone()
        raw['materials'][0]['source_id']='attachment_999'
        assert process(db,inbound,[case],context,raw)==[]


def test_later_authorized_file_creates_automatic_supplement_without_resending_initial_application(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r);state=json.loads(case['state_json'])
        state['automation']['document_requests']=[{'role':'tenant','category':'registration'}]
        db.execute('UPDATE rental_application_cases SET state_json=? WHERE id=?',(json.dumps(state),case['id']))
        assert document_payload(db,db.execute('SELECT * FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()) is None
        document=save_document(db,'tenant','registration','tenant-late.txt',b'Synthetic registration')
        schedule_applications(r,db);schedule_applications(r,db)
        tasks=db.execute("SELECT * FROM rental_tasks WHERE case_id=? AND kind='auto_documents'",(case['id'],)).fetchall()
        assert len(tasks)==1 and json.loads(tasks[0]['payload_json'])['application_documents'][0]['id']==document
        assert not db.execute("SELECT 1 FROM rental_tasks WHERE case_id=? AND kind='auto_application'",(case['id'],)).fetchone()


def test_smtp_failure_then_company_update_rebuilds_cached_application_without_another_model_call(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();save_policy(db,{'company_profile':'SYNTHETIC OLD TENANT PROFILE'});db.commit()
        ident=simulation.create(db,r,'Update pending application after SMTP outage')
        for i,name in enumerate(('qualification','services','fees')):simulation.deliver(db,r,ident,name,str(i))
        simulation.deliver(db,r,ident,'fees_accepted','final',True)
        data=simulation.snapshot(db,r,ident);assert data['messages'][-1]['status']=='retrying'
        assert not data['cases'][0]['automation'].get('application_delivered')
        save_policy(db,{'company_profile':'SYNTHETIC REVISED AUTHORIZED PROFILE'});db.commit()
        simulation.deliver(db,r,ident,'','resume',False,True)
        data=simulation.snapshot(db,r,ident)
        assert data['messages'][-1]['status']=='replied'
        assert 'SYNTHETIC REVISED AUTHORIZED PROFILE' in data['outbox'][-1]['body']
        assert 'SYNTHETIC OLD TENANT PROFILE' not in data['outbox'][-1]['body']
        assert data['cases'][0]['automation']['application_delivered']


def test_utility_pdf_with_fillable_company_field_is_never_rewritten_as_application():
    with pymupdf.open() as pdf:
        page=pdf.new_page();page.insert_text((40,25),'Water utility bill for December 2026')
        widget=pymupdf.Widget();widget.field_name='CompanyName';widget.field_type=pymupdf.PDF_WIDGET_TYPE_TEXT;widget.rect=pymupdf.Rect(40,40,250,70);page.add_widget(widget)
        original=pdf.tobytes()
    data,report=fill_pdf(original,{'tenant_legal_name':'Synthetic B LLC'})
    assert data==original and report['not_application'] and not report['filled']


@pytest.mark.parametrize('unknown_required',[False,True])
def test_received_pdf_application_runs_through_real_mail_bytes_and_automatic_reply(auto_app,monkeypatch,unknown_required):
    from email_system import auto_reply
    r=auto_app.state.runtime;captured=[];send=auto_reply.send_job
    def capture(account,job):
        captured.extend(job.get('attachments',[]));return send(account,job)
    monkeypatch.setattr(auto_reply,'send_job',capture)
    with r.context():
        db=get_db();case=execution_case(db,r)
        save_fields(db,{'guarantor_legal_name':'Synthetic A LLC'});db.commit()
        parent=db.execute("SELECT outbound_id FROM auto_reply_messages WHERE account_id=? AND thread_key=? AND status='replied' ORDER BY id DESC LIMIT 1",(case['account_id'],case['thread_key'])).fetchone()['outbound_id']
        wire=EmailMessage();wire['From']=case['recipient'];wire['To']='tenant@simulation.test';wire['Subject']='Application';wire['Message-ID']='<fillable-application@simulation.test>';wire['In-Reply-To']=parent;wire['References']=case['thread_key']+' '+parent
        wire.set_content('Please complete the attached rental application form.')
        wire.add_attachment(pdf_form(unknown_required),maintype='application',subtype='pdf',filename='application.pdf')
        account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(case['account_id'],)).fetchone()
        db.execute('UPDATE send_limits SET available_at=0');db.commit()
        with simulation.scope(r,case['account_id'],{'intent':'business','updates':[],'questions':[]}):
            auto_reply._handle_message(r,account,wire.as_bytes(),wire['Message-ID'])
        row=db.execute('SELECT * FROM auto_reply_messages WHERE account_id=? AND message_id=?',(case['account_id'],wire['Message-ID'])).fetchone()
        assert row['status']=='replied',row['error_message']
        assert len(captured)==(0 if unknown_required else 1)
        if captured:
            with pymupdf.open(stream=captured[0]['data'],filetype='pdf') as pdf:
                values={w.field_name:w.field_value for w in pdf[0].widgets()}
                assert values['TenantCompany']=='Synthetic B LLC' and values['GuarantorCompany']=='Synthetic A LLC' and not values['TenantSignature']
        else:assert 'remaining required application fields' in row['reply_body']
