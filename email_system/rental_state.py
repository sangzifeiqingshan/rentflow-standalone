"""Case-owned automation state and its conversation projection.

Call within the caller's write transaction. Never commit here or rewrite an
earlier turn: a case is authoritative, the latest conversation is a projection.
"""
import copy
import json


def save_case_state(db, case, state, decision):
    result = db.execute(
        'UPDATE rental_application_cases SET state_json=?,plan_json=? WHERE id=? AND last_message_key=? AND state_json=? AND plan_json=?',
        (json.dumps(state, ensure_ascii=False), json.dumps(decision, ensure_ascii=False),
         case['id'], case['last_message_key'],case['state_json'],case['plan_json']))
    if result.rowcount != 1:
        raise ValueError('Case changed while preparing automation state')
    project_automation(db, case, state.get('automation', {}))


def project_automation(db, case, automation):
    root = case['root_key'] or case['conversation_key']
    previous = json.loads(case['state_json']).get('automation', {}).get('phase')
    if automation.get('phase') and previous != automation['phase']:
        from .rental_contacts import event
        event(db, 'automation.phase_changed', {'previous': previous, 'phase': automation['phase']}, root, case['id'])
    latest = db.execute('SELECT version,state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1', (root,)).fetchone()
    if not latest:
        return
    state = json.loads(latest['state_json'])
    office = case['conversation_key'].split('#office:', 1)[1] if '#office:' in case['conversation_key'] else 'base'
    scoped = state.get('office_contexts', {}).get(office)
    if scoped:
        scoped['state']['automation'] = copy.deepcopy(automation)
        if 'decision' in scoped:
            scoped['decision']['automation'] = copy.deepcopy(automation)
    if state.get('active_office', 'base') == office:
        state['automation'] = copy.deepcopy(automation)
    db.execute('UPDATE rentflow_turns SET state_json=? WHERE conversation_key=? AND version=?',
               (json.dumps(state, ensure_ascii=False), root, latest['version']))
