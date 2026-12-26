"""Conservative historical multi-turn replay: drafts are never treated as sent."""
import hashlib
from .history_p0 import check_expected
from .mail_content import current_business_text,direct_control
from .rental_dialogue import process_turn,DIALOGUE_EXTENSION
from .rental_requirements import extraction_messages


def replay_group(sequence,model):
    state={};paused=False;blocked=False;turns=[]
    for case,body in sequence:
        if paused or blocked:
            turns.append({'archive_id':case['archive_id'],'action':'suppressed_after_control' if paused else 'blocked_by_previous_error','pass':paused})
            continue
        body=current_business_text(body[:50000]);sources={'current':body}
        item={'archive_id':case['archive_id'],'action':'draft_only','failures':[]}
        try:
            control,_=direct_control(body)
            if control:raw={'intent':'stop_contact' if control=='stop' else 'human','updates':[],'questions':[]}
            else:
                messages=extraction_messages(state,sources);messages[0]['content']+=DIALOGUE_EXTENSION
                raw=model.complete(messages)
            item['extraction']=raw
            state,_,output=process_turn(state,raw,sources,'model-thread-'+case['id'],'HISTORICAL-TEST',actual_question_confirmed=False)
            item['failures']=check_expected(case['expect'],state,output)
            if output['active_plan']['status']=='ready_for_application':item['failures'].append('unexpected_application_ready_from_partial_history')
            item['output']=output
            paused=bool(output['stop_contact'] or output.get('human_control'))
        except Exception as error:
            item['failures'].append(type(error).__name__);blocked=True
        item['pass']=not item['failures'];turns.append(item)
    return {'turns':turns,'pass':all(t['pass'] for t in turns),'uses_simulated_drafts_as_sent_history':False,
        'synthetic_priors_applied':False,'annotated_subset_only':True}
