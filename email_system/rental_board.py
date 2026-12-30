"""Read-only flow diagram for the current application workflow."""
import json
from .rental_location_policy import active_field

STAGES=[
    ('quote','租金 / 押付',['monthly_rent','deposit_one_pay_one','rent_payment_methods']),
    ('rental_guarantee','可租 / 租赁形式',['rental_available','commercial_address','shared_office','independent_office','sublease_allowed','b_tenant_a_guarantor']),
    ('bills','独立水电 / 账单',['independent_water_bill','independent_electricity_bill','garbage_bill','internet_bill']),
    ('video','室内外实况',['walkthrough_video','exterior_video']),
    ('door_sign','室外公司名',['door_sign_video']),
    ('services','代收信 / 服务费',['mail_receiving','mail_photo','video_fee','mail_fee']),
    ('application','人工申请',[]),('outcome','实际租赁结果',[]),
]
MATERIAL_STAGE={'interior_video':'video','exterior_video':'video','company_sign_outdoor':'door_sign',
    'water_bill':'bills','electricity_bill':'bills','garbage_bill':'bills','internet_bill':'bills'}


def application_board(db,case):
    """Use saved decisions and evidence; condition confirmation is not receipt or leasing."""
    fields={r['field']:r for r in case['requirements']};decision=case['plan']
    reask=set(case.get('reask_fields',[]))
    missing=set(decision['missing'])|set(decision.get('negotiation_fields',[]))|reask
    stages=[];stage_fields={};statuses={}
    for key,label,names in STAGES:
        auto=case.get('automation',{})
        if key=='application' and auto.get('active'):label='自动申请与签约'
        relevant=[f for f in names if active_field(f)]
        if key=='quote' and fields.get('deposit_one_pay_one',{}).get('value') is False:relevant.append('payment_terms_detail')
        if key=='rental_guarantee':
            forms=['sublease_allowed','b_tenant_a_guarantor']
            if any(fields.get(f,{}).get('value') is True for f in forms):
                relevant=[f for f in relevant if f not in forms or fields.get(f,{}).get('value') is True]
        items=[{**fields[f],'pending_confirmation':f in reask} for f in relevant if f in fields]
        stage_fields[key]=items
        if names:
            if any(r['conflict'] for r in items):status='blocked'
            elif all(r['confirmed'] and r['field'] not in missing for r in items):status='completed'
            else:status='waiting_customer'
            if any(r['confirmed'] and (r['value'] is True if r['field']=='shared_office' else r['value'] is False)
                   and r['field'] not in {'sublease_allowed','b_tenant_a_guarantor','deposit_one_pay_one'} for r in items):
                status='blocked' if case['status'] in {'not_suitable','review_required'} else 'in_progress'
            if key=='rental_guarantee' and all(fields.get(f,{}).get('value') is False for f in ('sublease_allowed','b_tenant_a_guarantor')):status='blocked'
        elif key=='application':
            status=('completed' if case.get('outcome') in {'submitted','leased'} else 'in_progress'
                    if case['status']=='application_in_progress' else 'handoff'
                    if case['status'] in {'ready_for_application','review_required'} else 'pending')
            if auto.get('active'):status='completed' if case.get('outcome')=='leased' else 'in_progress' if auto.get('phase') in {'application_preparing','awaiting_application_configuration','application_sent','awaiting_contract','awaiting_handover'} else 'pending'
        else:status='completed' if case.get('outcome')=='leased' else 'failed' if case.get('outcome')=='lost' else 'pending'
        statuses[key]=status;stages.append({'stage':key,'label':label,'status':status})
    if case.get('outcome') in {'leased','lost'}:current='outcome'
    elif case['status'] in {'ready_for_application','review_required','application_in_progress'}:current='application'
    else:current=next((s['stage'] for s in stages if s['status']!='completed'),'application')
    percent=round(100*sum(s['status']=='completed' for s in stages)/len(stages))
    percent=100 if case.get('outcome')=='leased' else min(percent,99)
    artifacts=[]
    for row in db.execute('SELECT * FROM rental_materials WHERE case_id=? ORDER BY id',(case['id'],)):
        artifacts.append({'id':row['id'],'artifact_type':row['material_type'],'stage':MATERIAL_STAGE.get(row['material_type'],'services'),
            'status':{'promised':'promised','received_unverified':'received','content_matched':'received','needs_clarification':'blocked','verified':'completed','rejected':'blocked'}.get(row['status'],'pending'),
            'file_name':row['filename'],'evidence':row['evidence'],'verified':row['status']=='verified','verified_by':row['verified_by'],'notes':row['note']})
    events=[]
    for row in db.execute('SELECT * FROM rental_events WHERE case_id=? ORDER BY id DESC LIMIT 100',(case['id'],)):
        payload=json.loads(row['payload_json'])
        events.append({'id':row['id'],'event_type':row['kind'],'actor':row['actor'],'created_at':row['created_at'],
            'evidence':payload.get('note') or payload.get('filename') or '', 'new_status':payload.get('status','')})
    result={'progress':{'conversation_key':case['conversation_key'],'case_id':str(case['id']),
        'account_id':case['account_id'],'recipient':case['recipient'],'property_id':case['office_reference'] or case['property_id'],
        'current_stage':current,'overall_status':case['outcome'] or case['status'],'progress_percent':percent,
        'next_item':current,'blocked_reason':'；'.join(case['review_reasons']),'updated_at':case['updated_at'],'statuses':{},'facts':{}},
        'stage_definitions':[[key,label] for key,label,_ in STAGES],'stage_fields':stage_fields,'stages':stages,
        'artifacts':artifacts,'events':list(reversed(events)),
        'stage_summaries':{'application':[['负责人',case.get('assigned_to') or '尚未认领'],['申请备注',case.get('operator_note') or '暂无'],
            ['申请提交','人工已记录提交/成交' if case.get('outcome') in {'submitted','leased'} else '尚未记录实际提交']],
            'outcome':[['实际结果',{'leased':'人工确认已租到','lost':'未成交','submitted':'已提交申请，尚未确认成交'}.get(case.get('outcome'),'尚未确认租到房子')],
                       ['结果依据',case.get('outcome_note') or '尚无人工结果记录']]},
        'description':'节点展示该办公室已保存的条件与人工进展；条件确认、文件收到、人工核验分别记录，实际成交由人工确认。'}
    if case.get('automation',{}).get('active'):
        auto=case['automation'];result['stage_definitions']=[[key,'自动申请与签约' if key=='application' else label] for key,label,_ in STAGES]
        result['stage_summaries']['application']=[['执行方式','全自动，无人工审批或认领'],['当前步骤',auto['phase_label']],['下一步',auto['next_action']]]
        result['stage_summaries']['outcome']=[['真实租赁结果','已收到并核对签约、付款及交付回执' if case.get('outcome')=='leased' else '尚未收到完成租赁所需的可核验回执'],['说明',case.get('outcome_note') or '条件符合或申请信息已发出不代表签约、付款或交付完成']]
        result['description']='系统自动补问、议价、推进申请并记录材料及接口结果；没有逐单人工审核节点。'
    return result
