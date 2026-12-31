"""Boundary tests for multi-office evidence, queued drafts and SMTP approval."""
import copy
import json
from unittest.mock import Mock
import pytest
from test_layered_replies import layered,semantic,model_for,seed_turn,approved,compose_fixture
from test_reply_memory import ctx
from email_system import reply_pipeline as pipeline
from email_system.pipeline_decision import build
from email_system.pipeline_semantics import parse,SemanticError,apply_certainty


def completed(layered,monkeypatch,current='What is your business?'):
    app,db,ids,companies=layered
    r=seed_turn(db,ids[0],companies[0],current)
    client,calls=model_for(current)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'layered','',current,[])
    job={'auto_submitted':True,'account_id':ids[0],'recipients':'broker@example.test','body':result['reply'],
         '_reply_pipeline_audit_id':result['reply_pipeline']['audit_id']}
    return app,db,ids,r,result,job,client


def test_new_incoming_mail_invalidates_old_approved_draft(layered,monkeypatch):
    app,db,ids,r,result,job,_=completed(layered,monkeypatch)
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,status) VALUES(?,'new','layered','broker@example.test','The quoted rent has changed.','pending')",(ids[0],))
    with pytest.raises(RuntimeError,match='更新来信'):pipeline.verify_wire(app,db,job)


@pytest.mark.parametrize('mutation',[{'cc':'other@example.test'},{'bcc':'other@example.test'},
    {'attachments':[{'filename':'wrong.pdf','content_type':'application/pdf','data':b'wrong'}]}])
def test_unapproved_recipients_or_attachments_never_cross_wire(layered,monkeypatch,mutation):
    app,db,ids,r,result,job,_=completed(layered,monkeypatch)
    from email_system.mailer import PermanentDeliveryError
    with pytest.raises(PermanentDeliveryError):pipeline.verify_wire(app,db,{**job,**mutation})


def test_no_review_receipt_fails_before_smtp_connection(layered,monkeypatch):
    app,db,ids,_=layered
    connect=Mock();monkeypatch.setattr('email_system.mailer.smtplib.SMTP',connect)
    from email_system.mailer import send_job,PermanentDeliveryError
    account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=?',(ids[0],)).fetchone())
    with pytest.raises(PermanentDeliveryError):send_job(account,{'auto_submitted':True,'body':'unsafe','recipients':'broker@example.test'})
    connect.assert_not_called()


def test_cached_legacy_draft_is_reunderstood_and_not_reused(layered,monkeypatch):
    app,db,ids,r,result,job,client=completed(layered,monkeypatch)
    cached=copy.deepcopy(result);cached.pop('reply_pipeline');cached['reply']='WRONG: We are a medical clinic.'
    db.execute('UPDATE rentflow_turns SET result_json=? WHERE conversation_key=?',(json.dumps(cached),r));db.commit()
    from email_system.rental_application import run_turn
    fresh=run_turn(app,db,r,'layered','','What is your business?',[])
    assert 'medical clinic' not in fresh['reply'] and fresh['reply_pipeline']['approved']
    assert sum('UNDERSTANDING stage only' in c.args[0][0]['content'] for c in client.complete.call_args_list)==2


def test_unproven_queued_reply_is_held_instead_of_using_old_prose(layered):
    app,db,ids,_=layered
    from email_system.mailer import PermanentDeliveryError
    with pytest.raises(PermanentDeliveryError,match='确定性任务'):
        pipeline.finalize_job(app,db,{'id':999,'account_id':ids[0],'external_thread_key':'old','body':'I will sign.'})


def test_auditor_missing_question_is_added_and_repaired():
    current='Please describe the business and the website.'
    understanding={'intents':[],'questions':[],'observations':[]}
    plan={'stop_contact':False,'ledger':{},'asks':[],'answers':[]}
    count=[0]
    def complete(messages):
        if messages[0]['content']==pipeline.GENERATOR:
            p=json.loads(messages[1]['content'])['plan']
            return {'reply':'Hello,\n\nThat information has not yet been confirmed.' if p['answers'] else 'Hello,\n\nThank you.',
                'answers':[{'question_id':q['id'],'text':'That information has not yet been confirmed.','source_ids':[],'kind':'unknown_or_clarify'} for q in p['answers']],
                'asks':[],'claims':[]}
        count[0]+=1;review=approved()
        if count[0]==1:review['approved']=False;review['missing_question_texts']=[current]
        return review
    body,audit,_=pipeline.compose_review(None,Mock(complete=complete),plan,current,understanding,{})
    assert body and audit['approved'] and len(plan['answers'])==1 and len(audit['attempts'])==2


def test_conditional_statement_cannot_leave_old_confirmed_fact_in_planner(layered):
    from email_system.rental_requirements import upgrade_state,plan
    # Use the actual deterministic planning shape, not a mocked decision.
    child=upgrade_state({'facts':{},'conflicts':{}});child['facts']['independent_water_bill']={'value':True,'message_key':'old','source_id':'current','evidence':'Old promise'}
    office={'reference':'Suite A','state':child};state={'office_contexts':{'a':office},'active_office':'a'}
    output={'metadata':{},'active_plan':plan(child)}
    obs={'kind':'conditional_promise','field':'independent_water_bill','certainty':'unconfirmed','property_ref':'Suite A','value':True,
         'evidence':{'source_id':'current','quote':'Water bill after approval'},'condition':'after approval'}
    # Autonomy is runtime-config dependent; this assertion targets fact certainty.
    _,results,_=apply_certainty(state,[('a',office,child,plan(child))],output,{'observations':[obs]},'new',[])
    assert 'independent_water_bill' not in results[0][2]['facts']
    assert results[0][2]['unverified_previous']['independent_water_bill']['message_key']=='old'


def test_two_new_offices_cannot_overwrite_one_implicit_active_office():
    text='Suite A rent is 2000. Suite B rent is 3000.'
    raw=semantic(text,observations=[{'kind':'information','field':'monthly_rent','certainty':'confirmed','property_ref':ref,
        'value':{'amount':amount,'currency':'USD','period':'month'},'condition':'','evidence':{'source_id':'current','quote':quote}}
        for ref,amount,quote in [('Suite A',2000,'Suite A rent is 2000.'),('Suite B',3000,'Suite B rent is 3000.')]])
    with pytest.raises(SemanticError,match='多处房源'):parse(raw,{'current':text})


def test_old_outgoing_answers_do_not_enter_understanding_prompt():
    from email_system.pipeline_semantics import instruction
    messages=[{'role':'system','content':'Extract facts.'},{'role':'user','content':json.dumps({
        'prior_assistant_messages':[{'text':'We run a medical clinic. What is the rent?','delivered':True},
                                    {'text':'Can you give us free rent?','delivered':False}],
        'previous_question':'We run a medical clinic. What is the rent?'})}]
    value=json.dumps(instruction(messages,{}))
    assert 'medical clinic' not in value and 'free rent' not in value and 'What is the rent?' in value


def test_actual_sent_questions_are_visible_but_unsent_drafts_are_not(layered):
    app,db,ids,companies=layered;r=seed_turn(db,ids[0],companies[0],'Hello')
    state={'history':[{'speaker':'assistant','text':'What is the rent?','delivered':True},
                      {'speaker':'assistant','text':'Can you send all bills?','delivered':False}]}
    p=build(app,db,r,ids[0],'broker@example.test','layered',state,{'questions':[],'observations':[],'intents':[]})
    assert p['context']['actually_sent_questions']==[{'text':'What is the rent?','delivered':True}]


def test_wait_does_not_turn_into_new_questions(layered,monkeypatch):
    app,db,ids,companies=layered;current='Please wait until I have an update.';r=seed_turn(db,ids[0],companies[0],current)
    raw=semantic(current,intents=[('wait',current)],questions=[])
    client,_=model_for(current,raw);monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'layered','',current,[])
    assert not result['reply_pipeline']['decision']['asks']
    assert not result['reply_pipeline']['decision']['permissions']['application_progress']


def test_tone_cleanup_is_audited_after_rebasing_spans(layered):
    plan={'stop_contact':False,'ledger':{'b':{'kind':'policy','office':'','value':5000,'certainty':'confirmed','freshness':'current_authority'}},
        'answers':[{'id':'q1','company_only_sources':False,'answer_kind':'supported'}],'asks':[]}
    draft={'reply':'  Hello,\n\nOur budget is 5000.\n','answers':[{'question_id':'q1','text':'Our budget is 5000.','source_ids':['b'],'kind':'supported'}],
        'asks':[],'claims':[{'text':'Our budget is 5000.','source_ids':['b'],'office':'','certainty':'confirmed'}]}
    reviewed=[]
    def complete(messages):
        if messages[0]['content']==pipeline.GENERATOR:return copy.deepcopy(draft)
        reviewed.append(json.loads(messages[1]['content'])['draft']['reply']);return approved()
    body,audit,_=pipeline.compose_review(None,Mock(complete=complete),plan,'What is your budget?',{'questions':[]}, {})
    assert body==reviewed[0] and audit['approved'] and not body.startswith('  ')


def test_deleted_answer_cannot_be_marked_as_still_present():
    draft={'answers':[{'text':'This will be deleted.'}],'asks':[],'claims':[]}
    pipeline.rebase_annotations(draft,'Hello. This will be deleted.','Hello. ')
    assert draft['answers'][0]['text']==''


def test_human_control_is_preserved_without_calling_generator(layered,monkeypatch):
    app,db,ids,r,result,job,_=completed(layered,monkeypatch)
    state=json.loads(db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=?',(r,)).fetchone()['state_json'])
    client=Mock()
    out=pipeline.finalize(app,db,client,r,'layered',ids[0],'broker@example.test',state,
        {**result,'human_control':True},result['reply_pipeline']['understanding'],'What is your business?')
    client.complete.assert_not_called()
    assert out['action']=='handoff' and not out['reply']


def test_queued_return_question_uses_approved_fields_not_legacy_body(layered,monkeypatch):
    app,db,ids,r,result,job,_=completed(layered,monkeypatch)
    case=db.execute('SELECT id FROM rental_application_cases WHERE root_key=?',(r,)).fetchone()
    job_id=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,external_thread_key) VALUES(?,'broker@example.test','Re: office','WRONG: medical clinic 90000','2027-01-01 17:00:00','sending','layered') RETURNING id",(ids[0],)).fetchone()['id']
    from email_system.rental_workflow import task
    task(db,'controlled-return','return_question',root=r,case=case['id'],account=ids[0],recipient='broker@example.test',thread='layered',payload={'fields':['independent_water_bill']})
    db.execute("UPDATE rental_tasks SET status='queued',job_id=? WHERE task_key='controlled-return'",(job_id,));db.commit()
    seen=[]
    def complete(messages):
        if messages[0]['content']==pipeline.GENERATOR:
            p=json.loads(messages[1]['content'])['plan'];seen.append(p);return compose_fixture(p)
        return approved()
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.OpenAICompatibleClient',lambda *a,**k:Mock(complete=complete))
    queued=dict(db.execute('SELECT * FROM mail_jobs WHERE id=?',(job_id,)).fetchone())
    fresh=pipeline.finalize_job(app,db,queued)
    assert [a['field'] for a in seen[0]['asks']]==['independent_water_bill']
    assert 'medical clinic' not in json.dumps(seen) and '90000' not in fresh['body']
    pipeline.verify_wire(app,db,fresh)
    assert pipeline.last_report(db,ids[0],'layered')['decision']['scope']['job_id']==0


def test_initial_empty_base_is_not_a_third_office_in_multi_property_context():
    from email_system.pipeline_decision import scoped_offices,interpretation_context
    state={'office_contexts':{'base':{'reference':'','state':{}},'a':{'reference':'100 Example Rd, Suite A','state':{}},
                              'b':{'reference':'200 Example Rd, Suite B','state':{}}}}
    assert [key for key,_ in scoped_offices(state)]==['a','b']
    assert len(interpretation_context(state,[])['offices'])==2


def test_unconfirmed_observation_has_citable_evidence_without_becoming_a_fact(layered):
    app,db,ids,companies=layered;r=seed_turn(db,ids[0],companies[0],'The bill is available after approval.')
    state={'office_contexts':{'a':{'reference':'Suite A','state':{'facts':{}},'decision':{'status':'collecting','missing':['independent_water_bill'],'next_fields':[]}}}}
    observation={'kind':'conditional_promise','field':'independent_water_bill','value':True,'certainty':'unconfirmed','property_ref':'Suite A',
        'evidence':{'source_id':'current','quote':'The bill is available after approval.'},'condition':'after approval'}
    p=build(app,db,r,ids[0],'broker@example.test','layered',state,{'questions':[],'intents':[],'observations':[observation]})
    facts=[v for v in p['ledger'].values() if v['office']=='a' and v['kind']=='office']
    assert any(v['certainty']=='unconfirmed' and v['value'].get('condition')=='after approval' for v in facts if isinstance(v['value'],dict))
    assert not p['permissions']['application_progress']


def test_resolved_observation_does_not_downgrade_a_different_office(layered):
    app,db,ids,companies=layered;r=seed_turn(db,ids[0],companies[0],'Water bill after approval.')
    field='independent_water_bill'
    state={'office_contexts':{oid:{'reference':'Suite '+oid,'state':{'facts':{field:{'value':True,'evidence':'Separate water bill.','source_id':'current','message_key':'old'}}},
        'decision':{'status':'collecting','missing':[],'next_fields':[]}} for oid in ('a','b')}}
    observation={'kind':'conditional_promise','field':field,'value':True,'certainty':'unconfirmed','property_ref':'','resolved_office_id':'a',
        'evidence':{'source_id':'current','quote':'Water bill after approval.'},'condition':'after approval'}
    p=build(app,db,r,ids[0],'broker@example.test','layered',state,{'questions':[],'intents':[],'observations':[observation]})
    assert p['ledger']['office.a.'+field]['certainty']=='unconfirmed'
    assert p['ledger']['office.b.'+field]['certainty']=='confirmed'
    observation.pop('resolved_office_id')
    unknown=build(app,db,r,ids[0],'broker@example.test','layered',state,{'questions':[],'intents':[],'observations':[observation]})
    assert unknown['asks'][0]['id']=='clarify.unscoped_office'
    assert unknown['ledger']['office.b.'+field]['certainty']=='confirmed'
