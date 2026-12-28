"""Resolve, supersede and follow up individual promises without manual gates."""
import json

MATERIALS={'independent_water_bill':'water_bill','independent_electricity_bill':'electricity_bill',
           'garbage_bill':'garbage_bill','internet_bill':'internet_bill','walkthrough_video':'interior_video',
           'exterior_video':'exterior_video','door_sign_video':'company_sign_outdoor'}


def settle(db,case,child,message_key):
    replacements={item.get('field') for item in child.get('commitments',[])}
    for row in db.execute("SELECT * FROM rental_tasks WHERE case_id=? AND kind='promise' AND status IN ('open','following_up','blocked')",(case['id'],)).fetchall():
        payload=json.loads(row['payload_json']);field=payload.get('field','')
        same_source=payload.get('source_message_key')==str(message_key)
        material=MATERIALS.get(field)
        received=bool(material and db.execute("SELECT 1 FROM rental_materials WHERE case_id=? AND material_type=? AND status IN ('content_matched','verified')",(case['id'],material)).fetchone())
        answered=not same_source and not material and child.get('facts',{}).get(field,{}).get('message_key')==str(message_key)
        status='done' if received or answered or (not same_source and not field and child.get('intent')!='wait') else 'superseded' if not same_source and field in replacements else ''
        if status:
            if received:
                db.execute("UPDATE rental_materials SET status='fulfilled',note='对应材料已有内容匹配记录；真实性以实际核验状态为准' WHERE case_id=? AND material_type=? AND status='promised'",(case['id'],material))
            db.execute('UPDATE rental_tasks SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(status,row['id']))
            db.execute("UPDATE rental_tasks SET status='superseded',note='承诺已履约或已有新承诺' WHERE task_key=? AND status IN ('open','queued','blocked')",('promise-followup:'+str(row['id']),))


def due(app,db):
    from .rental_workflow import stamp,task
    from .rental_contacts import suppression
    for case in db.execute("SELECT * FROM rental_application_cases WHERE id IN (SELECT case_id FROM rental_tasks WHERE kind='promise' AND status IN ('open','following_up','blocked'))").fetchall():
        settle(db,case,json.loads(case['state_json']),case['last_message_key'])
    for row in db.execute("SELECT * FROM rental_tasks WHERE kind='promise' AND status='open' AND due_at<=? ORDER BY due_at,id LIMIT 50",(stamp(),)).fetchall():
        case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(row['case_id'],)).fetchone() if row['case_id'] else None
        if not case or not row['account_id'] or not row['thread_key']:
            db.execute("UPDATE rental_tasks SET status='blocked',note='缺少原会话关联，已记录且不会盲目投递' WHERE id=?",(row['id'],));continue
        child=json.loads(case['state_json']);settle(db,case,child,case['last_message_key'])
        if db.execute('SELECT status FROM rental_tasks WHERE id=?',(row['id'],)).fetchone()['status']!='open':continue
        if case['outcome'] in ('leased','lost') or suppression(db,row['recipient'],row['root_key'],case['conversation_key']):
            db.execute("UPDATE rental_tasks SET status='cancelled' WHERE id=?",(row['id'],));continue
        task(db,'promise-followup:'+str(row['id']),'promise_followup',root=row['root_key'],case=row['case_id'],account=row['account_id'],
             recipient=row['recipient'],thread=row['thread_key'],payload=json.loads(row['payload_json']),note='承诺到期，自动核对对应事项',max_attempts=1)
        db.execute("UPDATE rental_tasks SET status='following_up',note='已为到期承诺安排一次自动核对' WHERE id=?",(row['id'],))
        db.execute("UPDATE rental_tasks SET status='superseded',note='改由逐项承诺跟进，取消通用催问' WHERE root_key=? AND kind='no_reply' AND status IN ('open','queued')",(row['root_key'],))
