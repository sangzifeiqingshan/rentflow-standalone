"""Independent office, indoor/outdoor filming and autonomous compensation replies."""
import copy
import json
from unittest.mock import Mock

import pytest

from email_system.db import get_db
from email_system.rental_requirements import (
    VERSION, QUESTIONS, RequirementsError, apply_extraction, opening, plan, reply_for, upgrade_state,
)
from email_system.rental_application import run_turn, save_projection, contact_cases, application_queue, claim
from test_rental_application import complete_state, full_extraction, extraction, system


def test_contact_only_opening_does_not_invent_a_listing():
    text=opening({'agent_name':'Example Broker'})
    assert 'have or represent any suitable spaces' in text
    assert 'your listing' not in text and 'the premises in your listing' not in text
    assert 'independent commercial office' in text


def test_nonshared_does_not_by_itself_prove_an_independent_office():
    state=complete_state();state['facts'].pop('independent_office')
    assert 'independent_office' in plan(state)['missing']
    state['facts']['independent_office']={'value':False}
    assert plan(state)['status']=='not_suitable'


@pytest.mark.parametrize('field',['walkthrough_video','exterior_video','door_sign_video'])
def test_all_three_content_requirements_are_separate(field):
    state=complete_state();state['facts'].pop(field)
    assert field in plan(state)['missing']


def test_a_generic_video_or_indoor_company_sign_does_not_prove_outdoor_content():
    body='We can record a video of the office.'
    for field in ['walkthrough_video','exterior_video','door_sign_video']:
        state=apply_extraction({},extraction(field,True,body),{'current':body},'m1')
        assert field not in state['facts']
    body='We can print your company name as a sign inside the office entrance and film a video.'
    state=apply_extraction({},extraction('door_sign_video',True,body),{'current':body},'m1')
    assert 'door_sign_video' not in state['facts']
    assert 'no indoor company-name video' in QUESTIONS['door_sign_video']


def test_one_outdoor_clip_may_cover_both_exterior_and_outdoor_sign():
    body='We can print your company name as a sign outside at the entrance and record the sign and exterior condition in one outdoor video.'
    raw={'intent':'business','questions':[],'updates':[
        extraction(field,True,body)['updates'][0] for field in ['exterior_video','door_sign_video']]}
    state=apply_extraction({},raw,{'current':body},'m1')
    assert state['facts']['exterior_video']['value'] and state['facts']['door_sign_video']['value']


def test_v1_two_video_fee_does_not_cover_new_exterior_video():
    state=complete_state()
    state['facts']['video_fee']['value']['items'][0]['scope']='both'
    assert 'video_fee' in plan(state)['missing']
    body='Both videos are free.'
    fee={'items':[{'scope':'both','amount':0,'currency':'','unit':'','quote':body}]}
    with pytest.raises(RequirementsError):
        apply_extraction({},extraction('video_fee',fee,body),{'current':body},'m2')


def test_partial_fee_quotes_merge_across_messages_and_preserve_both_sources():
    q1='The indoor video costs USD 20 per video.'
    q2='The exterior video costs USD 30 per video.'
    state={}
    for key,scope,amount,quote in [('m1','walkthrough',20,q1),('m2','exterior',30,q2)]:
        fee={'items':[{'scope':scope,'amount':amount,'currency':'USD','unit':'per video','quote':quote}]}
        state=apply_extraction(state,extraction('video_fee',fee,quote),{'current':quote},key)
    entry=state['facts']['video_fee']
    assert len(entry['value']['items'])==2 and not state['conflicts']
    assert q1 in entry['evidence'] and q2 in entry['evidence']


def test_three_item_quote_and_combined_outdoor_quote_do_not_double_count():
    indoor='Indoor filming costs USD 10 one time.'
    outdoor='Exterior and company-name filming together cost USD 20 one time.'
    fee={'items':[
        {'scope':'walkthrough','amount':10,'currency':'USD','unit':'one time','quote':indoor},
        {'scope':'exterior_door_sign','amount':20,'currency':'USD','unit':'one time','quote':outdoor}]}
    body=indoor+' '+outdoor
    state=complete_state();state['facts'].pop('video_fee')
    state=apply_extraction(state,extraction('video_fee',fee,body),{'current':body},'m1')
    assert plan(state)['status']=='ready_for_application'
    fee['items'].append({'scope':'exterior','amount':20,'currency':'USD','unit':'one time','quote':outdoor})
    with pytest.raises(RequirementsError):
        apply_extraction({},extraction('video_fee',fee,body),{'current':body},'m2')


def reluctant_outdoor_state():
    state=complete_state();state['facts']['exterior_video']['value']=False
    state['facts']['video_fee']['value']['items'][0]['scope']='walkthrough_door_sign'
    state['facts']['video_fee']['value']['items'][0]['quote']='Indoor and company-name filming are free.'
    return state


def test_first_service_refusal_negotiates_instead_of_handing_off():
    state=reluctant_outdoor_state();decision=plan(state);text=reply_for(state,decision)
    assert decision['status']=='collecting' and decision['negotiation_fields']==['exterior_video']
    assert 'compensate' in text and 'negotiable' in text and 'amount' in text
    assert '1000' not in text and 'our team' not in text


def test_paid_agreement_changes_a_refused_service_without_erasing_other_prices():
    state=reluctant_outdoor_state()
    state.update(last_asked_fields=['exterior_video'],last_negotiation_fields=['exterior_video'])
    body='Yes, we can record the outdoor video for USD 25 per video.'
    fee={'items':[{'scope':'exterior','amount':25,'currency':'USD','unit':'per video','quote':body}]}
    raw=extraction('exterior_video',True,body)
    raw['updates']+=extraction('video_fee',fee,body)['updates']
    state=apply_extraction(state,raw,{'current':body},'m2')
    assert not state['conflicts']
    assert len(state['facts']['video_fee']['value']['items'])==2
    assert plan(state)['status']=='ready_for_application'
    assert 'payment' in reply_for(state,plan(state)).lower()


def test_only_a_confirmed_refusal_of_paid_work_ends_negotiation():
    state=reluctant_outdoor_state()
    raw=extraction('exterior_video',False,'No')
    unasked=apply_extraction(state,raw,{'current':'No'},'m2')
    assert plan(unasked).get('negotiation_fields')==['exterior_video']
    state.update(last_asked_fields=['exterior_video'],last_negotiation_fields=['exterior_video'])
    refused=apply_extraction(state,raw,{'current':'No'},'m2')
    assert plan(refused)['status']=='review_required'
    assert not plan(refused).get('negotiation_fields')


def test_known_questions_are_answered_automatically_without_company_profile():
    state=complete_state();state['facts'].pop('video_fee')
    state['questions']=['What is your budget?','How long is the lease term?',
                        'Do you need indoor or outdoor company-name video?', 'Can we negotiate a filming fee?']
    text=reply_for(state,plan(state))
    assert 'USD 5,000' in text and 'flexible on lease length' in text
    assert 'not indoors' in text and 'One outdoor clip' in text
    assert 'negotiating compensation' in text
    assert 'Our team will confirm any company documents' not in text
    state['questions']=['What is your company address?']
    answer=reply_for(state,plan(state))
    assert 'Company-specific legal details' in answer
    assert 'credit guarantee' not in answer


def test_v1_ready_cases_are_not_silently_approved_for_new_requirements(system):
    old=complete_state();old['workflow_version']='rental-application-v1'
    old['facts'].pop('independent_office');old['facts'].pop('exterior_video')
    old['facts']['video_fee']['value']['items'][0]['scope']='both'
    upgraded=upgrade_state(old)
    assert upgraded['workflow_version']==VERSION
    assert upgraded['facts']['monthly_rent']['value']['amount']==5000
    assert plan(upgraded)['status']=='collecting'
    with system.state.runtime.context():
        db=get_db();save_projection(db,'mail:1:thread-1','m1','P1',1,old,
             {'status':'ready_for_application','missing':[],'next_fields':[],'review_reasons':[]});db.commit()
        case=contact_cases(db,1,'agent@example.com')[0]
        assert case['status']=='collecting' and '室外实况视频' in case['missing_labels']
        assert application_queue(db)==[]
        with pytest.raises(RequirementsError):claim(db,case['id'],'Operator')


@pytest.mark.parametrize('submitted',[False,True])
def test_unsent_compensation_draft_cannot_make_no_a_final_paid_refusal(system,monkeypatch,submitted):
    body,raw=full_extraction()
    old='We can record an outdoor video of the premises and surroundings.'
    refused='Recording the outdoor video is too much hassle.'
    body=body.replace(old,refused)
    for update in raw['updates']:
        if update['field']=='exterior_video':update.update(value=False,evidence=refused)
    # Other filming is explicitly free; no exterior price has yet been agreed.
    old_fee='Indoor, outdoor and outdoor company-name filming are all free.'
    quote='Indoor and outdoor company-name filming are free.'
    body=body.replace(old_fee,quote)
    for update in raw['updates']:
        if update['field']=='video_fee':
            update['evidence']=quote;update['value']={'items':[{'scope':'walkthrough_door_sign','amount':0,'currency':'','unit':'','quote':quote}]}
    model=Mock(side_effect=[raw,extraction('exterior_video',False,'No')])
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    with system.state.runtime.context():
        db=get_db();first=run_turn(system.state.runtime,db,'mail:1:thread-1','m1','P1',body,[])
        assert first['requirements']['negotiation_fields']==['exterior_video']
        history=[{'speaker':'assistant','text':first['reply']}] if submitted else []
        second=run_turn(system.state.runtime,db,'mail:1:thread-1','m2','P1','No',history)
        assert second['application_status']==('review_required' if submitted else 'collecting')
        assert second['handoff_after_send'] is submitted
