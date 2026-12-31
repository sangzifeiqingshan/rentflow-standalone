"""The real application graph uses LLM prose only with independent, scoped approval."""
import copy
import json
from unittest.mock import Mock

import pytest
from test_reply_memory import ctx,root,pin,fact_case
from email_system.pipeline_semantics import parse,SemanticError,question_inventory
from email_system import reply_pipeline as pipeline
from email_system.pipeline_decision import build,snapshot
from email_system.rental_requirements import VERSION


@pytest.fixture
def layered(ctx):
    ctx[0].config['REPLY_PIPELINE_ENABLED']=True
    return ctx


def semantic(current,*,intents=None,questions=None,observations=None,extraction=None):
    questions=questions if questions is not None else question_inventory(current)
    intents=intents or [('question' if questions else 'information',current)]
    return {'rental_extraction':extraction or {'intent':'business','updates':[],'questions':questions},
        'understanding':{'intents':[{'type':kind,'certainty':'confirmed','property_ref':'',
            'evidence':{'source_id':'current','quote':quote}} for kind,quote in intents],
            'questions':[{'text':q,'property_ref':'','evidence':{'source_id':'current','quote':q}} for q in questions],
            'observations':observations or []}}


def approved(plan=None,draft=None):
    return {'approved':True,'checks':[{'code':code,'pass':True,'detail':''} for code in sorted(pipeline.CHECKS)],
            'missing_question_texts':[],'issues':[],
            'question_reviews':[{'question_id':q['id'],'topic':q.get('topic'),'focus_quote':q['text'],
                'evidence_quote':q['evidence']['quote'],'handling':{'answer':'answered','clarify':'clarification_requested','defer':'deferred'}[q['disposition']],
                'substantive':q['disposition']!='defer',
                'reply_span':next((a['text'] for a in (draft or {}).get('answers',[]) if a['question_id']==q['id']),''),
                'source_ids':next((a['source_ids'] for a in (draft or {}).get('answers',[]) if a['question_id']==q['id']),[])}
                for q in (plan or {}).get('answers',[]) if q.get('disposition')]}


def compose_fixture(plan):
    answers=[];claims=[];parts=['Hello,'];asks=[]
    for q in plan['answers']:
        text=q['text'].casefold()
        if q.get('disposition')=='defer':
            answers.append({'question_id':q['id'],'text':'','source_ids':[],'kind':'deferred'});continue
        if q.get('disposition')=='clarify':
            ref=q.get('property_ref','');answer=(f'For {ref}, which' if ref else 'Which')+' payment methods do you accept?'
            answers.append({'question_id':q['id'],'text':answer,'source_ids':[],'kind':'clarification'});continue
        if q.get('topic')=='company_name':
            answer='Our company name is '+plan['ledger']['company.legal_name']['value']+'.';refs=['company.legal_name'];kind='supported'
        elif q.get('topic')=='rental_use':
            answer='We need a separate independent office.';refs=['policy.business_purpose'];kind='supported'
        elif q.get('topic')=='lease_term':
            answer='We are flexible on lease length.';refs=['policy.lease_length'];kind='supported'
        elif q.get('topic')=='budget_scope':
            answer='Our monthly budget of USD 5,000 includes NNN, CAM and all mandatory property charges.';refs=['policy.monthly_rent_limit','policy.budget_scope'];kind='supported'
        elif q.get('topic')=='contact_name':
            answer='My name is '+plan['ledger']['policy.contact_name']['value']+'.';refs=['policy.contact_name'];kind='supported'
        elif q.get('topic')=='location':
            answer='We have no fixed city requirement.';refs=['policy.search_area'];kind='supported'
        elif q.get('topic')=='office_size':
            answer='We have no fixed floor-area requirement.';refs=['policy.office_size'];kind='supported'
        elif q.get('topic')=='phone':
            answer='We can continue the rental discussion by email.';refs=['policy.phone_handling'];kind='supported'
        elif q.get('topic')=='deposit_terms':
            answer='We seek a one-month deposit and monthly rent payments.';refs=['policy.deposit_months','policy.prepaid_months'];kind='supported'
        elif 'business' in text:
            answer='We sell on Amazon.';refs=['company.business_activity'];kind='supported'
        elif 'budget' in text:
            answer='Our monthly rent budget is USD 5,000.';refs=['policy.monthly_rent_limit'];kind='supported'
        elif 'website' in text:
            answer='Our company website is '+plan['ledger']['company.website']['value']+'.';refs=['company.website'];kind='supported'
        else:
            answer='We do not have confirmed information about that detail.';refs=[];kind='unknown_or_clarify'
        parts.append(answer);answers.append({'question_id':q['id'],'text':answer,'source_ids':refs,'kind':kind})
        if refs:claims.append({'text':answer,'source_ids':refs,'office':'','certainty':'confirmed'})
    texts={'rental_available':'Is this office available to rent?','independent_office':'Is the office private and independent?',
           'shared_office':'Is this a shared office?','monthly_rent':'What is the total monthly rent?',
           'independent_water_bill':'Can you provide a full separate water bill?',
           'independent_electricity_bill':'Can you provide a full separate electricity bill?'}
    for i,a in enumerate(plan['asks']):
        text=next((v['text'] for v in answers if a.get('question_id')==v['question_id']),None) if a.get('question_id') else None
        text=text or texts.get(a['field'],'Could you clarify the specific pending condition for this office?')
        parts.append(text);asks.append({'ask_id':a['id'],'text':text})
    return {'reply':'\n\n'.join(parts),'answers':answers,'asks':asks,'claims':claims}


def model_for(current,raw=None,*,bad_first=None,reject_review=False):
    calls=[];gen=[0]
    def complete(messages):
        system=messages[0]['content'];calls.append(system)
        if 'This is the UNDERSTANDING stage only' in system:return copy.deepcopy(raw or semantic(current))
        from email_system.semantic_retrieval import RESOLVER
        if system==RESOLVER:
            p=json.loads(messages[1]['content'])
            return {'resolutions':[{'question_id':q['id'],'matches':[],'missing_aspects':[q['text']],
                'needs_clarification':False} for q in p['questions']]}
        if system==pipeline.GENERATOR:
            plan=json.loads(messages[1]['content'])['plan'];draft=compose_fixture(plan);gen[0]+=1
            if bad_first and gen[0]==1:return bad_first(draft,plan)
            return draft
        if system==pipeline.REVIEWER:
            payload=json.loads(messages[1]['content']);value=approved(payload['plan'],payload['draft'])
            if reject_review:value['approved']=False;value['checks'][0]['pass']=False;value['issues']=[{'code':'unsupported_claim','detail':'Cannot establish the claim from the cited facts.'}]
            return value
        raise AssertionError('Unexpected model role')
    return Mock(complete=Mock(side_effect=complete)),calls


def seed_turn(db,aid,cid,current,thread='layered'):
    r=root(aid,thread);pin(db,r,aid,cid)
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,status) VALUES(?,?,?,?,?,'processing')",
        (aid,thread,thread,'broker@example.test',current));db.commit()
    return r


def test_understanding_is_multi_intent_and_keeps_every_question_and_denial():
    text='What is your business? What is your budget? Please call me. Water bills are not separate.'
    raw=semantic(text,intents=[('question','What is your business?'),('phone_request','Please call me.'),('negation','Water bills are not separate.')],
                 questions=['What is your business?'])
    raw['rental_extraction']['intent']='human'
    extraction,out=parse(raw,{'current':text})
    assert {i['type'] for i in out['intents']}=={'question','phone_request','negation'}
    assert len(out['questions'])==3 and extraction['intent']=='business'
    assert all(q['evidence']['quote'] in text for q in out['questions'])


def test_condition_is_not_confirmed_and_does_not_erase_another_offices_confirmation():
    text='Suite A: water bills after approval. Suite B: full separate water bills are available.'
    raw=semantic(text,observations=[{'kind':'conditional_promise','field':'independent_water_bill','certainty':'confirmed',
        'property_ref':'Suite A','value':True,'condition':'after approval',
        'evidence':{'source_id':'current','quote':'Suite A: water bills after approval.'}}])
    update={'field':'independent_water_bill','value':True,'source_id':'current','evidence':text,'correction':False}
    raw['rental_extraction']['offices']=[{'reference':r,'source_id':'current','evidence':text,
        'extraction':{'intent':'business','updates':[copy.deepcopy(update)],'questions':[]}} for r in ('Suite A','Suite B')]
    extraction,out=parse(raw,{'current':text})
    assert out['observations'][0]['certainty']=='unconfirmed'
    assert not extraction['offices'][0]['extraction']['updates']
    assert extraction['offices'][1]['extraction']['updates']


def test_every_inference_requires_literal_evidence_and_old_questions_are_not_current():
    text='The rent is USD 2500 per month.'
    raw=semantic(text)
    raw['understanding']['intents'][0]['evidence']['quote']='The rent is free.'
    with pytest.raises(SemanticError):parse(raw,{'current':text})
    raw=semantic(text,questions=['What is your business?'])
    raw['understanding']['questions'][0]['evidence']={'source_id':'history_1','quote':'What is your business?'}
    with pytest.raises(SemanticError):parse(raw,{'current':text,'history_1':'What is your business?'})


def test_question_inventory_does_not_turn_a_link_query_string_into_a_question():
    assert not question_inventory('Brochure: https://listing.test/office?id=123&suite=A')


def test_confirmed_quote_change_is_not_lost_if_compatibility_extraction_omits_it():
    text='The total rent is now USD 2800 per month.'
    observation={'kind':'quote_change','field':'monthly_rent','certainty':'confirmed','property_ref':'',
        'value':{'amount':2800,'currency':'USD','period':'month'},'condition':'','evidence':{'source_id':'current','quote':text}}
    raw=semantic(text,observations=[observation]);extraction,_=parse(raw,{'current':text})
    assert extraction['updates'][0]['correction'] is True
    assert extraction['updates'][0]['value']['amount']==2800


def test_real_application_runs_understanding_generation_and_independent_review(layered,monkeypatch):
    app,db,ids,companies=layered
    current='What is your business? What is your budget?'
    r=seed_turn(db,ids[0],companies[0],current)
    client,calls=model_for(current)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'layered','',current,[])
    assert result['action']=='send_email' and result['reply_pipeline']['approved']
    assert 'We sell on Amazon.' in result['reply'] and 'USD 5,000' in result['reply']
    assert calls[-1]==pipeline.REVIEWER and sum(s==pipeline.GENERATOR for s in calls)==1
    assert len(result['reply_pipeline']['understanding']['questions'])==2
    assert not result['reply_pipeline']['decision']['permissions']['pay']
    row=db.execute('SELECT * FROM reply_pipeline_audits WHERE id=?',(result['reply_pipeline']['audit_id'],)).fetchone()
    assert row['status']=='approved'
    pipeline.verify_wire(app,db,{'auto_submitted':True,'account_id':ids[0],'recipients':'Broker <broker@example.test>',
        'body':result['reply'],'_reply_pipeline_audit_id':row['id']})


def test_fabricated_amount_is_repaired_before_semantic_approval(layered,monkeypatch):
    app,db,ids,companies=layered;current='What is your budget?';r=seed_turn(db,ids[0],companies[0],current)
    def bad(draft,plan):
        draft['reply']=draft['reply'].replace('5,000','90,000')
        return draft
    client,calls=model_for(current,bad_first=bad)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'layered','',current,[])
    assert result['reply_pipeline']['approved'] and '90,000' not in result['reply']
    assert len(result['reply_pipeline']['audit']['attempts'])==2
    assert 'unsupported_number' in result['reply_pipeline']['audit']['attempts'][0]['deterministic_errors']


def test_unresolved_semantic_review_goes_to_exception_handling_and_sends_nothing(layered,monkeypatch):
    app,db,ids,companies=layered;current='What is your business?';r=seed_turn(db,ids[0],companies[0],current)
    client,calls=model_for(current,reject_review=True)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'layered','',current,[])
    assert result['action']=='handoff' and not result['reply']
    assert result['reply_pipeline']['status']=='held'
    assert sum(s==pipeline.GENERATOR for s in calls)==2
    assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()


def test_signature_or_body_changes_and_context_changes_cannot_bypass_wire_review(layered,monkeypatch):
    app,db,ids,companies=layered;current='What is your business?';r=seed_turn(db,ids[0],companies[0],current)
    client,_=model_for(current);monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    from email_system.mailer import PermanentDeliveryError
    result=run_turn(app,db,r,'layered','',current,[])
    job={'auto_submitted':True,'account_id':ids[0],'recipients':'broker@example.test','body':result['reply'],
         '_reply_pipeline_audit_id':result['reply_pipeline']['audit_id']}
    with pytest.raises(PermanentDeliveryError):pipeline.verify_wire(app,db,{**job,'body':job['body']+' We will pay USD 9000.'})
    with pytest.raises(PermanentDeliveryError):pipeline.verify_wire(app,db,{**job,'recipients':'someone@example.test'})
    db.execute("UPDATE company_profiles SET profile_json='{}' WHERE id=?",(companies[0],))
    with pytest.raises(RuntimeError):pipeline.verify_wire(app,db,job)


def test_no_actually_sent_question_is_inferred_from_an_unsent_draft():
    from email_system.pipeline_decision import interpretation_context
    context=interpretation_context({},[{'speaker':'assistant','text':'Can you send all bills?','delivered':False},
        {'speaker':'assistant','text':'Can you provide a video?'},
        {'speaker':'assistant','text':'What is the monthly rent?','delivered':True}])
    assert [q['text'] for q in context['actually_sent_questions']]==['What is the monthly rent?']


def test_citations_cannot_cross_offices_or_upgrade_conditional_or_old_quotes():
    plan={'stop_contact':False,'answers':[],'asks':[], 'ledger':{
        'room_a':{'kind':'office','office':'A','value':2500,'certainty':'unconfirmed','freshness':'historical_report'}}}
    draft={'reply':'The new rent is 2500.','answers':[],'asks':[],
        'claims':[{'text':'The new rent is 2500.','source_ids':['room_a'],'office':'B','certainty':'confirmed'}]}
    errors=pipeline.lint(draft,plan)
    assert {'cross_office_claim','uncertain_as_confirmed','stale_quote_as_new'}<=set(errors)


def test_reviewer_must_pass_all_checks_not_just_claim_approved():
    assert not pipeline.review_result({'approved':True,'checks':[],'issues':[],'missing_question_texts':[]})['approved']
    value=approved();value['missing_question_texts']=['What is your business?']
    assert not pipeline.review_result(value)['approved']


def test_known_answers_precede_new_questions_and_unapproved_questions_fail():
    plan={'stop_contact':False,'ledger':{'b':{'kind':'policy','office':'','value':5000,'certainty':'confirmed','freshness':'current_authority'}},
        'answers':[{'id':'q1','company_only_sources':False,'answer_kind':'supported'}],
        'asks':[{'id':'ask1','required':True}]}
    draft={'reply':'What is the rent? Our budget is 5000.','answers':[{'question_id':'q1','text':'Our budget is 5000.','source_ids':['b'],'kind':'supported'}],
        'asks':[{'ask_id':'ask1','text':'What is the rent?'}],'claims':[]}
    assert 'questions_before_answers' in pipeline.lint(draft,plan)
    draft['asks'][0]['ask_id']='invented'
    assert 'unapproved_question' in pipeline.lint(draft,plan)
