"""Read-only paths derived from saved rental facts, never inferred agreements."""
import math

from .rental_requirements import BUDGET_USD


def group(key,label,options,active,evidence='',note=''):
    return {'key':key,'label':label,'evidence':evidence,'note':note,
        'options':[{'key':k,'label':v,'active':k in active} for k,v in options]}


def branch_groups(case):
    fields={r['field']:r for r in case['requirements']}
    conditions=case.get('conditions',{})
    auto=case.get('automation',{})
    state=case.get('_branch_state',{})
    refusals=state.get('negotiation_refusals',{})
    reask=set(case.get('reask_fields',[]))
    def unresolved(key):
        field=fields.get(key,{})
        return field.get('conflict') or key in reask or field.get('confirmed') is False
    def val(key):
        return None if unresolved(key) or key in conditions else fields.get(key,{}).get('value')
    def evidence(key):return fields.get(key,{}).get('evidence','')
    def boolean(key,label,*,service=False):
        options=[('pending','待确认'),('provided','对方确认可以提供'),('conditional','有前置条件，继续协商'),
                 ('negotiate','暂不支持，协商可行方式'),('alternative','明确不可行，寻找替代')]
        active='pending'
        if unresolved(key):active='pending'
        elif key in conditions:active='conditional'
        elif val(key) is True:active='provided'
        elif val(key) is False:active='alternative' if key in refusals else 'negotiate'
        if service:options[3]=('negotiate','询问费用或有偿配合方案')
        return group(key,label,options,[active],evidence(key),
            '对方同意不代表材料已收到或真实性已核验。')
    rent=val('monthly_rent');rent_path='pending'
    if isinstance(rent,dict) and rent.get('currency')=='USD' and rent.get('period')=='month':
        amount=rent.get('amount')
        if isinstance(amount,(int,float)) and not isinstance(amount,bool) and math.isfinite(amount) and amount>=0:
            rent_path='within' if amount<=BUDGET_USD else 'negotiate'
    quote=[group('monthly_rent','整套月租',[('pending','金额或计费周期待确认'),('within','已确认报价在5000美元以内'),('negotiate','超预算议价或换房源')],[rent_path],evidence('monthly_rent')),
        group('deposit','押付方式',[('pending','待询问押付要求'),('monthly','接受押一付一'),('negotiate','其他押付方案继续协商')],
            ['monthly' if val('deposit_one_pay_one') is True else 'negotiate' if val('deposit_one_pay_one') is False else 'pending'],evidence('deposit_one_pay_one'))]
    forms=[]
    if val('sublease_allowed') is True:forms.append('sublease')
    if val('b_tenant_a_guarantor') is True:forms.append('guarantee')
    if not forms:forms=['alternative' if val('sublease_allowed') is False and val('b_tenant_a_guarantor') is False else 'pending']
    eligibility=group('office','独立办公环境',[('pending','待确认独立、非共享办公'),('independent','对方确认独立且非共享'),('alternative','共享或非独立，寻找替代')],
        ['alternative' if val('shared_office') is True or val('independent_office') is False else 'independent' if val('shared_office') is False and val('independent_office') is True else 'pending'],evidence('independent_office'))
    leases=group('lease_form','租赁形式',[('pending','待确认可接受的形式'),('sublease','可接受转租'),('guarantee','可接受B承租、A担保'),('alternative','两种形式都不可行，寻找替代')],forms,
        '\n'.join(filter(None,(evidence('sublease_allowed'),evidence('b_tenant_a_guarantor')))))
    fees=[]
    for key,label in [('video_fee','视频与门牌费用'),('mail_fee','代收信与拍照费用')]:
        fee=val(key);items=fee.get('items',[]) if isinstance(fee,dict) else []
        choice='pending'
        if items:choice='free' if all(i.get('amount')==0 for i in items) else 'charged'
        if items and key in auto.get('accepted_service_quotes',{}):choice='agreed'
        fees.append(group(key,label,[('pending','费用和计费方式待确认'),('free','已记录的报价项目免费'),('charged','对方收费，核对或议价'),('agreed','报价已在授权范围内确认')],[choice],evidence(key),'具体覆盖项目以原话为准；费用确认不代表已付款。'))
    phase=auto.get('phase','')
    outcome=case.get('outcome','')
    app_path='pending'
    if outcome=='leased':app_path='completed'
    elif outcome=='submitted':app_path='sent'
    elif phase=='awaiting_application_configuration':app_path='configuration'
    elif phase=='application_preparing':app_path='preparing'
    elif auto.get('application_delivered') or phase in {'application_sent','awaiting_contract','awaiting_handover'}:app_path='sent'
    return {
        'quote':quote,'rental_guarantee':[eligibility,leases],
        'bills':[boolean(key,label) for key,label in [('independent_water_bill','独立水账单'),('independent_electricity_bill','独立电账单'),('garbage_bill','垃圾账单'),('internet_bill','网费账单')]],
        'video':[boolean('walkthrough_video','室内实况视频',service=True),boolean('exterior_video','室外实况视频',service=True)],
        'door_sign':[boolean('door_sign_video','室外公司名门牌视频',service=True)],
        'services':[boolean('mail_receiving','代收信件',service=True),boolean('mail_photo','拍照发送',service=True),*fees],
        'application':[group('application','申请推进',[('pending','尚待确认条件或开始申请'),('configuration','等待申请资料或服务配置'),('preparing','准备申请'),('sent','已记录申请提交，继续合同办理'),('completed','已记录租赁完成，见结果依据')],[app_path],auto.get('next_action',''))],
        'outcome':[group('outcome','真实租赁结果',[('pending','尚待签约、付款及交付依据'),('leased','已记录租赁完成'),('lost','已记录未成交')],
            [outcome if outcome in {'leased','lost'} else 'pending'],case.get('outcome_note',''))],
    }


def legacy_branch_groups(board):
    """Expose existing artifact paths without migrating historical progress."""
    from .rentflow_progress import ARTIFACT_STAGE
    names={'utility_bill':'水电账单','internet_bill':'网费账单','garbage_bill':'垃圾账单',
        'video':'房屋视频','door_sign_video':'公司名门牌视频','payment_receipt':'付款回执'}
    options=[('pending','尚未记录获取方式'),('direct','直接提供'),('tip_required','需要补偿'),
        ('tip_negotiating','补偿协商中'),('tip_agreed','补偿已谈妥'),
        ('refused_even_with_tip','有偿仍拒绝'),('county_backup','其他渠道补充'),('manual','人工补录')]
    result={}
    for artifact in board.get('artifacts',[]):
        key=artifact['artifact_type'];stage=ARTIFACT_STAGE.get(key)
        if not stage:continue
        result.setdefault(stage,[]).append(group(key,names.get(key,key),options,
            [artifact.get('branch') or 'pending'],artifact.get('evidence',''),
            artifact.get('branch_note') or '沿用历史获取方式；材料接收及核验状态单独展示。'))
    return result
