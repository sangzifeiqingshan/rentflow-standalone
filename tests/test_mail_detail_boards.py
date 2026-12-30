"""Read-only detail boards: evidence, branches and mailbox/office isolation."""
import copy
import json

import pytest
from fastapi.testclient import TestClient

from email_system import create_app
from email_system.db import get_db
from email_system.rental_board import pending_board
from email_system.rental_branches import branch_groups
from email_system.rental_requirements import plan
from email_system.reply_details import detail_page
from email_system.rentflow_progress import apply_turn
from test_company_library import account
from test_fastapi_frontend import login
from test_rental_application import complete_state
from test_reply_workflow_updates import message


@pytest.fixture
def runtime():
    return create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,
        'RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False})


def branch_case():
    state=complete_state()
    return {'requirements':[{'field':key,'value':item['value'],'confirmed':True,
        'evidence':item['evidence'],'conflict':False} for key,item in state['facts'].items()],
        'conditions':{},'automation':{},'outcome':'','outcome_note':''}


def path(board,stage,key):
    group=next(g for g in board[stage] if g['key']==key)
    return {option['key'] for option in group['options'] if option['active']}


def field(case,key):
    return next(f for f in case['requirements'] if f['field']==key)


def test_confirmed_conditions_do_not_claim_receipt_submission_payment_or_tenancy():
    case=branch_case();before=copy.deepcopy(case);groups=branch_groups(case)
    assert path(groups,'quote','monthly_rent')=={'within'}
    assert path(groups,'rental_guarantee','lease_form')=={'sublease'}
    assert path(groups,'rental_guarantee','office')=={'independent'}
    assert path(groups,'services','video_fee')=={'free'}
    assert path(groups,'services','mail_fee')=={'charged'}
    assert path(groups,'application','application')=={'pending'}
    assert path(groups,'outcome','outcome')=={'pending'}
    assert case==before


@pytest.mark.parametrize('amount,currency,period,expected',[
    (5000,'USD','month','within'),(5001,'USD','month','negotiate'),
    (50,'USD','sqft/year','pending'),(2000,'EUR','month','pending'),
    (None,'USD','month','pending'),('2000','USD','month','pending'),
    (float('nan'),'USD','month','pending'),(-10,'USD','month','pending'),
])
def test_rent_branch_requires_finite_total_usd_monthly_quote(amount,currency,period,expected):
    case=branch_case();field(case,'monthly_rent')['value']={'amount':amount,'currency':currency,'period':period}
    assert path(branch_groups(case),'quote','monthly_rent')=={expected}


@pytest.mark.parametrize('key,stage,group',[
    ('monthly_rent','quote','monthly_rent'),('deposit_one_pay_one','quote','deposit'),
    ('independent_office','rental_guarantee','office'),('sublease_allowed','rental_guarantee','lease_form'),
    ('independent_water_bill','bills','independent_water_bill'),('walkthrough_video','video','walkthrough_video'),
    ('door_sign_video','door_sign','door_sign_video'),('video_fee','services','video_fee'),
])
@pytest.mark.parametrize('reason',['conflict','reask'])
def test_unresolved_facts_never_highlight_a_confirmed_path(key,stage,group,reason):
    case=branch_case()
    if reason=='conflict':field(case,key)['conflict']=True
    else:case['reask_fields']=[key]
    case['automation']['accepted_service_quotes']={'video_fee':{'total_usd':0}}
    assert path(branch_groups(case),stage,group)=={'pending'}


def test_conditions_refusals_and_recorded_fee_acceptance_have_distinct_paths():
    case=branch_case();case['conditions']['independent_water_bill']={'evidence':'Only after application'}
    groups=branch_groups(case)
    assert path(groups,'bills','independent_water_bill')=={'conditional'}
    field(case,'door_sign_video')['value']=False
    assert path(branch_groups(case),'door_sign','door_sign_video')=={'negotiate'}
    case['_branch_state']={'negotiation_refusals':{'door_sign_video':{'evidence':'Not even if paid'}}}
    assert path(branch_groups(case),'door_sign','door_sign_video')=={'alternative'}
    case['automation']['accepted_service_quotes']={'mail_fee':{'total_usd':20}}
    assert path(branch_groups(case),'services','mail_fee')=={'agreed'}
    assert path(branch_groups(case),'outcome','outcome')=={'pending'}


@pytest.mark.parametrize('auto,expected',[
    ({'phase':'awaiting_application_configuration'},'configuration'),
    ({'phase':'application_preparing'},'preparing'),
    ({'phase':'application_sent','application_delivered':True},'sent'),
])
def test_application_branch_uses_saved_automation_progress(auto,expected):
    case=branch_case();case['automation']=auto
    assert path(branch_groups(case),'application','application')=={expected}
    assert path(branch_groups(case),'outcome','outcome')=={'pending'}


@pytest.mark.parametrize('outcome,application,result',[
    ('submitted','sent','pending'),('leased','completed','leased'),('lost','pending','lost'),
])
def test_recorded_outcomes_remain_distinct_from_conditions_and_submission(outcome,application,result):
    case=branch_case();case['outcome']=outcome;case['outcome_note']='Saved outcome evidence'
    groups=branch_groups(case)
    assert path(groups,'application','application')=={application}
    assert path(groups,'outcome','outcome')=={result}
    assert groups['outcome'][0]['evidence']=='Saved outcome evidence'


def test_pending_archive_and_human_reply_with_automatic_subject(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid')
        ident=message(db,aid,body='Do you have a preferred location?',status='retrying',subject='Automatic reply: office')
        msg=detail_page(runtime,ident);board=msg['boards'][0]
        assert msg['review_label']=='业务来信 · 可跟进' and board['provisional']
        assert board['progress']['progress_percent']==0 and not board['progress']['case_id']
        assert all(stage['status']=='pending' for stage in board['stages'])
        assert board['progress']['next_item']==board['progress']['current_stage']
        assert len(board['stage_definitions'])==8 and len(board['stage_branches'])==8
        bounce=message(db,aid,sender='mailer-daemon@sample.invalid',subject='Delivery Status Notification')
        msg=detail_page(runtime,bounce);msg['resources']['status']='failed'
        board=pending_board(db,msg)
        assert board['title']=='邮件处理看板' and board['progress']['progress_percent'] is None
        assert [s[0] for s in board['stage_definitions']]==['received','archive','resources']
        assert board['stages'][-1]['status']=='blocked'
        assert db.execute('SELECT COUNT(*) n FROM rental_application_cases').fetchone()['n']==0
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0


def save_case(db,aid,key,office,recipient='agent@sample.invalid'):
    state=complete_state()
    if office=='Office B':
        state['facts']['door_sign_video']['value']=False
        state['negotiation_refusals']={'door_sign_video':{'evidence':'No, even if paid'}}
    db.execute('''INSERT INTO rental_application_cases
        (conversation_key,account_id,recipient,property_id,office_reference,state_json,plan_json,version,last_message_key)
        VALUES(?,?,?,?,?,?,?,1,'m')''',(key,aid,recipient,office,office,json.dumps(state),json.dumps(plan(state))))


def test_detail_preserves_exact_mail_and_isolates_offices_mailboxes_and_contacts(runtime,monkeypatch):
    monkeypatch.setattr('email_system.reply_details.fetch_original',lambda *a:pytest.fail('detail must not read live IMAP'))
    with runtime.context():
        db=get_db();a=account(db,'one@sample.invalid');b=account(db,'two@sample.invalid')
        one=message(db,a,body='Exact first original',subject='Office A',status='uncertain')
        two=message(db,a,body='Exact second original',subject='Office B',status='retrying')
        db.execute('UPDATE auto_reply_messages SET reply_body=? WHERE id=?',('Saved but unconfirmed reply',one))
        for aid,key,office,peer in [(a,'mail:1:a','Office A','agent@sample.invalid'),
            (a,'mail:1:b','Office B','agent@sample.invalid'),(b,'mail:2:c','Other mailbox','agent@sample.invalid'),
            (a,'mail:1:d','Other contact','other@sample.invalid')]:
            save_case(db,aid,key,office,peer)
        db.commit();changes=db.execute('SELECT total_changes() n').fetchone()['n']
        first=detail_page(runtime,one);second=detail_page(runtime,two)
        assert db.execute('SELECT total_changes() n').fetchone()['n']==changes
        assert first['question']=='Exact first original' and second['question']=='Exact second original'
        assert first['status']=='uncertain' and first['reply_body']=='Saved but unconfirmed reply'
        assert first['business_category']=='delivery_check'
        assert {m['id'] for m in first['history']}=={one,two}
        boards={board['progress']['property_id']:board for board in first['boards']}
        assert set(boards)=={'Office A','Office B'}
        assert path(boards['Office A']['stage_branches'],'door_sign','door_sign_video')=={'provided'}
        assert path(boards['Office B']['stage_branches'],'door_sign','door_sign_video')=={'alternative'}
        assert all(not board.get('provisional') for board in boards.values())


def test_legacy_board_restores_saved_artifact_branches_without_duplicates_or_writes(runtime):
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid')
        ident=message(db,aid,body='Office details',subject='Office',status='retrying')
        save_case(db,aid,'case:current','Office A')
        for key in ['case:current','case:historical']:
            apply_turn(db,{'conversation_key':key,'account_id':aid,'recipient':'agent@sample.invalid',
                'message_key':'m1','turn_version':1,'property_id':'Historical office',
                'statuses':{'quote':'completed','rental':'completed','bills':'in_progress'},'facts':{'rental':True},
                'artifact_hints':[{'artifact_type':'utility_bill','status':'in_progress','branch':'tip_negotiating',
                    'evidence':'Water bill service fee under discussion'}]})
        db.commit();changes=db.execute('SELECT total_changes() n').fetchone()['n']
        boards=detail_page(runtime,ident)['boards']
        assert db.execute('SELECT total_changes() n').fetchone()['n']==changes
        assert len(boards)==2 and len({b['progress']['conversation_key'] for b in boards})==2
        historical=next(b for b in boards if b['progress']['conversation_key']=='case:historical')
        assert path(historical['stage_branches'],'bills','utility_bill')=={'tip_negotiating'}
        assert historical['events'] and historical['artifacts']
        assert any('Water bill' in g['evidence'] for g in historical['stage_branches']['bills'])


def test_authenticated_detail_api_includes_readonly_board_and_original_anchors(runtime):
    from asgi import create_app as http_app
    with runtime.context():
        db=get_db();aid=account(db,'one@sample.invalid')
        ident=message(db,aid,body='Which city do you prefer?',subject='Office',status='retrying');db.commit()
    client=TestClient(http_app(runtime=runtime));url=f'/api/ui/inbox/replies/{ident}'
    assert client.get(url).json()['redirect']=='/login'
    login(client);result=client.get(url).json()['data']
    assert result['question']=='Which city do you prefer?'
    assert result['progress_href']==f'/inbox/replies/{ident}#contact-progress'
    assert result['inbox_href']==f'/inbox/replies/{ident}#original'
    assert result['boards'][0]['provisional']
