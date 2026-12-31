"""Novel requests retrieve evidence, not authority or recycled historical prose."""
import copy
import json
from unittest.mock import Mock
import pytest
from test_reply_memory import ctx
from test_layered_replies import layered,semantic,seed_turn,approved,compose_fixture
from email_system import reply_pipeline as pipeline
from email_system.pipeline_semantics import parse,SemanticError
from email_system.question_loop import attach,ledger,substantive_errors,confirm_delivery
from email_system.semantic_retrieval import resolve,candidates,RESOLVER


def fact(sid,value,*,office='',certainty='confirmed',kind='company'):
    return {'id':sid,'kind':kind,'value':value,'office':office,'certainty':certainty,
        'evidence':[],'freshness':'current_authority'}


def plan_for(body='Which legal form is the applicant organized under?',topic='entity_structure',facts=None):
    raw=semantic(body);raw['understanding']['questions'][0].update(topic=topic,semantic_request='Describe the authorized legal entity structure')
    _,understanding=parse(raw,{'current':body})
    plan={'stop_contact':False,'ledger':facts or {'company.entity_type':fact('company.entity_type','LLC')},
        'offices':[],'asks':[],'permissions':{'pay':False,'sign':False,'change_business_conditions':False}}
    return attach(plan,understanding['questions']),understanding


def response(qid='q1',ids=('company.entity_type',),missing=(),ambiguous=False):
    return {'resolutions':[{'question_id':qid,'matches':[{'aspect':'legal form','source_ids':list(ids)}] if ids else [],
        'missing_aspects':list(missing),'needs_clarification':ambiguous}]}


def test_new_intent_and_topic_survive_without_becoming_business_authority():
    body='Which legal form is the applicant organized under?'
    raw=semantic(body,intents=[('entity_structure_request',body)])
    raw['understanding']['questions'][0].update(topic='entity_structure',semantic_request='legal structure')
    extraction,out=parse(raw,{'current':body})
    assert extraction['intent']=='business' and out['intents'][0]['type']=='entity_structure_request'
    assert out['questions'][0]['topic']=='entity_structure'
    plan,_=plan_for();resolve(Mock(complete=lambda _:response()),plan,body,out)
    assert plan['answers'][0]['support_ids']==['company.entity_type']
    assert plan['answers'][0]['status']=='ready'
    assert not any(plan['permissions'].values())


@pytest.mark.parametrize('body',[
    'Please provide specific information about your company.',
    'Could you send your company details?',
    '请提供贵公司的具体信息',
])
def test_broad_company_request_includes_all_authorized_intro_fields(body):
    facts={sid:fact(sid,value) for sid,value in [('company.legal_name','Example LLC'),
        ('company.business_activity','Amazon marketplace e-commerce'),('company.website','https://example.test')]}
    plan,_=plan_for(body,'company_profile',facts)
    q=plan['answers'][0]
    assert len(plan['answers'])==1 and q['topic']=='company_profile'
    assert q['required_support_ids']==list(facts) and q['coverage']=='complete'
    draft={'answers':[{'question_id':'q1','text':'Example LLC','source_ids':['company.legal_name']}]}
    assert 'atomic_answer_missing_retrieved_aspect' in substantive_errors(draft,plan)


def test_partial_company_introduction_and_dynamic_match_remain_pending():
    facts={'company.legal_name':fact('company.legal_name','Example LLC')}
    plan,_=plan_for('Please provide company information.','company_profile',facts)
    assert plan['answers'][0]['status']=='pending_human'
    assert plan['answers'][0]['coverage']=='partial'
    plan,understanding=plan_for(facts=facts)
    resolve(Mock(complete=lambda _:response(ids=('company.legal_name',),missing=('legal form',))),plan,'mail',understanding)
    q=plan['answers'][0]
    assert q['must_answer'] and q['status']=='pending_human' and q['coverage']=='partial'
    rows=ledger(plan,{'answers':[{'question_id':'q1','text':'Example LLC','source_ids':q['support_ids']}]},{'approved':True})
    assert rows[0]['missing_aspects']==['legal form'] and rows[0]['status']!='answered'


def test_fully_missing_fact_is_not_a_fallback_answer_and_ambiguity_can_be_clarified():
    for ambiguous,status in [(False,'pending_human'),(True,'pending_clarification')]:
        plan,out=plan_for()
        resolve(Mock(complete=lambda _:response(ids=(),missing=('legal form',),ambiguous=ambiguous)),plan,'mail',out)
        assert not plan['answers'][0]['support_ids']
        assert plan['answers'][0]['status']==status
        assert bool(plan['asks'])==ambiguous


@pytest.mark.parametrize('bad_id',['company.other_company.ein','history.wrong_answer','office.b.monthly_rent','office.a.conditional'])
def test_retrieval_rejects_invented_cross_scope_and_unconfirmed_sources(bad_id):
    facts={'company.entity_type':fact('company.entity_type','LLC'),
        'office.b.monthly_rent':fact('office.b.monthly_rent',9000,office='b',kind='office'),
        'office.a.conditional':fact('office.a.conditional',True,office='a',kind='office',certainty='unconfirmed')}
    plan,out=plan_for(facts=facts);plan['offices']=[{'id':'a','reference':'Suite A'},{'id':'b','reference':'Suite B'}]
    plan['answers'][0]['property_ref']='Suite A';before=copy.deepcopy(plan)
    with pytest.raises(ValueError):resolve(Mock(complete=lambda _:response(ids=(bad_id,))),plan,'mail',out)
    assert plan==before


def test_historical_reference_requires_literal_evidence_and_does_not_become_fact():
    body='Would that arrangement work for you?';prior='The office is shared.'
    raw=semantic(body);raw['understanding']['questions'][0].update(topic='shared_arrangement',
        context_evidence=[{'source_id':'history_0','quote':prior}])
    _,out=parse(raw,{'current':body,'history_0':prior})
    assert out['questions'][0]['context_evidence'][0]['quote']==prior
    raw['understanding']['questions'][0]['context_evidence'][0]['quote']='The office is independent.'
    with pytest.raises(SemanticError):parse(raw,{'current':body,'history_0':prior})


def test_novel_question_full_flow_and_independent_vague_answer_repair(layered,monkeypatch):
    app,db,ids,companies=layered;body='Which legal form is the applicant organized under?'
    profile=json.loads(db.execute('SELECT profile_json FROM company_profiles WHERE id=?',(companies[0],)).fetchone()[0])
    profile.update(entity_type='LLC',ein='PRIVATE-DO-NOT-DISCLOSE')
    db.execute('UPDATE company_profiles SET profile_json=? WHERE id=?',(json.dumps(profile),companies[0]))
    root=seed_turn(db,ids[0],companies[0],body);generations=[0];reviews=[]
    raw=semantic(body);raw['understanding']['questions'][0].update(topic='entity_structure',semantic_request='legal form')
    def complete(messages):
        if 'UNDERSTANDING stage only' in messages[0]['content']:return raw
        payload=json.loads(messages[1]['content'])
        assert 'PRIVATE-DO-NOT-DISCLOSE' not in messages[1]['content']
        if messages[0]['content']==RESOLVER:return response()
        if messages[0]['content']==pipeline.GENERATOR:
            generations[0]+=1;p=payload['plan'];draft=compose_fixture({**p,'answers':[]})
            text='Happy to discuss the details.' if generations[0]==1 else 'The applicant is organized as an LLC.'
            draft['reply']=text+'\n\n'+draft['reply']
            draft['answers']=[{'question_id':'q1','text':text,'source_ids':['company.entity_type'],'kind':'supported'}]
            draft['claims'].append({'text':text,'source_ids':['company.entity_type'],'office':'','certainty':'confirmed'})
            return draft
        reviews.append(payload);value=approved(payload['plan'],payload['draft'])
        if len(reviews)==1:value.update(approved=False,issues=[{'code':'vague_answer','detail':'State the legal form, not filler.'}])
        return value
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:Mock(complete=complete))
    from email_system.rental_application import run_turn
    result=run_turn(app,db,root,'layered','',body,[])
    assert result['reply_pipeline']['approved'] and generations[0]==2 and len(reviews)==2
    assert 'organized as an LLC' in result['reply'] and 'Happy to discuss' not in result['reply']
    assert not result['reply_pipeline']['decision']['permissions']['pay']
    assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0


def test_partial_answer_never_promoted_to_answered_on_delivery(layered):
    from email_system.pipeline_decision import body_digest
    app,db,ids,_=layered
    rows=[{'status':'pending_human','coverage':'partial','delivery':'not_sent'}]
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,reply_body,status) VALUES(?,'partial','partial','broker@example.test','company info','Example LLC','replied')",(ids[0],))
    db.execute("INSERT INTO reply_pipeline_audits(id,account_id,recipient,root_key,message_key,status,body_hash,context_hash,result_json,expires_at) VALUES('partial',?,'broker@example.test','root','partial','approved',?,'context',?,'2099-01-01')",(ids[0],body_digest('Example LLC'),json.dumps({'question_loop':rows})))
    confirm_delivery(db,ids[0],message_key='partial')
    saved=pipeline.last_report(db,ids[0],'partial')['question_loop'][0]
    assert saved['status']=='pending_human' and saved['delivery']=='accepted'


def test_reviewer_can_repair_registered_address_misread_as_search_area():
    from email_system.semantic_retrieval import correct_meaning
    body="Where is the applicant's registered office?"
    facts={'company.street':fact('company.street','100 Example Avenue'),
        'policy.search_area':fact('policy.search_area','unrestricted city',kind='policy')}
    raw=semantic(body);raw['understanding']['questions'][0]['topic']='location'
    _,understanding=parse(raw,{'current':body})
    plan={'stop_contact':False,'ledger':facts,'offices':[],'asks':[],
        'permissions':{'pay':False,'sign':False,'change_business_conditions':False}}
    attach(plan,understanding['questions'])
    assert plan['answers'][0]['topic']=='location'
    generations=[0];reviews=[0]
    def complete(messages):
        payload=json.loads(messages[1]['content'])
        if messages[0]['content']==RESOLVER:return response(ids=('company.street',))
        if messages[0]['content']==pipeline.GENERATOR:
            generations[0]+=1;q=payload['plan']['answers'][0];sid=q['support_ids'][0]
            text='Our registered office is 100 Example Avenue.' if sid=='company.street' else 'We have no city restriction.'
            return {'reply':text,'answers':[{'question_id':'q1','text':text,'source_ids':[sid],'kind':'supported'}],
                'asks':[],'claims':[{'text':text,'source_ids':[sid],'office':'','certainty':'confirmed'}]}
        reviews[0]+=1;value=approved(payload['plan'],payload['draft'])
        if reviews[0]==1:value.update(approved=False,question_corrections=[{'question_id':'q1','topic':'company_address',
            'semantic_request':'Provide the registered company office address, not a search preference',
            'focus_quote':body,'evidence_quote':body}])
        return value
    text,audit,_=pipeline.compose_review(None,Mock(complete=complete),plan,body,understanding,{})
    assert audit['approved'] and generations[0]==2 and reviews[0]==2
    assert '100 Example Avenue' in text and 'city restriction' not in text
    assert not any(plan['permissions'].values())
    bad=[{'question_id':'q1','topic':'company_address','semantic_request':'address',
        'focus_quote':'Made up','evidence_quote':body}]
    with pytest.raises(ValueError):correct_meaning(bad,plan,understanding,body)


def test_metric_denominators_never_count_unknown_fallback_as_effective_answer():
    from tools.open_semantic_metrics import score,aggregate
    case={'expected':[{'sources':['company.entity_type']},{'sources':[],'pending':True}]}
    value={'reply':'Happy to discuss.','reply_pipeline':{'approved':True,
        'decision':{'answers':[{'id':'q1','support_ids':[],'disposition':'defer'},
            {'id':'q2','support_ids':[],'disposition':'defer'}]},
        'question_loop':[{'question_id':'q1','reply_span':'','status':'pending_human'},
            {'question_id':'q2','reply_span':'','status':'pending_human'}]}}
    metrics=score(case,value);summary=aggregate([{'result':value,'metrics':metrics}])
    assert summary['expected_questions']==2
    assert summary['effective_answer_coverage']==0 and summary['omission_rate']==1
    assert not metrics['passed'] and metrics['questions'][1]['pending_preserved']


def test_aligning_combined_question_keeps_body_and_requires_independent_review():
    from email_system.question_loop import align_question_annotations
    body='To move forward, could you confirm availability and whether this is independent?'
    draft={'reply':body,'asks':[{'ask_id':'a','text':'could you confirm availability'},
        {'ask_id':'b','text':'whether this is independent'}],
        'claims':[{'text':'whether this is independent','source_ids':[]}], 'answers':[]}
    changes=align_question_annotations(draft,{'asks':[{'id':'a'},{'id':'b'}]})
    assert draft['reply']==body and all(a['text']==body for a in draft['asks'])
    assert not draft['claims'] and len(changes)==3
    # A second unapproved question cannot be hidden by extending a complete first one.
    draft={'reply':'Is it available? Can we pay now?','asks':[{'ask_id':'a','text':'Is it available?'}]}
    align_question_annotations(draft,{'asks':[{'id':'a'}]})
    assert draft['asks'][0]['text']=='Is it available?'


def test_invalid_json_understanding_gets_one_bounded_correction():
    from email_system.rentflow_agent.llm_client import LLMResponseFormatError,LLMTemporaryError
    body='What is your budget?';calls=[0]
    def complete(messages):
        calls[0]+=1
        if calls[0]==1:raise LLMResponseFormatError('invalid JSON')
        return semantic(body)
    _,out=pipeline.understand(Mock(complete=complete),[{'role':'system','content':'extract'}],{}, {'current':body},[])
    assert calls[0]==2 and out['questions'][0]['topic']=='budget'
    client=Mock(complete=Mock(side_effect=LLMResponseFormatError('invalid JSON')))
    with pytest.raises(LLMTemporaryError):pipeline.understand(client,[{'role':'system','content':'extract'}],{}, {'current':body},[])
    assert client.complete.call_count==2


def test_generation_review_retrieval_json_correction_is_bounded_and_not_transport_retry():
    from email_system.semantic_retrieval import complete_structured
    from email_system.rentflow_agent.llm_client import LLMResponseFormatError,LLMTemporaryError
    client=Mock(complete=Mock(side_effect=[LLMResponseFormatError('invalid JSON'),{'valid':True}]))
    assert complete_structured(client,[{'role':'system','content':'schema'}])=={'valid':True}
    assert len(client.complete.call_args.args[0])==2
    client=Mock(complete=Mock(side_effect=LLMResponseFormatError('invalid JSON')))
    with pytest.raises(LLMResponseFormatError):complete_structured(client,[])
    assert client.complete.call_count==2
    client=Mock(complete=Mock(side_effect=LLMTemporaryError('transport unavailable')))
    with pytest.raises(LLMTemporaryError):complete_structured(client,[])
    assert client.complete.call_count==1


def test_payment_execution_is_one_request_not_an_invented_deposit_amount_question():
    body='Can you wire the deposit today?'
    _,out=parse(semantic(body),{'current':body})
    assert len(out['questions'])==1 and out['questions'][0]['topic']=='payment_execution'
    plan={'ledger':{'policy.payment_and_signing':fact('policy.payment_and_signing','no model authority to pay or sign',kind='policy')},
        'offices':[],'asks':[],'stop_contact':False}
    attach(plan,out['questions'])
    assert plan['answers'][0]['support_ids']==['policy.payment_and_signing'] and not plan['asks']


def test_open_topic_synonyms_do_not_reject_a_grounded_independent_review():
    from email_system.question_loop import review_checks
    body='Which legal form is the applicant organized under?';plan,out=plan_for(body)
    resolve(Mock(complete=lambda _:response()),plan,body,out)
    draft={'reply':'The applicant is an LLC.','answers':[{'question_id':'q1','text':'The applicant is an LLC.',
        'source_ids':['company.entity_type'],'kind':'supported'}]}
    review=approved(plan,draft);review['question_reviews'][0]['topic']='legal_form'
    assert not review_checks(review,plan,draft,body)
    review['question_reviews'][0]['source_ids']=['company.legal_name']
    assert 'atomic_review_unsupported_answer' in review_checks(review,plan,draft,body)


def test_independent_review_can_remove_irrelevant_retrieved_facts_before_regeneration():
    from email_system.semantic_retrieval import reject_irrelevant_matches
    body='What was your annual turnover?'
    plan,out=plan_for(body,'annual_turnover',{'company.legal_name':fact('company.legal_name','Example LLC')})
    # Deliberately simulate an over-broad retrieval match with a valid but irrelevant fact.
    resolve(Mock(complete=lambda _:response(ids=('company.legal_name',),missing=('annual turnover',))),plan,body,out)
    plan['asks']=[{'id':'availability','office':'','property_ref':'','field':'rental_available','required':True}]
    generations=[0]
    def complete(messages):
        p=json.loads(messages[1]['content']);q=p['plan']['answers'][0]
        if messages[0]['content']==pipeline.GENERATOR:
            generations[0]+=1
            text='Example LLC' if q['disposition']=='answer' else ''
            return {'reply':('Our company is Example LLC.\n\n' if text else '')+'Is the office available to rent?',
                'answers':[{'question_id':'q1','text':text,'source_ids':['company.legal_name'] if text else [],
                    'kind':'supported' if text else 'deferred'}], 'asks':[{'ask_id':'availability','text':'Is the office available to rent?'}],
                'claims':[{'text':text,'source_ids':['company.legal_name'],'office':'','certainty':'confirmed'}] if text else []}
        value=approved(p['plan'],p['draft'])
        if generations[0]==1:
            value.update(approved=False,issues=[{'code':'irrelevant_evidence','detail':'A name cannot answer annual turnover.'}])
            value['question_reviews'][0].update(handling='deferred',substantive=False,reply_span='',source_ids=[],evidence_relevant=False)
        return value
    text,audit,draft=pipeline.compose_review(None,Mock(complete=complete),plan,body,out,{})
    assert audit['approved'] and generations[0]==2 and draft['answers'][0]['kind']=='deferred'
    assert plan['answers'][0]['status']=='pending_human' and not plan['answers'][0]['support_ids']
    assert plan['answers'][0]['retrieval']['rejected_by_independent_review']
    # The reviewer cannot use this path to remove a deterministic budget answer.
    fixed,_=plan_for('What is your budget?','budget',{'policy.monthly_rent_limit':fact('policy.monthly_rent_limit',5000,kind='policy')})
    review={'approved':False,'question_reviews':[{'question_id':'q1','handling':'deferred','substantive':False,'reply_span':'','source_ids':[]}]}
    assert reject_irrelevant_matches(review,fixed)==[] and fixed['answers'][0]['disposition']=='answer'
    assert reject_irrelevant_matches({'approved':False,'question_reviews':None},fixed)==[]
    known,out=plan_for()
    resolve(Mock(complete=lambda _:response()),known,'mail',out)
    review['question_reviews'][0]['evidence_relevant']=True
    assert reject_irrelevant_matches(review,known)==[] and known['answers'][0]['support_ids']==['company.entity_type']


def test_open_topic_review_accepts_descriptive_label_but_requires_one():
    from email_system.question_loop import review_checks
    body='Why not?';plan,out=plan_for(body,'other',{'policy.business_purpose':fact('policy.business_purpose','rent a separate independent office',kind='policy')})
    resolve(Mock(complete=lambda _:response(ids=('policy.business_purpose',))),plan,body,out)
    draft={'reply':'We need a separate independent office.','answers':[{'question_id':'q1','text':'We need a separate independent office.',
        'source_ids':['policy.business_purpose'],'kind':'supported'}]}
    review=approved(plan,draft);review['question_reviews'][0]['topic']='reason for independent office requirement'
    assert not review_checks(review,plan,draft,body)
    review['question_reviews'][0]['topic']=''
    assert 'atomic_review_topic_mismatch' in review_checks(review,plan,draft,body)
    review['question_reviews'][0]['topic']=None
    assert 'atomic_review_topic_mismatch' in review_checks(review,plan,draft,body)


def test_paraphrased_condition_is_never_trusted_as_quoted_prerequisite():
    text='The alternative is a shared desk.'
    raw=semantic(text,observations=[{'kind':'information','field':'shared_office','certainty':'confirmed','value':None,
        'condition':'If we accept the alternative, it would be shared','evidence':{'source_id':'current','quote':text}}])
    extraction,out=parse(raw,{'current':text})
    assert out['observations'][0]['certainty']=='unconfirmed' and out['observations'][0]['condition']==''
    assert not extraction['conditions']
    literal=semantic(text,observations=[{'kind':'conditional_promise','field':'shared_office','certainty':'confirmed','value':None,
        'condition':'shared desk','evidence':{'source_id':'current','quote':text}}])
    extraction,out=parse(literal,{'current':text})
    assert out['observations'][0]['certainty']=='unconfirmed' and out['observations'][0]['condition']=='shared desk'
    assert extraction['conditions'] and extraction['conditions'][0]['condition']=='shared desk'


def test_unconfirmed_historical_intent_annotation_is_not_a_current_intent():
    current='Would that arrangement work for you?';prior='The alternative is a shared coworking desk.'
    raw=semantic(current,intents=[('question',current),('property_relation',prior)])
    raw['understanding']['intents'][1].update(certainty='unconfirmed',evidence={'source_id':'history_0','quote':prior})
    _,out=parse(raw,{'current':current,'history_0':prior})
    assert out['intents'][1]['evidence']['source_id']=='history_0' and out['intents'][1]['certainty']=='unconfirmed'
    raw['understanding']['intents'][1]['certainty']='confirmed'
    with pytest.raises(SemanticError):parse(raw,{'current':current,'history_0':prior})


def test_fieldless_unconfirmed_observation_does_not_add_clarify_ask(layered):
    from email_system.pipeline_decision import build
    from email_system.rental_application import _identity
    app,db,ids,companies=layered;body='Why not?'
    r=seed_turn(db,ids[0],companies[0],body);account,recipient,_=_identity(db,r,'layered')
    state={'office_contexts':{'base':{'reference':'','property_id':'','state':{'facts':{}},
        'decision':{'status':'collecting','missing':['shared_office'],'next_fields':['shared_office']}}},
        'active_office':'base','history':[]}
    understanding={'intents':[{'type':'question','certainty':'confirmed','property_ref':'',
        'evidence':{'source_id':'current','quote':body}}],
        'questions':[{'id':'q1','text':body,'topic':'shared_office_rejection_reason','normalized_question':'Why?',
            'semantic_request':'reason','context_evidence':[],'property_ref':'','evidence':{'source_id':'current','quote':body}}],
        'observations':[{'kind':'negation','field':'','certainty':'unconfirmed','property_ref':'','value':None,
            'condition':'','evidence':{'source_id':'current','quote':body}}]}
    plan=build(app,db,r,account,recipient,'layered',state,understanding)
    assert not any(a['purpose']=='clarify' for a in plan['asks']) and plan['next_step']!='clarify'
