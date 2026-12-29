"""Bounded buyer-side negotiation. No invented documents, signatures or payments."""
import copy
import json
import re
from .runtime import current_runtime,has_context

DEFAULT={'monthly_rent_limit':5000,'service_offer':50,'video_total_limit':100,'mail_monthly_limit':100,
         'deposit_months':1,'prepaid_months':1,'negotiation_round_limit':4,'company_profile':''}
PHASES={'qualifying':'自动确认条件','negotiating':'自动协商条件与费用','application_preparing':'自动准备申请',
        'application_sent':'申请资料已发送','awaiting_application_configuration':'等待申请资料配置','awaiting_handover':'自动核对付款与交付','leased':'已完成租赁交付',
        'awaiting_contract':'等待租赁合同','waiting_options':'自动寻找替代办公室',
        'waiting_email':'等待对方通过邮件继续','waiting_update':'按对方要求等待后自动跟进','stopped':'已停止联系','not_suitable':'当前办公室不合适'}


def enabled():
    if has_context():return bool(current_runtime.config.get('RENTAL_AUTONOMOUS_ENABLED',True))
    import os
    return os.getenv('RENTAL_AUTONOMOUS_ENABLED','true').lower() in ('1','true','yes','on')


def policy(db=None):
    result=dict(DEFAULT)
    if db is None and has_context():
        from .db import get_db
        db=get_db()
    if db is not None:
        row=db.execute("SELECT value FROM settings WHERE key='rental_autonomy_policy'").fetchone()
        if row:result.update(json.loads(row['value']))
    from .local_simulation import policy_override
    result.update(policy_override())
    return result


def save_policy(db,values):
    result=policy(db)
    for name in ('service_offer','video_total_limit','mail_monthly_limit'):
        try:number=float(values.get(name,result[name]))
        except (TypeError,ValueError):raise ValueError('服务费用必须为有限非负美元金额')
        import math
        if not math.isfinite(number) or not 0<=number<=100:raise ValueError('当前授权的小费上限不能超过100美元')
        result[name]=number
    if result['service_offer']>min(result['video_total_limit'],result['mail_monthly_limit']):raise ValueError('起始还价不能超过可接受上限')
    # Company facts are supplied by our configuration, never by a landlord/model.
    profile=str(values.get('company_profile',result['company_profile'])).strip()
    if len(profile)>12000:raise ValueError('公司申请资料文字最多12000字')
    result['company_profile']=profile
    db.execute("INSERT INTO settings(key,value) VALUES('rental_autonomy_policy',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(result,ensure_ascii=False),))
    return result


def _fee(state,field,cap):
    entry=state.get('facts',{}).get(field,{}).get('value')
    if not entry:return None,'收费范围尚未明确'
    total=0
    for item in entry.get('items',[]):
        amount=item['amount'];unit=str(item.get('unit','')).lower()
        if not amount:continue
        if item.get('currency')!='USD':return None,'收费币种需明确为美元'
        pattern=r'one[ -]?time|once|one.off|一次' if field=='video_fee' else r'per month|monthly|/month|每月'
        if not re.search(pattern,unit):return None,'需改为一次性总价' if field=='video_fee' else '需改为包含代收与拍照的固定月费'
        total+=amount
    return total,'' if total<=cap else '报价超过已配置上限'


def decide(state,decision,metadata,message_key):
    cfg=policy();auto=copy.deepcopy(state.get('automation',{}));old_key=auto.get('last_message_key')
    auto.pop('application_proposed',None)
    auto.update(active=True,last_message_key=str(message_key),policy={k:v for k,v in cfg.items() if k!='company_profile'})
    decision=copy.deepcopy(decision);reasons=[];questions=[];topics=[];phase='qualifying'
    if decision['status'] in {'withdrawn','not_suitable','waiting_options'}:
        phase={'withdrawn':'stopped','not_suitable':'not_suitable','waiting_options':'waiting_options'}[decision['status']]
    else:
        from .rental_requirements import value,LABELS,QUESTIONS
        if state.get('conflicts') or state.get('validation_issues') or decision.get('clarification') or decision.get('conflict') or state.get('intent')=='wait':
            phase='waiting_update' if state.get('intent')=='wait' else 'qualifying'
            questions=['Thank you for the update. We will wait for the requested update and follow up at the appropriate time.'] if phase=='waiting_update' else ['Please clarify the conflicting or incomplete details for this exact office before we proceed with the application.']
            auto.update(phase=phase,phase_label=PHASES[phase],questions=questions,requires_human=False,next_action=PHASES[phase])
            state['automation']=auto
            decision.update(status='collecting',automation=copy.deepcopy(auto),review_reasons=['系统自动澄清，未采用有矛盾或无依据的信息'] if phase=='qualifying' else [])
            return decision,questions
        if state.get('intent')=='human':
            phase='waiting_email';state['intent']='business'
            questions.append('We handle rental enquiries through this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.')
        rent=value(state,'monthly_rent')
        if decision.get('conversation_stage')=='discovery':
            if rent and rent['currency']=='USD' and rent['period']=='month' and rent['amount']>cfg['monthly_rent_limit']:
                questions.append('Could the total monthly rent be brought within USD 5,000, or do you have another suitable independent office within that budget?')
            auto.update(phase='qualifying',phase_label=PHASES['qualifying'],questions=questions,
                        requires_human=False,next_action='先确认可租房源、基本条件与租金，再协商账单及附加服务')
            state['automation']=auto;decision['automation']=copy.deepcopy(auto)
            return decision,questions
        if rent and rent['currency']=='USD' and rent['period']=='month' and rent['amount']>cfg['monthly_rent_limit']:
            topics.append('monthly_rent')
            phase='negotiating';reasons.append('自动协商把整套月租降至5000美元以内')
            questions.append('Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.')
        for field in ('garbage_bill','internet_bill'):
            if value(state,field) is False:
                topics.append(field)
                phase='negotiating';reasons.append(LABELS[field]+'需协商可行方案')
                questions.append('Can you arrange a legitimate '+('waste collection bill' if field=='garbage_bill' else 'internet service bill')+' for this specific premises, or recommend another office meeting this requirement?')
        for field in ('walkthrough_video','exterior_video','door_sign_video','mail_receiving','mail_photo'):
            if value(state,field) is False and field in state.get('negotiation_refusals',{}):
                phase='waiting_options';reasons.append(LABELS[field]+'明确拒绝有偿配合，自动询问替代办公室')
                questions.append('Could you recommend another suitable independent office whose provider can supply all required videos and letter-handling services?')
        if value(state,'deposit_one_pay_one') is False:
            topics.append('deposit_one_pay_one')
            phase='negotiating';reasons.append('自动争取押一付一')
            questions.append('Could you accept a one-month deposit and rent paid monthly, instead of the proposed advance payment terms?')
        for field,cap in (('video_fee',cfg['video_total_limit']),('mail_fee',cfg['mail_monthly_limit'])):
            if value(state,field) is not None:
                total,issue=_fee(state,field,cap)
                if total is None or issue:
                    topics.append(field)
                    phase='negotiating';reasons.append(issue)
                    questions.append(('Could we agree on USD '+f"{min(cfg['service_offer'],cap):g}"+' total for all indoor, outdoor and outdoor company-name sign filming, charged once?' if field=='video_fee' else
                        'Could we agree on USD '+f"{min(cfg['service_offer'],cap):g}"+' per month covering receiving company letters and photographing/sending them, with no additional per-letter charges?'))
                else:auto.setdefault('accepted_service_quotes',{})[field]={'total_usd':total,'basis':'one_time' if field=='video_fee' else 'monthly','message_key':state['facts'][field].get('message_key','')}
        # Revisions invalidate prior fee acceptance before any new action.
        for field in list(auto.get('accepted_service_quotes',{})):
            total,issue=_fee(state,field,cfg['video_total_limit'] if field=='video_fee' else cfg['mail_monthly_limit'])
            if total is None or issue:auto['accepted_service_quotes'].pop(field,None)
        if state.get('conditions') and decision['status']=='review_required':
            phase='negotiating';questions.append('What application information is required before you can confirm these conditions? Please send the form and document checklist; the independent office and separate bills remain required.')
            reasons.append('自动询问前置申请条件，未把有条件承诺记为已满足')
        if topics and phase not in {'waiting_email','waiting_options'}:
            # Count actual new quotes/refusals per topic. Questions, courtesy,
            # unrelated fact updates and a replay of the same mail consume no round.
            counts=auto.setdefault('negotiation_topics',{})
            for field in topics:
                entry=counts.setdefault(field,{'rounds':0,'last_message_key':''})
                fact=state.get('facts',{}).get(field,{})
                if fact.get('message_key')==str(message_key) and entry['last_message_key']!=str(message_key):
                    entry.update(rounds=entry['rounds']+1,last_message_key=str(message_key))
            auto['negotiation_rounds']=max((v['rounds'] for v in counts.values()),default=0)
            if any(counts[f]['rounds']>cfg['negotiation_round_limit'] for f in topics):
                phase='waiting_options';questions=['These terms do not yet meet our requirements. Do you have another independent commercial office with separate water and electricity bills within our budget?']
            else:
                # Ask at most two related questions. Existing answers are supplied
                # separately by preface_answers; never send the whole checklist.
                questions=questions[:2]
                decision['next_fields']=topics[:2]
                from .rental_requirements import NEGOTIABLE
                decision['negotiation_fields']=[f for f in topics[:2] if f in NEGOTIABLE]
        if state.get('unapproved_charges'):
            phase='negotiating';reasons.append('申请费、中介费等额外费用尚未授权，自动协商减免或替代方案')
            questions.insert(0,'Could you waive the additional application, broker or administrative charges mentioned, or offer an alternative without these charges? Our filming and letter-handling budgets do not authorize other fees. Please itemize any remaining mandatory charges.')
            questions=questions[:2]
        if not decision['missing'] and not questions:
            phase='application_preparing'
            questions=['The stated office conditions fit our requirements. Please send the lease application form, submission instructions and the list of required company documents. Please also send the draft lease and any applicable service agreement.']
            if not cfg['company_profile']:
                phase='awaiting_application_configuration'
                auto['configuration_missing']=['公司真实申请资料','所需文件及合法签约、支付接口（后续阶段）']
            else:
                auto.pop('configuration_missing',None)
                if auto.get('application_delivered'):
                    phase='awaiting_contract';questions=['Please confirm receipt of our application information and provide the draft lease and next processing steps.']
                    auto['configuration_missing']=['后续签约、付款及交付核验接口尚未接入']
                    if any(r.get('kind')=='contract_signed' for r in auto.get('execution_receipts',[])):
                        phase='awaiting_handover';questions=['We have recorded the signing service confirmation for this office. Please confirm the remaining payment and handover steps and provide any outstanding office documents or videos.']
                        from .rental_execution import configuration
                        auto['configuration_missing']=[r['name']+'服务尚未接入' for r in configuration(current_runtime) if r['kind'] in {'payment_settled','handover_verified'} and not r['configured']]
                else:
                    auto['application_payload']=cfg['company_profile']
                    questions=['Please process our rental application using the following authorized company information:\n'+cfg['company_profile']+'\nPlease confirm receipt and advise of any required attachments or next steps.']
                    auto['application_proposed']=True
            if not auto.get('application_delivered'):
                accepted=auto.get('accepted_service_quotes',{})
                charges=[]
                if 'video_fee' in accepted:charges.append('USD '+f"{accepted['video_fee']['total_usd']:g}"+' total, charged once, for the agreed filming and outdoor company-name signage scope')
                if 'mail_fee' in accepted:charges.append('USD '+f"{accepted['mail_fee']['total_usd']:g}"+' per month in total for receiving company letters and photographing/sending them')
                if charges:questions.insert(0,'We can proceed on the quoted service charges: '+'; '.join(charges)+'. This is not confirmation of a signed lease or a completed payment.')
        decision.update(status='collecting' if phase not in {'waiting_options'} else 'waiting_options',review_reasons=reasons)
    if phase in {'waiting_options','waiting_email','application_preparing','awaiting_application_configuration','awaiting_contract','awaiting_handover'}:
        decision['next_fields']=[];decision['negotiation_fields']=[]
    auto['phase']=phase;auto['phase_label']=PHASES[phase];auto['next_action']='；'.join(reasons) or PHASES[phase]
    auto['questions']=questions;auto['requires_human']=False
    state['automation']=auto;decision['automation']=copy.deepcopy(auto)
    return decision,questions


_CONFLICT_VARIANTS = {
    'formal': (
        'Please clarify the conflicting or incomplete details for this exact office before we proceed with the application.',
        'Could you clarify the conflicting or incomplete details for this exact office before we move ahead with the application?',
    ),
    'neutral': (
        'Please clarify the conflicting or incomplete details for this office before we proceed with the application.',
        'Could you clarify which details for this office are conflicting or incomplete before we proceed?',
    ),
    'casual': (
        'Could you clarify the conflicting or missing details for this office before we move ahead with the application?',
        'Can you clear up the conflicting or missing details for this office before we proceed?',
    ),
}

_HUMAN_INTENT_VARIANTS = {
    'formal': (
        'We handle rental enquiries through this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.',
        'Our rental enquiries are handled by this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.',
    ),
    'neutral': (
        'We handle rental enquiries through this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.',
        'This automated email assistant handles our rental enquiries. Please send the terms, questions or application instructions here so we can continue in writing.',
    ),
    'casual': (
        'We handle rental enquiries through this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.',
        'This is our automated email assistant handling rental enquiries. Send the terms, questions or application instructions here and we can keep going in writing.',
    ),
}

_BILL_NEGOTIATION_VARIANTS = {
    'formal': (
        'Could you arrange a legitimate {bill} for this specific premises, or recommend another office that meets this requirement?',
        'Could you provide a legitimate {bill} for this premises, or suggest another office that meets this requirement?',
    ),
    'neutral': (
        'Can you arrange a legitimate {bill} for this specific premises, or recommend another office meeting this requirement?',
        'Could you arrange a proper {bill} for this premises, or point us to another office that meets this requirement?',
    ),
    'casual': (
        'Can you sort out a legitimate {bill} for this premises, or suggest another office that meets this requirement?',
        'Is it possible to arrange a proper {bill} for this premises, or recommend another office that fits?',
    ),
}

_RECOMMEND_SERVICE_VARIANTS = {
    'formal': (
        'Could you recommend another suitable independent office whose provider can supply all required videos and letter-handling services?',
        'Could you suggest another independent office where the provider can supply the required videos and letter-handling services?',
    ),
    'neutral': (
        'Could you recommend another suitable independent office whose provider can supply all required videos and letter-handling services?',
        'Could you suggest another independent office that can provide the required videos and letter-handling services?',
    ),
    'casual': (
        'Could you point us to another independent office whose provider can handle all the required videos and letter handling?',
        'Do you know another independent office that can supply the required videos and letter-handling services?',
    ),
}

_DEPOSIT_NEGOTIATION_VARIANTS = {
    'formal': (
        'Could you accept a one-month deposit and rent paid monthly, instead of the proposed advance payment terms?',
        'Would you consider a one-month deposit with rent paid monthly rather than the proposed advance payment terms?',
    ),
    'neutral': (
        'Could you accept a one-month deposit and rent paid monthly, instead of the proposed advance payment terms?',
        'Would a one-month deposit with monthly rent work instead of the proposed advance payment terms?',
    ),
    'casual': (
        'Could you do a one-month deposit with rent paid monthly instead of the proposed advance payment terms?',
        "Would one month's deposit and monthly rent work instead of the advance payment terms you proposed?",
    ),
}

_CONDITIONS_APPLICATION_VARIANTS = {
    'formal': (
        'What application information is required before you can confirm these conditions? Please send the form and document checklist; the independent office and separate bills remain required.',
        'Could you confirm what application information is needed before these conditions can be confirmed? Please send the form and document checklist; the independent office and separate bills are still required.',
    ),
    'neutral': (
        'What application information do you need before you can confirm these conditions? Please send the form and document checklist; the independent office and separate bills remain required.',
        'Could you send the form and document checklist needed before these conditions can be confirmed? The independent office and separate bills remain required.',
    ),
    'casual': (
        'What do you need from us before you can confirm these conditions? Please send the form and document checklist; the independent office and separate bills still apply.',
        'Could you send the form and document checklist for confirming these conditions? The independent office and separate bills are still required.',
    ),
}

_UNAPPROVED_CHARGES_VARIANTS = {
    'formal': (
        'Could you waive the additional application, broker or administrative charges mentioned, or offer an alternative without these charges? Our filming and letter-handling budgets do not authorize other fees. Please itemize any remaining mandatory charges.',
        'Please consider waiving the additional application, broker or administrative charges mentioned, or offer an alternative without them. Our filming and letter-handling budgets do not authorize other fees; please itemize any remaining mandatory charges.',
    ),
    'neutral': (
        'Could you waive the additional application, broker or administrative charges mentioned, or offer an alternative without these charges? Our filming and letter-handling budgets do not authorize other fees. Please itemize any remaining mandatory charges.',
        'Can you waive the additional application, broker or administrative charges, or offer an alternative without them? Our filming and letter-handling budgets do not cover other fees. Please list any remaining mandatory charges.',
    ),
    'casual': (
        'Could you drop the extra application, broker or admin charges mentioned, or offer an alternative without them? Our filming and letter-handling budgets do not authorize other fees. Please itemize any mandatory charges that remain.',
        'Can you waive the extra application, broker or admin fees mentioned, or suggest an alternative without them? Other fees are not authorized by our filming and letter-handling budgets; please list any mandatory charges left.',
    ),
}

_AWAITING_HANDOVER_VARIANTS = {
    'formal': (
        'We have recorded the signing service confirmation for this office. Please confirm the remaining payment and handover steps and provide any outstanding office documents or videos.',
        'We have recorded the signing confirmation for this office. Could you confirm the remaining payment and handover steps, and send any outstanding office documents or videos?',
    ),
    'neutral': (
        'We have recorded the signing service confirmation for this office. Please confirm the remaining payment and handover steps and provide any outstanding office documents or videos.',
        'We have noted the signing confirmation for this office. Could you confirm the remaining payment and handover steps and send any outstanding office documents or videos?',
    ),
    'casual': (
        'We have the signing service confirmation for this office. Please confirm the remaining payment and handover steps and send any outstanding office documents or videos.',
        'We have noted the signing confirmation for this office. Can you confirm the remaining payment and handover steps and send any office documents or videos still outstanding?',
    ),
}

_CHARGE_NOTE_VARIANTS = {
    'formal': ('Please include any mandatory property charges in that total.',
               'Please make sure any mandatory property charges are included in that figure.'),
    'neutral': ('Please include any mandatory property charges in that total.',
                'Please make sure that total includes any mandatory property charges.'),
    'casual': ('Please include any mandatory property charges in that total.',
               'Please make sure any mandatory property charges are included.'),
}

_APPLICATION_PROFILE_VARIANTS = {
    'formal': (
        'Please process our rental application for {address} using the authorized company information below. Could you confirm receipt and advise of any required attachments or next steps?\n\n{profile}',
        'Please process our rental application for {address} with the authorized company information below. Please confirm receipt and let us know of any required attachments or next steps.\n\n{profile}',
    ),
    'neutral': (
        'Please process our rental application for {address} with the company information below. Could you confirm receipt and let us know about any required attachments or next steps?\n\n{profile}',
        'Could you process our rental application for {address} using the company details below? Please confirm receipt and advise on any required attachments or next steps.\n\n{profile}',
    ),
    'casual': (
        'Could you process our rental application for {address} using the company details below? Please confirm receipt and tell us if you need any attachments or next steps.\n\n{profile}',
        'Please process our rental application for {address} with the company details below. Can you confirm receipt and let us know about any attachments or next steps?\n\n{profile}',
    ),
}

_SERVICE_CHARGES_VARIANTS = {
    'formal': (
        'We can proceed with the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.',
        'We are able to proceed on the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.',
    ),
    'neutral': (
        'We can proceed on the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.',
        'We can go ahead with the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.',
    ),
    'casual': (
        "We can go ahead with the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.",
        "We're fine to proceed with the quoted service charges: {charges}. This is not confirmation of a signed lease or a completed payment.",
    ),
}

_VIDEO_FEE_OFFER_VARIANTS = {
    'formal': (
        'Could we agree on USD {offer} total for all indoor, outdoor and outdoor company-name sign filming, charged once?',
        'Would USD {offer} total for all indoor, outdoor and outdoor company-name sign filming, charged once, be acceptable?',
    ),
    'neutral': (
        'Could we agree on USD {offer} total for all indoor, outdoor and outdoor company-name sign filming, charged once?',
        'Would USD {offer} in total work for all indoor, outdoor and outdoor company-name sign filming, charged once?',
    ),
    'casual': (
        'Could we agree on USD {offer} total for all indoor, outdoor and outdoor company-name sign filming, charged once?',
        'Would USD {offer} total work for all indoor, outdoor and outdoor company-name sign filming, charged once?',
    ),
}


def _styled_automation_question(state, style_id, question):
    """Render one autonomous question in the contact's style without losing its business ask."""
    from .rental_requirements import _field_values, _formality_variant, value, _format_amount
    from .rentflow_agent.scenario_library import scenario_sentence
    values = _field_values(state)
    active = ('not_explicit_stop_request', 'signing_not_confirmed', 'payment_not_confirmed', 'identity_not_asked')
    q = str(question or '').strip()
    lower = q.lower()
    if lower.startswith('thank you for the update. we will wait'):
        return scenario_sentence(style_id, 'hold_refuse_stop', intent='wait', stage='hold_refuse_stop',
                                 active=active, values=values, salt='wait_update') or q
    if lower.startswith('please clarify the conflicting'):
        return _formality_variant(style_id, 'autonomy_conflict', _CONFLICT_VARIANTS)
    if lower.startswith('we handle rental enquiries through this automated email assistant'):
        return _formality_variant(style_id, 'autonomy_human_intent', _HUMAN_INTENT_VARIANTS)
    if lower.startswith('could you reduce the total monthly rent'):
        budget = scenario_sentence(style_id, 'budget', intent='quote_negotiation', stage='counteroffer',
                                   active=(*active, 'over_budget'), values=values, salt='autonomy_over_budget',
                                   required=('5,000',), exclude=('accept',))
        charge = _formality_variant(style_id, 'autonomy_charge', _CHARGE_NOTE_VARIANTS)
        alt = scenario_sentence(style_id, 'broker_referral', intent='ask_referral', stage='broker_referral',
                                active=active, values=values, salt='autonomy_budget_alt',
                                exclude=('broker', 'not available', 'no longer available', 'keep your other listings',
                                         'refer us to a colleague'))
        parts = [part for part in (budget, charge, alt) if part]
        return ' '.join(parts) if parts else q
    if lower.startswith('can you arrange a legitimate'):
        bill = 'waste collection bill' if 'waste collection' in lower else 'internet service bill'
        template = _formality_variant(style_id, f'autonomy_bill:{bill}', _BILL_NEGOTIATION_VARIANTS)
        return template.format(bill=bill)
    if lower.startswith('could you recommend another suitable independent office whose provider'):
        return _formality_variant(style_id, 'autonomy_service_referral', _RECOMMEND_SERVICE_VARIANTS)
    if lower.startswith('could you accept a one-month deposit'):
        return _formality_variant(style_id, 'autonomy_deposit', _DEPOSIT_NEGOTIATION_VARIANTS)
    if lower.startswith('could we agree on usd'):
        if 'receiving company letters' in lower:
            match = re.match(r'Could we agree on (USD [0-9,.]+ per month)', q)
            fee = match.group(1) if match else 'the proposed monthly fee'
            return scenario_sentence(style_id, 'mail_service', intent='mail_fee_question', stage='counteroffer',
                                     active=active, values={**values, 'fee': fee}, salt='autonomy_mail_offer',
                                     required=('per month',)) or q
        match = re.match(r'Could we agree on USD ([0-9,.]+) total', q)
        amount = match.group(1) if match else ''
        template = _formality_variant(style_id, 'autonomy_video_offer', _VIDEO_FEE_OFFER_VARIANTS)
        return template.format(offer=amount) if amount else q
    if lower.startswith('what application information is required'):
        return _formality_variant(style_id, 'autonomy_conditions', _CONDITIONS_APPLICATION_VARIANTS)
    if lower.startswith('these terms do not yet meet our requirements'):
        refusal = scenario_sentence(style_id, 'hold_refuse_stop', intent='refuse', stage='hold_refuse_stop',
                                    active=(*active, 'no_alternative_request'), values=values,
                                    salt='autonomy_terms_refuse')
        alt = scenario_sentence(style_id, 'broker_referral', intent='ask_referral', stage='broker_referral',
                                active=active, values=values, salt='autonomy_terms_alt',
                                exclude=('broker', 'not available', 'no longer available', 'keep your other listings',
                                         'refer us to a colleague'))
        text = ' '.join(part for part in (refusal, alt) if part)
        return text or q
    if lower.startswith('could you waive the additional'):
        return _formality_variant(style_id, 'autonomy_unapproved', _UNAPPROVED_CHARGES_VARIANTS)
    if lower.startswith('the stated office conditions fit'):
        first = scenario_sentence(style_id, 'application', intent='application_request', stage='application',
                                  active=active, values=values, salt='application_fit', required=('document',))
        second = scenario_sentence(style_id, 'application', intent='application_request', stage='application',
                                   active=active, values=values, salt='application_lease', required=('draft lease',))
        parts = [part for part in (first, second) if part]
        return ' '.join(parts) if parts else q
    if lower.startswith('please confirm receipt of our application'):
        receipt = scenario_sentence(style_id, 'application', intent='application_submit', stage='followup',
                                    active=active, values=values, salt='application_receipt')
        lease = scenario_sentence(style_id, 'application', intent='application_request', stage='application',
                                  active=active, values=values, salt='application_receipt_lease', required=('draft lease',))
        nxt = scenario_sentence(style_id, 'application', intent='application_request', stage='followup',
                                active=active, values=values, salt='application_receipt_next', required=('next steps',))
        parts = [part for part in (receipt, lease, nxt) if part]
        return ' '.join(parts) if parts else q
    if lower.startswith('we have recorded the signing service confirmation'):
        return _formality_variant(style_id, 'autonomy_handover', _AWAITING_HANDOVER_VARIANTS)
    if lower.startswith('please process our rental application'):
        profile = (q.split('information:\n', 1)[1].rsplit('\nPlease confirm receipt', 1)[0]
                   if 'information:\n' in q else '')
        template = _formality_variant(style_id, 'autonomy_profile', _APPLICATION_PROFILE_VARIANTS)
        return template.format(address='the office', profile=profile)
    if lower.startswith('we can proceed on the quoted service charges'):
        charges = q[len('We can proceed on the quoted service charges: '):]
        charges = charges.split('. This is not confirmation')[0].strip()
        template = _formality_variant(style_id, 'autonomy_charges', _SERVICE_CHARGES_VARIANTS)
        return template.format(charges=charges)
    return q


def outgoing_text(state,decision,default):
    questions=decision.get('automation',{}).get('questions',[])
    if not questions:return default
    from .rental_requirements import preface_answers,state_style
    from .rentflow_agent.styles import reply_greeting
    style_id=state_style(state);greeting=reply_greeting(style_id)
    if style_id!='standard':
        rendered=[]
        for question in questions:
            text=_styled_automation_question(state,style_id,question)
            if text and text not in rendered:
                rendered.append(text)
        questions=rendered or list(questions)
    body=greeting+'\n\n'+'\n\n'.join(questions)
    return preface_answers(state,body)


def delivered(db,case,message_key=None):
    child=json.loads(case['state_json']);auto=child.get('automation',{})
    if not auto.get('active') or not auto.get('application_proposed'):return
    if message_key is not None and case['last_message_key']!=str(message_key):return
    auto.update(application_delivered=True,application_proposed=False,phase='application_sent',phase_label='申请信息已发送，等待对方确认',next_action='自动等待申请回执、补件要求或合同',configuration_missing=['后续签约、付款及交付核验接口尚未接入'])
    child['automation']=auto;decision=json.loads(case['plan_json']);decision['automation']=auto
    from .rental_state import save_case_state
    save_case_state(db,case,child,decision)
    root=case['root_key'] or case['conversation_key']
    from .rental_contacts import event
    event(db,'automation.application_information_sent',{'message_key':str(message_key or '')},root,case['id'],'system')


def migrate_system_handoffs(app,db):
    if not enabled() or app.config.get('RENTAL_OPERATING_MODE')=='recovery':return 0
    from .rental_contacts import migrate_participant_links
    migrate_participant_links(db)
    from .rental_requirements import plan
    from .rental_contacts import suppression,event
    count=0
    for row in db.execute("SELECT * FROM rental_application_cases WHERE outcome NOT IN ('leased','lost')").fetchall():
        if row['assigned_to'] and not app.config.get('DEMO_MODE'):continue
        if suppression(db,row['recipient'],row['root_key'],row['conversation_key']):continue
        thread=db.execute('SELECT state,manual_handoff FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(row['account_id'],row['thread_key'])).fetchone()
        if thread and (thread['state']=='paused' or (thread['manual_handoff'] and not app.config.get('DEMO_MODE'))):continue
        state=json.loads(row['state_json'])
        if state.get('automation',{}).get('active'):continue
        if state.get('intent')=='human':state['intent']='business'
        decision,_=decide(state,plan(state),{},row['last_message_key'])
        db.execute('UPDATE rental_application_cases SET state_json=?,plan_json=?,status=?,assigned_to=\'\',needs_attention=\'\' WHERE id=?',
            (json.dumps(state,ensure_ascii=False),json.dumps(decision,ensure_ascii=False),decision['status'],row['id']))
        db.execute("UPDATE auto_reply_threads SET state='waiting_customer',manual_handoff=0 WHERE account_id=? AND thread_key=? AND state='handoff'",(row['account_id'],row['thread_key']))
        db.execute("UPDATE rental_tasks SET status='superseded',note='已切换为自动协商与申请流程' WHERE case_id=? AND kind IN ('handoff','fee_decision','human_reply','contact_review') AND status IN ('open','blocked')",(row['id'],))
        event(db,'automation.activated',{'phase':state['automation']['phase']},row['root_key'],row['id'],'system');count+=1
    return count


def application_payload(db,case):
    """Re-evaluate the latest facts and configured sender-owned information."""
    from .rental_requirements import plan
    from .rental_contacts import suppression
    if suppression(db,case['recipient'],case['root_key'],case['conversation_key']):return None
    state=json.loads(case['state_json'])
    if state.get('automation',{}).get('application_delivered') or case['outcome'] in {'leased','lost'}:return None
    decision,_=decide(state,plan(state),{},case['last_message_key'])
    if not state['automation'].get('application_proposed'):return None
    from .rental_fulfillment import package,package_note,company_fields
    from .rental_requirements import append_note
    source=db.execute('SELECT body FROM external_inbound WHERE account_id=? AND message_id=?',(case['account_id'],case['last_message_key'])).fetchone()
    pack=package(db,state,source['body'] if source else '',case)
    reply=outgoing_text(state,decision,'');note=package_note(db,pack)
    if note:reply=append_note(reply,note)
    import hashlib
    digest=json.dumps({'profile':policy(db)['company_profile'],'fields':company_fields(db),'documents':pack},sort_keys=True,ensure_ascii=False)
    return {'reply':reply,'application_documents':pack['references'],'profile_hash':hashlib.sha256(digest.encode()).hexdigest(),
        'source_message_key':case['last_message_key'],'state':state,'decision':decision}


def schedule_applications(app,db):
    if not enabled() or not policy(db)['company_profile']:return
    from .rental_workflow import task
    from .rental_fulfillment import document_payload
    for case in db.execute("SELECT * FROM rental_application_cases WHERE status='collecting' AND outcome NOT IN ('leased','lost')").fetchall():
        payload=document_payload(db,case)
        if payload:
            task(db,'auto_documents:'+str(case['id'])+':'+payload['profile_hash']+':'+str(case['version']),'auto_documents',root=case['root_key'],case=case['id'],account=case['account_id'],recipient=case['recipient'],thread=case['thread_key'],payload={k:v for k,v in payload.items() if k not in {'state','decision','reply'}},note='已补齐授权文件，自动补交申请材料',max_attempts=1)
    for case in db.execute("SELECT * FROM rental_application_cases WHERE status='collecting' AND outcome NOT IN ('leased','lost')").fetchall():
        auto=json.loads(case['state_json']).get('automation',{})
        if auto.get('phase') not in {'awaiting_application_configuration','application_preparing'}:continue
        payload=application_payload(db,case)
        if not payload:continue
        import hashlib
        source_hash=hashlib.sha256(str(payload['source_message_key']).encode()).hexdigest()[:12]
        task(db,'auto_application:'+str(case['id'])+':'+payload['profile_hash']+':'+source_hash,'auto_application',root=case['root_key'],case=case['id'],account=case['account_id'],
            recipient=case['recipient'],thread=case['thread_key'],payload={k:v for k,v in payload.items() if k not in {'state','decision','reply'}},note='配置已齐，系统自动排队发送真实申请信息')
