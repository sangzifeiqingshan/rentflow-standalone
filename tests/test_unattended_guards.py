import copy
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from email_system.db import get_db,begin_write
from email_system.rental_state import save_case_state
from email_system.rentflow_agent.scenario_library import SCENARIO_EXPRESSIONS,find_scenario_issues,sanitize_unsupported_claims,strip_human_handoff_promises
from test_rental_autonomy import auto_app
from test_autonomous_consolidation import execution_case


def test_identity_templates_and_last_mile_guard_do_not_promise_human_handoff():
    from email_system.rental_location_policy import render_handler_identity
    assert all('team can take over' not in item['text'].casefold() for item in SCENARIO_EXPRESSIONS)
    reply='Hello,\n\nThis is an automated assistant. A person on our team can take over if needed.'
    assert 'human_handoff_promise' in find_scenario_issues(reply,{},'Are you automated?')
    assert 'machine_self_reference' in find_scenario_issues(reply,{},'Are you automated?')
    assert 'human_handoff_promise' in find_scenario_issues('Our team can take over if needed.',{},'')
    cleaned=sanitize_unsupported_claims(reply,{},'Are you automated?')
    assert 'automated assistant' not in cleaned and 'take over' not in cleaned
    assert 'take over' not in strip_human_handoff_promises(reply)
    assert 'automated' not in render_handler_identity(reply).casefold()
    assert 'automated' not in render_handler_identity(strip_human_handoff_promises(reply)).casefold()
    ordinary='Hello,\n\nOur budget is USD 5,000. Can you send the water bill?'
    assert strip_human_handoff_promises(ordinary)==ordinary


def test_same_message_competing_state_updates_cannot_overwrite_each_other(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r);db.commit()
    def update(phase):
        with r.context():
            db=get_db();begin_write(db)
            state=json.loads(case['state_json']);decision=json.loads(case['plan_json'])
            state['automation']['next_action']=phase;decision['automation']=copy.deepcopy(state['automation'])
            try:
                save_case_state(db,case,state,decision);db.commit();return phase
            except ValueError:
                db.rollback();return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:out=list(pool.map(update,['first','second']))
    assert out.count('stale')==1
    with r.context():
        actual=json.loads(get_db().execute('SELECT state_json FROM rental_application_cases WHERE id=?',(case['id'],)).fetchone()['state_json'])
        assert actual['automation']['next_action']==next(x for x in out if x!='stale')


def test_stale_and_short_reports_do_not_count_as_day_long_validation(tmp_path):
    from datetime import datetime,timezone,timedelta
    from email_system.unattended_status import latest
    now=datetime.now(timezone.utc);root=tmp_path/'run';root.mkdir()
    (root/'owner.json').write_text(json.dumps({'kind':'rentflow-offline-soak'}))
    report={'status':'running','updated_at':(now-timedelta(hours=1)).isoformat(),'requested_seconds':86400,'elapsed_seconds':3600,'interval_seconds':60,'cycles':1}
    (root/'report.json').write_text(json.dumps(report))
    assert latest(tmp_path,now)['status']=='stale'
    report.update(status='completed',requested_seconds=30,elapsed_seconds=35)
    (root/'report.json').write_text(json.dumps(report))
    assert not latest(tmp_path,now)['day_soak_verified']


@pytest.mark.parametrize('revision,changed_basis,accepted',[(True,False,True),(False,False,False),(True,True,False)])
def test_explicit_fee_revision_needs_current_cue_same_scope_and_billing(revision,changed_basis,accepted):
    from email_system.trial_scenarios import scenario
    from email_system.rental_requirements import apply_extraction
    body,raw=scenario('fees')
    state=apply_extraction({},raw,{'current':body},'old')
    body,raw=scenario('fees_accepted');raw['updates'][0]['correction']=False
    if not revision:
        body=body.replace('Our revised offer: ','')
        raw=json.loads(json.dumps(raw).replace('Our revised offer: ',''))
    if changed_basis:
        body=body.replace('one time','per month')
        raw=json.loads(json.dumps(raw).replace('one time','per month'))
    updated=apply_extraction(state,raw,{'current':body},'new')
    assert (updated['facts']['video_fee']['value']['items'][0]['amount']==80)==accepted
    assert ('video_fee' not in updated['conflicts'])==accepted


def test_soak_refuses_mixed_source_versions_before_loading_business_app(tmp_path,monkeypatch):
    from tools import run_unattended_acceptance as soak
    monkeypatch.setattr(soak,'artifact_root',lambda:tmp_path)
    run=tmp_path/'owned';run.mkdir()
    (run/'owner.json').write_text(json.dumps({'kind':'rentflow-offline-soak','source_digest':'different'}))
    with pytest.raises(RuntimeError,match='Source changed'):soak.step(run,'prepare',1)


def test_old_draft_handoff_promise_is_removed_at_actual_reply_boundary(auto_app,monkeypatch):
    from email_system import auto_reply,local_simulation as simulation
    original=auto_reply._rentflow_reply
    def old_draft(*args,**kwargs):
        result=original(*args,**kwargs)
        return {**result,'reply':result['reply']+'\n\nA person on our team can take over if needed.'}
    monkeypatch.setattr(auto_reply,'_rentflow_reply',old_draft)
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Old draft safety')
        simulation.deliver(db,runtime,ident,'qualification','first')
        data=simulation.snapshot(db,runtime,ident)
        assert len(data['outbox'])==1
        assert 'take over' not in data['outbox'][0]['body']
        assert 'take over' not in data['messages'][0]['reply_body']
