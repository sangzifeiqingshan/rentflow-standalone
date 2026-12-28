"""Trusted execution receipts, separate from landlord statements and model output.

No provider is enabled by default. This module does not sign or transfer funds.
An installed connector must verify its provider's real result before submitting it.
"""
import json
import math
import re

KINDS={'application_received','contract_signed','payment_settled','handover_verified'}


def providers(app):
    value=app.config.get('RENTAL_RECEIPT_PROVIDERS',{})
    if isinstance(value,str):
        try:value=json.loads(value)
        except ValueError:value={}
    return value if isinstance(value,dict) else {}


def configuration(app):
    cfg=providers(app)
    names={'application_received':'申请回执','contract_signed':'电子签约','payment_settled':'付款回执','handover_verified':'交付核验'}
    return [{'kind':kind,'name':name,'configured':bool(cfg.get(kind)),'provider':str(cfg.get(kind) or ''),
             'detail':'已配置接收方，尚需真实服务联调' if cfg.get(kind) else '尚未接入实际服务'} for kind,name in names.items()]


def _number(value):
    if type(value) not in {int,float} or not math.isfinite(value) or value<0:raise ValueError('回执金额必须是有限非负数字')
    return value


def _validate_terms(state,payload):
    from .rental_requirements import plan,value
    from .rental_autonomy import policy
    decision=plan(state)
    if decision['status']!='ready_for_application' or state.get('conditions') or state.get('validation_issues') or state.get('conflicts') or state.get('unapproved_charges'):
        raise ValueError('当前租赁条件尚未确认或已经变化，不能推进办理结果')
    cfg=policy();rent=value(state,'monthly_rent')['amount']
    if payload.get('currency')!='USD' or _number(payload.get('monthly_rent_usd'))!=rent or rent>cfg['monthly_rent_limit']:raise ValueError('合同租金与已确认条件不一致')
    if _number(payload.get('deposit_usd'))>rent*cfg['deposit_months'] or _number(payload.get('prepaid_rent_usd'))>rent*cfg['prepaid_months']:raise ValueError('合同押付超过当前授权')
    if _number(payload.get('additional_fees_usd',0))!=0:raise ValueError('额外费用尚无授权，继续自动协商')


def receive(app,db,payload):
    if not isinstance(payload,dict) or set(payload)!={'case_id','provider','external_id','kind','status','evidence'}:raise ValueError('办理回执字段不完整或包含未知字段')
    kind=payload['kind'];provider=payload['provider'];external_id=payload['external_id'];evidence=payload['evidence']
    if not isinstance(kind,str) or not isinstance(provider,str) or kind not in KINDS or providers(app).get(kind)!=provider or not provider:raise ValueError('此办理服务尚未配置，不接受邮件或未配置来源的结果')
    if payload['status']!='verified' or not isinstance(evidence,dict):raise ValueError('只接受连接服务核对后的真实回执')
    if not isinstance(external_id,str) or not external_id or len(external_id)>200:raise ValueError('外部回执编号无效')
    if type(payload['case_id']) is not int:raise ValueError('办公室编号无效')
    row=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(payload['case_id'],)).fetchone()
    if not row:raise ValueError('办公室不存在')
    encoded=json.dumps(payload,ensure_ascii=False,sort_keys=True,allow_nan=False)
    previous=db.execute('SELECT case_id,payload_json FROM rental_execution_receipts WHERE provider=? AND external_id=?',(provider,external_id)).fetchone()
    if previous:
        if previous['payload_json']!=encoded:raise ValueError('同一回执编号不能修改结果或关联其他办公室')
        return {'duplicate':True,'case_id':row['id'],'outcome':row['outcome']}
    if row['outcome'] in {'leased','lost'}:raise ValueError('此案件已结束，不能继续追加自动办理结果')
    state=json.loads(row['state_json'])
    from .rental_fulfillment import company_fields
    fields=company_fields(db)
    if not fields.get('tenant_legal_name') or evidence.get('tenant_company')!=fields['tenant_legal_name']:raise ValueError('回执承租公司与一次性配置不一致')
    if evidence.get('office_reference')!=(row['office_reference'] or row['property_id']):raise ValueError('回执办公室与案件不一致')
    if not state.get('automation',{}).get('application_delivered'):raise ValueError('申请尚未实际发出，不能凭回执跳过申请')
    if kind=='contract_signed':
        _validate_terms(state,evidence)
        if not isinstance(evidence.get('contract_id'),str) or not evidence['contract_id'].strip():raise ValueError('缺少真实合同编号')
        from .rental_requirements import value
        if not value(state,'sublease_allowed') and (not fields.get('guarantor_legal_name') or evidence.get('guarantor_company')!=fields['guarantor_legal_name']):raise ValueError('担保公司角色或名称不一致')
        if evidence.get('all_parties_signed') is not True:raise ValueError('合同尚未由全部所需主体完成签署')
    elif kind=='payment_settled':
        if evidence.get('currency')!='USD':raise ValueError('付款币种不符')
        amount=_number(evidence.get('amount_usd'))
        if not amount:raise ValueError('付款回执金额不能为零')
        purposes={'deposit','rent','video','mail'}
        if evidence.get('purpose') not in purposes or not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])',str(evidence.get('period',''))):raise ValueError('付款用途及月份不明确')
        contracts=db.execute("SELECT payload_json FROM rental_execution_receipts WHERE case_id=? AND kind='contract_signed'",(row['id'],)).fetchall()
        contract=next((json.loads(r['payload_json'])['evidence'] for r in contracts if json.loads(r['payload_json'])['evidence']['contract_id']==evidence.get('contract_id')),None)
        if not contract:raise ValueError('付款尚未关联已核对的签约回执')
        _validate_terms(state,contract)
        from .rental_autonomy import policy
        purpose=evidence['purpose'];cfg=policy()
        if purpose in {'video','mail'}:
            quote=state['automation'].get('accepted_service_quotes',{}).get('video_fee' if purpose=='video' else 'mail_fee')
            if not quote:raise ValueError('此服务费用尚未协商确认')
            cap=min(quote['total_usd'],cfg['video_total_limit'] if purpose=='video' else cfg['mail_monthly_limit'])
        else:cap=contract['deposit_usd'] if purpose=='deposit' else contract['monthly_rent_usd']
        paid=0
        for previous in db.execute("SELECT payload_json FROM rental_execution_receipts WHERE case_id=? AND kind='payment_settled'",(row['id'],)):
            prior=json.loads(previous['payload_json'])['evidence']
            if prior['contract_id']==evidence['contract_id'] and prior['purpose']==purpose and (purpose in {'deposit','video'} or prior['period']==evidence['period']):paid+=prior['amount_usd']
        if round(paid+amount,2)>round(cap,2):raise ValueError('累计付款回执超过对应已授权费用')
    elif kind=='handover_verified':
        if evidence.get('possession_confirmed') is not True or evidence.get('required_materials_checked') is not True:raise ValueError('交付或所需材料尚未核对完成')
        if not isinstance(evidence.get('contract_id'),str) or not evidence['contract_id']:raise ValueError('交付缺少对应合同编号')
    db.execute('INSERT INTO rental_execution_receipts(case_id,provider,external_id,kind,status,payload_json) VALUES(?,?,?,?,?,?)',(row['id'],provider,external_id,kind,'verified',encoded))
    from .rental_contacts import event
    event(db,'execution.'+kind,{'provider':provider,'external_id':external_id},row['root_key'],row['id'],'connector')
    reconcile(db,row['id'])
    return {'duplicate':False,'case_id':row['id'],'outcome':db.execute('SELECT outcome FROM rental_application_cases WHERE id=?',(row['id'],)).fetchone()['outcome']}


def reconcile(db,case_id):
    row=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(case_id,)).fetchone();state=json.loads(row['state_json'])
    receipts=[json.loads(r['payload_json']) for r in db.execute('SELECT payload_json FROM rental_execution_receipts WHERE case_id=? ORDER BY id',(case_id,))]
    signed=[r['evidence'] for r in receipts if r['kind']=='contract_signed']
    completed=False
    for contract in signed:
        _validate_terms(state,contract)
        cid=contract['contract_id'];payments=[r['evidence'] for r in receipts if r['kind']=='payment_settled' and r['evidence'].get('contract_id')==cid]
        deposit=sum(p['amount_usd'] for p in payments if p['purpose']=='deposit')
        rent=max((sum(p['amount_usd'] for p in payments if p['purpose']=='rent' and p['period']==period) for period in {p['period'] for p in payments}),default=0)
        handed=any(r['kind']=='handover_verified' and r['evidence'].get('contract_id')==cid for r in receipts)
        completed=handed and deposit>=contract['deposit_usd'] and rent>=contract['prepaid_rent_usd']
        if completed:break
    auto=state.setdefault('automation',{})
    auto['execution_receipts']=[{'kind':r['kind'],'provider':r['provider'],'external_id':r['external_id']} for r in receipts]
    auto.update(phase='leased' if completed else 'awaiting_handover' if signed else 'awaiting_contract',phase_label='已完成租赁交付' if completed else '自动核对付款与交付' if signed else '等待签约服务回执',next_action='已保存签约、付款及交付回执' if completed else '等待尚缺的真实办理回执')
    plan=json.loads(row['plan_json']);plan['automation']=auto
    received=any(r['kind']=='application_received' for r in receipts)
    outcome='leased' if completed else 'submitted' if received else row['outcome']
    note='已由配置服务提供并核对签约、付款及交付回执' if completed else '已收到配置服务核对的正式申请回执' if received else row['outcome_note']
    db.execute('UPDATE rental_application_cases SET state_json=?,plan_json=?,outcome=?,outcome_note=?,outcome_at=CASE WHEN ?=1 THEN CURRENT_TIMESTAMP ELSE outcome_at END WHERE id=?',(json.dumps(state,ensure_ascii=False),json.dumps(plan,ensure_ascii=False),outcome,note,int(completed),case_id))
    latest=db.execute('SELECT version,state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(row['root_key'] or row['conversation_key'],)).fetchone()
    if latest:
        saved=json.loads(latest['state_json']);office_id=row['conversation_key'].split('#office:',1)[1] if '#office:' in row['conversation_key'] else 'base'
        if office_id in saved.get('office_contexts',{}):saved['office_contexts'][office_id]['state']['automation']=auto
        if saved.get('active_office','base')==office_id:saved['automation']=auto
        db.execute('UPDATE rentflow_turns SET state_json=? WHERE conversation_key=? AND version=?',(json.dumps(saved,ensure_ascii=False),row['root_key'] or row['conversation_key'],latest['version']))
    if completed:
        from .rental_contacts import suppress
        suppress(db,'office',row['conversation_key'],'连接服务已确认完成实际租赁交付')
