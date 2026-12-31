"""Closed-loop tests use independently labelled legacy questions and synthetic mail."""
import copy
import itertools
import json
from pathlib import Path
from unittest.mock import Mock
import pytest
from test_reply_memory import ctx
from test_layered_replies import layered,semantic,seed_turn,model_for,approved,compose_fixture
from email_system.pipeline_semantics import parse
from email_system.question_loop import confirm_delivery,review_checks
from email_system import reply_pipeline as pipeline

CASES=json.loads((Path(__file__).parent/'fixtures/atomic_question_cases.json').read_text(encoding='utf-8'))
FIVE='Please confirm your company name, intended use, budget, lease term and payment method?'


@pytest.mark.parametrize('case',CASES,ids=lambda c:c['id'])
def test_legacy_and_synthetic_atomic_inventory(case):
    _,out=parse(semantic(case['body']),{'current':case['body']})
    assert [q['topic'] for q in out['questions']]==case['topics']
    assert len({q['id'] for q in out['questions']})==len(case['topics'])
    assert all(q['text'] in q['evidence']['quote'] and q['evidence']['quote'] in case['body'] for q in out['questions'])


@pytest.mark.parametrize('parts',list(itertools.islice(itertools.permutations(['company name','intended use','budget','lease term','payment method']),24)))
def test_compound_order_does_not_change_five_independent_questions(parts):
    body='Could you confirm '+', '.join(parts)+'?'
    _,out=parse(semantic(body,questions=[body]),{'current':body})
    assert len(out['questions'])==5
    assert {q['topic'] for q in out['questions']}=={'company_name','rental_use','budget','lease_term','payment_method'}


def run(layered,monkeypatch,body=FIVE,client=None):
    app,db,ids,companies=layered;r=seed_turn(db,ids[0],companies[0],body)
    if client is None:client,_=model_for(body)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    return run_turn(app,db,r,'layered','',body,[])


def test_five_question_loop_has_five_sources_and_real_statuses(layered,monkeypatch):
    result=run(layered,monkeypatch)
    assert result['action']=='send_email'
    rows=result['reply_pipeline']['question_loop']
    assert len(rows)==5 and [r['status'] for r in rows]==['ready']*4+['pending_clarification']
    assert 'Company 1 LLC' in result['reply'] and '5,000' in result['reply']
    assert 'Which payment methods do you accept?' in result['reply']
    assert 'uncertain' not in result['reply'].casefold() and 'not confirmed' not in result['reply'].casefold()
    assert len(result['reply_pipeline']['audit']['attempts'][-1]['semantic_review']['question_reviews'])==5


def test_unreliable_facts_are_omitted_and_never_marked_answered(layered,monkeypatch):
    result=run(layered,monkeypatch,'What are your company name, budget, headcount and EIN?')
    rows=result['reply_pipeline']['question_loop']
    assert [r['status'] for r in rows]==['ready','ready','pending_human','pending_human']
    assert all(not r['reply_span'] and not r['source_ids'] for r in rows[2:])
    assert 'EIN' not in result['reply'] and 'headcount' not in result['reply']
    assert '5,000' in result['reply'] and 'Company 1 LLC' in result['reply']


def test_known_answer_cannot_be_replaced_by_vague_flexibility(layered,monkeypatch):
    def vague(draft,plan):
        answer=next(a for a in draft['answers'] if a['question_id']==next(q['id'] for q in plan['answers'] if q['topic']=='budget'))
        old=answer['text'];draft['reply']=draft['reply'].replace(old,'We are flexible.');answer['text']='We are flexible.'
        for claim in draft['claims']:
            if claim['text']==old:claim['text']='We are flexible.'
        return draft
    client,_=model_for(FIVE,bad_first=vague)
    result=run(layered,monkeypatch,client=client)
    assert result['reply_pipeline']['approved'] and len(result['reply_pipeline']['audit']['attempts'])==2
    assert 'atomic_answer_missing_specific_budget' in result['reply_pipeline']['audit']['attempts'][0]['deterministic_errors']


def test_auditor_cannot_approve_one_review_for_five_questions(layered,monkeypatch):
    def complete(messages):
        if 'UNDERSTANDING stage only' in messages[0]['content']:return semantic(FIVE)
        payload=json.loads(messages[1]['content'])
        if messages[0]['content']==pipeline.GENERATOR:return compose_fixture(payload['plan'])
        value=approved(payload['plan'],payload['draft']);value['question_reviews']=value['question_reviews'][:1];return value
    result=run(layered,monkeypatch,client=Mock(complete=complete))
    assert result['action']=='handoff' and not result['reply']
    assert all(r['status']=='pending_review' for r in result['reply_pipeline']['question_loop'])


def test_question_cannot_borrow_another_questions_fact(layered,monkeypatch):
    def wrong(draft,plan):
        answer=next(a for a in draft['answers'] if a['question_id']==next(q['id'] for q in plan['answers'] if q['topic']=='budget'))
        answer['source_ids']=['company.legal_name'];return draft
    client,_=model_for(FIVE,bad_first=wrong)
    result=run(layered,monkeypatch,client=client)
    assert 'atomic_answer_without_its_own_confirmed_facts' in result['reply_pipeline']['audit']['attempts'][0]['deterministic_errors']
    assert result['reply_pipeline']['approved']


def test_actual_delivery_is_required_before_answered_status(layered,monkeypatch):
    result=run(layered,monkeypatch);app,db,ids,_=layered
    db.execute('UPDATE auto_reply_messages SET reply_body=? WHERE account_id=?',(result['reply'],ids[0]))
    for status in ('processing','uncertain'):
        db.execute('UPDATE auto_reply_messages SET status=? WHERE account_id=?',(status,ids[0]))
        confirm_delivery(db,ids[0],message_key='layered')
        assert pipeline.last_report(db,ids[0],'layered')['question_loop'][0]['status']=='ready'
    db.execute("UPDATE auto_reply_messages SET status='replied' WHERE account_id=?",(ids[0],))
    confirm_delivery(db,ids[0],message_key='layered')
    rows=pipeline.last_report(db,ids[0],'layered')['question_loop']
    assert [r['status'] for r in rows]==['answered']*4+['pending_clarification']
    assert all(r['delivery']=='accepted' for r in rows)


def test_independent_original_evidence_is_mandatory(layered,monkeypatch):
    result=run(layered,monkeypatch);report=result['reply_pipeline'];plan=report['decision'];draft=compose_fixture(plan)
    review=approved(plan,draft);review['question_reviews'][0]['evidence_quote']='not present in the original'
    assert 'atomic_review_invalid_original_evidence' in review_checks(review,plan,draft,FIVE)
    review=approved(plan,draft);review['question_reviews'][0]['topic']='budget'
    assert 'atomic_review_topic_mismatch' in review_checks(review,plan,draft,FIVE)
    review=approved(plan,draft);review['question_reviews'][0]['source_ids'].append('company.business_activity')
    assert not review_checks(review,plan,draft,FIVE)


def test_reviewer_discovers_an_additional_unknown_question_and_regenerates(layered,monkeypatch):
    body=FIVE[:-1]+', and insurance coverage?';reviews=[0]
    def complete(messages):
        if 'UNDERSTANDING stage only' in messages[0]['content']:return semantic(body)
        payload=json.loads(messages[1]['content'])
        from email_system.semantic_retrieval import RESOLVER
        if messages[0]['content']==RESOLVER:
            return {'resolutions':[{'question_id':q['id'],'matches':[],'missing_aspects':[q['text']],
                'needs_clarification':False} for q in payload['questions']]}
        if messages[0]['content']==pipeline.GENERATOR:return compose_fixture(payload['plan'])
        value=approved(payload['plan'],payload['draft']);reviews[0]+=1
        if reviews[0]==1:value.update(approved=False,missing_question_texts=['insurance coverage'])
        return value
    result=run(layered,monkeypatch,body,Mock(complete=complete))
    assert result['reply_pipeline']['approved'] and len(result['reply_pipeline']['question_loop'])==6
    assert result['reply_pipeline']['question_loop'][-1]['status']=='pending_human'
    assert len(result['reply_pipeline']['audit']['attempts'])==2
    assert 'insurance' not in result['reply']


def test_mixed_compound_and_atomic_model_output_does_not_duplicate_business_question():
    body='Who am I communicating with and what type of business do you have?'
    raw=semantic(body,questions=[body,'what type of business do you have?'])
    raw['understanding']['questions'][0].update(topic='company_name',normalized_question='Who is the person or company?')
    raw['understanding']['questions'][1].update(topic='business_activity',normalized_question='What business does the company conduct?')
    _,out=parse(raw,{'current':body})
    assert [q['topic'] for q in out['questions']]==['contact_name','business_activity']
    assert out['questions'][1]['normalized_question']=='公司主营业务'


@pytest.mark.parametrize('body',[
    'Please provide:\n- Company name\n- Intended use\n- Budget\n- Lease term\n- Payment method',
    'Who is the legal entity, what will the office be used for, how much can you spend monthly, for how many months, and how do you pay?',
])
def test_bullets_and_paraphrases_are_still_five_independent_questions(body):
    _,out=parse(semantic(body),{'current':body})
    assert [q['topic'] for q in out['questions']]==['company_name','rental_use','budget','lease_term','payment_method']


@pytest.mark.parametrize('case',CASES[:15],ids=lambda c:'flow-'+c['id'])
def test_legacy_questions_run_through_full_offline_reply_loop(layered,monkeypatch,case):
    result=run(layered,monkeypatch,case['body'])
    assert result['reply_pipeline']['approved']
    assert len(result['reply_pipeline']['question_loop'])==len(case['topics'])
    assert all(q['status']!='answered' for q in result['reply_pipeline']['question_loop'])
    assert 'we are unsure' not in result['reply'].casefold()


def test_already_supplied_payment_options_are_not_asked_again():
    from email_system.question_loop import decisions
    q={'id':'q1','topic':'payment_method','text':'How do you pay?','property_ref':'Suite A','evidence':{'source_id':'current','quote':'How do you pay?'}}
    facts={'office.a.rent_payment_methods':{'kind':'office','office':'a','value':['wire','check'],'certainty':'confirmed'}}
    answers,asks=decisions([q],facts,[{'id':'a','reference':'Suite A'}])
    assert answers[0]['status']=='pending_human' and not asks


def test_server_may_link_real_clarification_but_must_never_fill_a_known_answer(layered,monkeypatch):
    def omit_nonanswers(draft,plan):
        draft['answers']=[a for a in draft['answers'] if a['kind']=='supported'];return draft
    client,_=model_for(FIVE,bad_first=omit_nonanswers)
    result=run(layered,monkeypatch,client=client)
    assert result['reply_pipeline']['approved']
    attempt=result['reply_pipeline']['audit']['attempts'][0]
    assert attempt['server_compiled_nonanswers']==['q5'] and attempt['semantic_review']['question_reviews'][-1]['handling']=='clarification_requested'
    from email_system.question_loop import compile_nonanswers
    draft={'reply':result['reply'],'answers':[],'asks':[]}
    filled=compile_nonanswers(draft,result['reply_pipeline']['decision'])
    assert not filled and not draft['answers']


@pytest.mark.parametrize('field,value,expected',[
    ('source_ids',[{'wrong':'not an ID'}],'unknown_answer_source'),
    ('question_id',['q1'],'unknown_question'),
    ('text',['not a string'],'missing_answer_span'),
])
def test_malformed_model_citations_are_repaired_instead_of_crashing(layered,monkeypatch,field,value,expected):
    def malformed(draft,plan):
        draft['answers'][0][field]=value;return draft
    client,_=model_for(FIVE,bad_first=malformed)
    result=run(layered,monkeypatch,client=client)
    assert result['reply_pipeline']['approved'] and len(result['reply_pipeline']['audit']['attempts'])==2
    assert expected in result['reply_pipeline']['audit']['attempts'][0]['deterministic_errors']
