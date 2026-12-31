"""Pure turn processing shared by live replies and the no-mail conversation lab."""
import copy
import hashlib
import re

from .rental_evidence import conditional_bills, rent_total_uncertain
from .rental_identity import answer as identity_answer, suppresses_questions
from .rental_location_policy import active_field, current_location_policy
from .rental_quotes import merge_quotes, normalize_quotes

from .rental_requirements import (
    VERSION, LABELS, QUESTIONS, RequirementsError, apply_extraction, plan, reply_for, upgrade_state, preface_answers,
    state_style, styled_question, _formality_variant, _styled_answer,
)
from .rentflow_agent.scenario_library import scenario_sentence
from .rentflow_agent.styles import DEFAULT_STYLE, canonical_style_id, get_style, reply_greeting

BASE_KEYS={'intent','updates','questions','ambiguities','compensation_refusals'}
SWITCH=re.compile(r'\b(?:another|other|different|alternative|second)\s+(?:office|suite|unit|property|space)\b|另一(?:间|套|处)|另外.{0,3}(?:房|办公室)',re.I)
REFERENCE=re.compile(r'(?i:Suite|Unit|Office|Room)\s*[-#]?\s*(?:[A-Z](?![a-z])|\d[A-Za-z0-9-]*)\b')


def reference_key(reference):
    text=re.sub(r'[^\w]','',str(reference).casefold())
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def case_key(root_key,office_id):
    return root_key if office_id=='base' else root_key+'#office:'+office_id


def _citation(item,sources):
    if not isinstance(item,dict):raise RequirementsError('关联信息必须包含原文来源')
    sid=item.get('source_id','current');quote=item.get('evidence','')
    if not isinstance(sid,str) or sid not in sources or not isinstance(quote,str) or not quote or quote not in sources[sid]:
        raise RequirementsError('办公室或承诺的原话来源无效')
    return sid,quote


def _norm_text(value):
    return re.sub(r'[^\w]','',str(value or '').casefold())


def _scoped_reference(item,sources):
    sid,quote=_citation(item,sources)
    if sid!='current' and not sid.startswith(('attachment_','link_')):
        raise RequirementsError('办公室引用必须来自本轮正文、附件或已读房源资料')
    reference=item.get('reference','')
    if not isinstance(reference,str) or not reference.strip() or len(reference)>300 or _norm_text(reference) not in _norm_text(quote):
        raise RequirementsError('办公室引用必须来自本轮明确的地址、房号或原话')
    normalized=_norm_text(reference)
    if sid=='current' and any(_norm_text(marker) not in normalized for marker in REFERENCE.findall(quote)):
        raise RequirementsError('同一段包含不同办公室，需拆分条件原话')
    return reference.strip(),quote,sid


def _aggregate_yes(text):
    return bool(re.match(r'\s*(?:all\s+(?:yes|correct|right|good)|yes\s+to\s+all|everything\s+(?:yes|correct))\b',
                         str(text or ''), re.I))


def safe_extract(state,raw,sources,message_key,last_question=''):
    """Quarantine ungrounded fields and clarify them; never invent replacements."""
    state=copy.deepcopy(state)
    raw=raw if isinstance(raw,dict) else {}
    intent=raw.get('intent','business')
    intent_issue=not isinstance(intent,str) or intent not in {'business','courtesy','wait','stop_contact','human'}
    if intent_issue:intent='business'
    shell={'intent':intent,'updates':[],'questions':[]}
    shell['questions']=[q for q in raw.get('questions',[]) if isinstance(q,str) and q and q in sources.get('current','')][:12] if isinstance(raw.get('questions',[]),list) else []
    state=apply_extraction(state,shell,sources,message_key,last_question)
    issues=[{'field':'','code':'invalid_intent'}] if intent_issue else [];ambiguities=[]
    updates=raw.get('updates',[])
    if not isinstance(updates,list):updates=[];issues.append({'field':'','code':'invalid_updates'})
    if _aggregate_yes(sources.get('current','')) and len(updates)>1:
        # "All yes" cannot confirm several conditions in one message.
        issues.append({'field':'','code':'aggregate_yes_multiple'})
        updates=[]
    for update in updates[:len(LABELS)]:
        try:
            single={'intent':intent,'updates':[update],'questions':shell['questions']}
            state=apply_extraction(state,single,sources,message_key,last_question)
            ambiguities.extend(state.get('ambiguities',[]))
        except (RequirementsError,TypeError,KeyError,ValueError):
            field=update.get('field','') if isinstance(update,dict) else ''
            if (field=='monthly_rent' and update.get('source_id')=='current'
                    and isinstance(update.get('evidence'),str) and update['evidence']
                    and update['evidence'] in sources.get('current','')):
                if field in state.get('facts',{}):
                    state.setdefault('unverified_previous',{})[field]=state['facts'].pop(field)
            issues.append({'field':field if isinstance(field,str) and field in LABELS else '',
                           'code':'needs_clarification'})
    if raw.get('compensation_refusals'):
        try:
            state=apply_extraction(state,{'intent':intent,'updates':[],'questions':shell['questions'],
                'compensation_refusals':raw['compensation_refusals']},sources,message_key,last_question)
        except (RequirementsError,TypeError,ValueError):issues.append({'field':'','code':'unclear_paid_refusal'})
    # Do not lose an ambiguity discovered in an earlier individually validated item.
    state['validation_issues']=[issue for issue in issues if active_field(issue['field'])]
    # Keep historical evidence, but an obsolete address condition cannot block
    # automatic progression or trigger clarification in the current policy.
    inactive=[f for f in state.get('conflicts',{}) if not active_field(f)]
    for field in inactive:
        state.setdefault('historical_condition_conflicts',{})[field]=state['conflicts'].pop(field)
    state['ambiguities']=ambiguities
    state['reask_fields']=[f for f in state.get('reask_fields',[]) if state.get('facts',{}).get(f,{}).get('message_key')!=str(message_key)]
    state['questions']=shell['questions']
    return state


def _prepare(previous,property_id):
    style_id=previous.get('style_id') or state_style(previous)
    state=upgrade_state(previous) if previous.get('workflow_version') in {VERSION,'rental-application-v1'} else {
        'workflow_version':VERSION,'facts':{},'conflicts':{},'history':[]}
    if not isinstance(state.get('office_contexts'),dict):
        child={k:copy.deepcopy(v) for k,v in state.items() if k not in {'history','office_contexts','office_decisions'}}
        state['office_contexts']={'base':{'reference':'','property_id':str(property_id),'state':child}}
        state['active_office']='base'
    if style_id:
        state['style_id']=style_id
        for office in state.get('office_contexts',{}).values():
            if isinstance(office,dict) and isinstance(office.get('state'),dict):
                office['state']['style_id']=style_id
    return state


def _meta(raw,sources):
    metadata={'commitments':[],'conditions':[],'opportunities':[],'stop_scope':'','issues':[]}
    for name in ('commitments','conditions','opportunities'):
        values=raw.get(name,[])
        if not isinstance(values,list):metadata['issues'].append(name);continue
        for item in values[:12]:
            try:
                sid,quote=_citation(item,sources)
                if sid!='current':continue
                clean={'evidence':quote[:6000],'source_id':sid}
                for key in ('field','kind','condition','description','reference'):
                    value=item.get(key,'')
                    if not isinstance(value,str) or len(value)>1000:raise RequirementsError('关联信息格式错误')
                    if key in {'condition','description'} and value and value not in quote:
                        raise RequirementsError('条件与承诺必须引用原话')
                    clean[key]=value
                if name=='conditions' and clean['field'] not in LABELS:continue
                metadata[name].append(clean)
            except (RequirementsError,TypeError,ValueError):metadata['issues'].append(name)
    stop=raw.get('stop_scope')
    if isinstance(stop,dict):
        try:
            sid,_=_citation(stop,sources)
            if sid=='current' and isinstance(stop.get('scope'),str) and stop.get('scope') in {'contact','conversation','office'}:
                metadata['stop_scope']=stop['scope']
        except RequirementsError:pass
    return metadata


def _adapt_plan(child,metadata):
    decision=plan(child)
    reask=[f for f in child.get('reask_fields',[]) if active_field(f)]
    if reask and decision['status'] not in {'withdrawn','not_suitable'}:
        decision={**decision,'status':'collecting','missing':list(dict.fromkeys([*reask,*decision['missing']])),
                  'next_fields':reask[:2],'manual_reask':True}
    conditions={item['field']:item for item in metadata['conditions']}
    child.setdefault('conditions',{}).update(conditions)
    # A verified impossibility remains an impossibility; conditional availability
    # never turns an unverified hard requirement into true.
    missing_conditions=[f for f in decision['missing'] if f in child['conditions']]
    if missing_conditions and decision['status']=='collecting' and any(
        re.search(r'after.{0,25}(?:application|approval)|application.{0,20}first|申请.{0,15}(?:后|先)|先.{0,10}申请',
                  child['conditions'][f]['evidence'],re.I) for f in missing_conditions):
        decision={**decision,'status':'review_required','next_fields':[],
            'review_reasons':decision['review_reasons']+['对方明确要求先申请；有关条件仍未核实，需人工按前提处理']}
    issues=[i for i in child.get('validation_issues',[]) if active_field(i['field'])]
    if issues and decision['status'] not in {'withdrawn','not_suitable'}:
        fields=list(dict.fromkeys(i['field'] for i in issues if active_field(i['field']) and i['field'] in QUESTIONS))
        decision={**decision,'status':'collecting','next_fields':fields[:1] or decision['next_fields'][:1],
                  'clarification':True,'validation_issues':issues}
    detail=metadata.get('conversation_intent','')
    if detail=='no_options':
        decision={**decision,'status':'waiting_options','next_fields':[],'review_reasons':[]}
    if decision['status']=='not_suitable':decision['continue_contact']=True
    identity=child.get('identity_gate')
    if identity and decision['status'] not in {'withdrawn'} and suppresses_questions(identity,child):
        decision={**decision,'next_fields':[],'identity_suppressed':True,
                  'identity_invite': not bool(identity.get('pending'))}
    if (child.get('quotes') and decision['status']=='collecting'
            and not decision.get('identity_suppressed') and not decision.get('clarification')
            and not decision.get('conflict') and not decision.get('manual_reask')
            and not decision.get('negotiation_fields')
            and {'monthly_rent','rental_available'} & set(decision['missing'])):
        decision={**decision,'quote_followup':True,
                  'next_fields':['monthly_rent'] if 'monthly_rent' in decision['missing'] else ['rental_available']}
    if decision['status']=='collecting' and not decision.get('negotiation_fields') and not decision.get('clarification') and not decision.get('conflict') and not decision.get('manual_reask') and not decision.get('quote_followup') and not decision.get('identity_suppressed'):
        # Resolve eligibility and rental structure before optional service detail.
        priority=['rental_available','commercial_address','shared_office','independent_office',
                  'monthly_rent','independent_water_bill','independent_electricity_bill',
                  'sublease_allowed','b_tenant_a_guarantor','deposit_one_pay_one','rent_payment_methods']
        ordered=sorted(decision['missing'],key=lambda f:priority.index(f) if f in priority else len(priority)+list(QUESTIONS).index(f))
        decision['next_fields']=ordered[:1] if child.get('ambiguities') else ordered[:2]
    return decision


_WAITING_OPTIONS_VARIANTS = {
    'formal': (
        'Thank you for letting us know. We will keep your office in mind if a suitable independent commercial space becomes available, and we will respect your preferred timing for any follow-up.',
        'Thank you for the update. If a suitable independent commercial office becomes available later, please let us know. We will respect your preferred timing for any follow-up.',
    ),
    'neutral': (
        'Thanks for letting us know. Please keep us in mind if a suitable independent commercial office becomes available. We will respect your preferred timing for any further contact.',
        'Thanks for the update. If a suitable independent office becomes available later, please keep us in mind. We will respect your timing on any follow-up.',
    ),
    'casual': (
        'Thanks for the update. If a suitable independent office comes up later, please keep us in mind. We will respect your timing on any follow-up.',
        'Thanks for letting us know. If a suitable independent office opens up later, please get in touch. We will respect your timing on any follow-up.',
    ),
}

_VIEWING_VARIANTS = {
    'formal': (
        'Thank you for offering a viewing. We have noted the proposed arrangements; our team will confirm attendance rather than assume a booking.',
        'Thank you for the viewing offer. We have noted the proposed arrangements and will confirm attendance separately; no visit is booked yet.',
    ),
    'neutral': (
        'Thanks for offering a viewing. We have noted the proposed arrangements; our team will confirm attendance rather than assume a booking.',
        'Thanks for the viewing offer. We have noted the proposed arrangements and will confirm separately; no visit is booked yet.',
    ),
    'casual': (
        'Thanks for the viewing offer. We have noted the proposed timing and will confirm separately; no visit is booked yet.',
        'Thanks for offering a viewing. We have noted the proposed arrangements and will confirm separately; nothing is booked yet.',
    ),
}

_SCOPE_VARIANTS = {
    'formal': (
        'Thank you for the options. Which specific office, address or suite does each quoted rent and condition refer to? Please separate the details for each office so we can evaluate them accurately.',
        'Thank you for the options. Could you confirm which specific office, address or suite each quoted rent and condition belongs to? Please list the details separately for each office so we can assess them accurately.',
    ),
    'neutral': (
        'Thanks for the options. Which specific office, address or suite does each quoted rent and condition refer to? Please separate the details for each office so we can evaluate them accurately.',
        "Thanks for the options. Which specific office, address or suite does each quoted rent and condition belong to? Please list each office's details separately so we can assess them properly.",
    ),
    'casual': (
        "Thanks for the options. Which specific office, address or suite does each rent and condition belong to? Could you list each office's details separately so we can compare them?",
        'Thanks for the options. Which specific office, address or suite do these rents and conditions belong to? Please list each office separately so we can assess them accurately.',
    ),
}

_LISTING_VARIANTS = {
    'formal': ('Could you share the specific available independent offices, including the address or suite, size and total monthly rent?',
               'Please share the specific available independent offices, with the address or suite, size and total monthly rent.'),
    'neutral': ('Could you share the specific available independent offices, including the address or suite, size and total monthly rent?',
                'Please share the specific available independent offices, with the address or suite, size and total monthly rent.'),
    'casual': ('Could you share the specific independent offices that are available, with the address or suite, size and total monthly rent?',
               'Please share the specific independent offices available, with the address or suite, size and total monthly rent.'),
}

_CLARIFY_GENERIC_VARIANTS = {
    'formal': (
        'Could you clarify the point in your message so we can record it accurately?',
        'Could you clarify which detail in your message needs attention before we record it?',
    ),
    'neutral': (
        'Could you clarify which point in your message you mean so we can record it accurately?',
        'Could you clarify the detail in your message so we can record it accurately?',
    ),
    'casual': (
        'Could you clarify what you meant so we can record it accurately?',
        'Could you clarify which part of your message you mean so we can record it accurately?',
    ),
}


def _scope_question(style_id):
    canonical=canonical_style_id(style_id or DEFAULT_STYLE)
    if canonical==DEFAULT_STYLE:
        return ('Thank you for the options. Which specific office, address or suite does each quoted rent '
                'and condition refer to? Please separate the details for each office so we can evaluate them accurately.')
    return _formality_variant(canonical,'scope_ambiguous',_SCOPE_VARIANTS)


def _with_policy_answers(child, text, *, general=False):
    """Merge answers to the sender's policy questions into an early-exit reply."""
    from .rental_requirements import _policy_answers
    answers = _policy_answers(child, general=general)
    extra = [answer for answer in answers if answer and answer not in text]
    if not extra:
        return text
    greeting = reply_greeting(state_style(child))
    prefix = greeting + '\n\n'
    block = '\n\n'.join(extra)
    if text.startswith(prefix):
        return prefix + block + '\n\n' + text[len(prefix):]
    return prefix + block + '\n\n' + text


@current_location_policy
def _render(child,decision):
    style_id=state_style(child);greeting=reply_greeting(style_id)
    from .mail_content import short_confusion
    from .rental_autonomy import enabled as autonomous_mode
    current=child.get('current_business_text','').strip()
    if decision['status']=='waiting_options':
        if autonomous_mode():
            text=('Thank you for letting us know. We understand you do not have a suitable office of that size available at the moment. '
                'We do not have a fixed floor-area requirement, so please keep us in mind if another independent office within USD 5,000 per month becomes available, or let us know if a colleague could help.')
        elif style_id==DEFAULT_STYLE:
            text=('Thanks for letting us know. Please keep us in mind if a suitable independent commercial office '
                  'becomes available. We will respect your preferred timing for any further contact.')
        else:
            text=_formality_variant(style_id,'waiting_options',_WAITING_OPTIONS_VARIANTS)
        return _with_policy_answers(child, f'{greeting}\n\n{text}', general=False)
    if short_confusion(current) and decision['status'] not in {'withdrawn'}:
        text=('We are looking for an independent office to rent, not a shared or coworking space, with total monthly rent '
              'up to USD 5,000 and a flexible lease length. Are you the person who handles suitable offices for rent, '
              'or could you point us to the right contact?')
        return _with_policy_answers(child, f'{greeting}\n\n{text}', general=False)
    gate=child.get('identity_gate')
    if gate and decision.get('identity_suppressed'):
        parts=list(gate.get('answers') or [])
        from .rental_requirements import _policy_answers
        for item in _policy_answers(child, general=False):
            if item not in parts:
                parts.append(item)
        if decision.get('identity_invite'):
            parts.append('Please share the available properties and their terms.'
                         if gate.get('kind')=='precondition' else
                         'Please share the specific available offices and their terms.')
        return f'{greeting}\n\n' + ' '.join(dict.fromkeys(parts))
    if decision.get('continue_contact'):
        from .rental_requirements import progressive_discovery
        if progressive_discovery():
            text=_formality_variant(style_id,'progressive_alternative',{
                'formal':('Thank you for clarifying. Could you recommend another available independent commercial office within USD 5,000 per month? We are flexible on lease length.',),
                'neutral':('Thanks for clarifying. Do you have another available independent commercial office within USD 5,000 per month? We are flexible on lease length.',),
                'casual':('Thanks for letting us know. Is there another separate commercial office available within USD 5,000 a month? Lease length is flexible.',)})
            return _with_policy_answers(child, f'{greeting}\n\n{text}', general=False)
        if style_id==DEFAULT_STYLE:
            text=('Thank you for clarifying. This particular office does not meet our requirements. '
                    'Do you have or know of another available independent commercial office, not shared/coworking, '
                    'with full separate water and electricity bills and a monthly rent of no more than USD 5,000? '
                    'We are flexible on lease length.')
            return _with_policy_answers(child, f'{greeting}\n\n{text}', general=False)
        active=('not_explicit_stop_request','signing_not_confirmed','payment_not_confirmed','identity_not_asked')
        refusal=_styled_answer(child,'hold_refuse_stop','refuse','hold_refuse_stop',
                               active=(*active,'no_alternative_request'),salt='not_suitable')
        alternative=scenario_sentence(style_id,'broker_referral',intent='ask_referral',stage='broker_referral',
                                      active=active,values={'address':'the office','budget':'US$5,000'},
                                      salt='continue_contact',
                                      exclude=('broker','not available','no longer available','keep your other listings',
                                               'refer us to a colleague'))
        text=' '.join(part for part in (refusal,alternative) if part).strip()
        if not text:
            text=('This particular office does not meet our requirements. Do you have or know of another available '
                  'independent commercial office within our budget?')
        return _with_policy_answers(child, f'{greeting}\n\n{text}', general=False)
    from .rental_requirements import _policy_answers
    listing_fields={'rental_available','shared_office','independent_office','monthly_rent'}
    if (not child.get('facts') and not child.get('quotes') and decision['status']=='collecting'
            and not decision.get('clarification') and not decision.get('conflict')
            and not decision.get('manual_reask') and not decision.get('negotiation_fields')
            and not decision.get('quote_followup') and not decision.get('identity_suppressed')
            and child.get('questions')
            and set(decision.get('next_fields',[])) <= listing_fields):
        answers=_policy_answers(child)
        if not any('?' in item for item in answers):
            if style_id==DEFAULT_STYLE:
                invitation='Could you share the specific available independent offices, including the address or suite, size and total monthly rent?'
            else:
                invitation=_formality_variant(style_id,'listing_request',_LISTING_VARIANTS)
            return preface_answers(child,f'{greeting}\n\n{invitation}')
        return preface_answers(child,greeting+'\n\n').rstrip()
    body=reply_for(child,decision)
    if decision.get('clarification'):
        fields=[f for f in decision.get('next_fields',[]) if f in QUESTIONS]
        if fields:
            question=styled_question(child,fields[0],salt=f'clarify_{fields[0]}') or QUESTIONS[fields[0]]
        elif style_id==DEFAULT_STYLE:
            question='Could you clarify the rental detail or question in your message?'
        else:
            question=_formality_variant(style_id,'clarify_generic',_CLARIFY_GENERIC_VARIANTS)
        body=f'{greeting}\n\n{question}'
    if metadata_opportunities:=child.get('opportunities'):
        if any(i.get('kind')=='viewing' for i in metadata_opportunities):
            prefix=greeting+'\n\n'
            if style_id==DEFAULT_STYLE:
                viewing=('Thank you for offering a viewing. We have noted the proposed arrangements; '
                         'our team will confirm attendance rather than assume a booking.')
            else:
                viewing=_formality_variant(style_id,'viewing_opportunity',_VIEWING_VARIANTS)
            body=body.replace(prefix,prefix+viewing+'\n\n',1)
    return body


def process_turn(previous,raw,sources,message_key,property_id,last_question='',actual_question_confirmed=True,controlled_offices=None,preferences=None):
    from .mail_content import current_business_text,conversation_control,normalize_dialogue,no_current_options
    from .rental_autonomy import enabled as autonomous
    sources={**sources,'current':current_business_text(sources.get('current',''))}
    control,control_reason=conversation_control(sources.get('current',''),autonomous())
    if autonomous():
        raw=normalize_dialogue(raw,sources['current'])
        from .call_requests import requested
        if requested(sources['current']) and not control and raw.get('intent')=='human':raw['intent']='business'
        if not control and raw.get('intent')=='human' and identity_answer(sources['current'],preferences):
            raw['intent']='business'
    if control:
        raw={'intent':'stop_contact' if control=='stop' else 'human','updates':[],'questions':[]}
    prior_replies=[]
    if isinstance(previous,dict):
        for item in previous.get('history') or []:
            if isinstance(item,dict) and item.get('speaker')=='assistant' and item.get('text'):
                prior_replies.append(str(item['text']))
        for item in previous.get('recent_replies') or []:
            if isinstance(item,str) and item.strip():
                prior_replies.append(item)
    prior_replies=list(dict.fromkeys(prior_replies))[-6:]
    state=_prepare(previous,property_id);contexts=state['office_contexts'];active=state.get('active_office','base')
    if active not in contexts:active=next(iter(contexts))
    raw=raw if isinstance(raw,dict) else {}
    if re.fullmatch(r'\s*(?:yes|no|是|否|不是|不)[.!。！\s]*',sources.get('current',''),re.I) and raw.get('intent') in ('human','stop_contact'):
        raw={k:v for k,v in raw.items() if k!='stop_scope'}
        raw['intent']='business'
    metadata=_meta(raw,sources)
    if control:metadata['control_reason']=control_reason
    if control=='stop':metadata['stop_scope']='contact'
    detail=raw.get('conversation_intent','')
    metadata['conversation_intent']=detail if isinstance(detail,str) and detail in {'viewing','application_offer','no_options'} else ''
    if detail=='no_options' and not no_current_options(sources.get('current','')):metadata['conversation_intent']=''
    current=sources.get('current','');groups=[];scope_problem=False
    office_items=raw.get('offices')
    top_questions=[q for q in raw.get('questions',[]) if isinstance(q,str) and q and q in current] if isinstance(raw.get('questions'),list) else []
    if isinstance(office_items,list) and office_items:
        for item in office_items[:8]:
            try:
                ref,quote,sid=_scoped_reference(item,sources)
                extraction=item.get('extraction',{})
                if not isinstance(extraction,dict):raise RequirementsError('办公室事实格式错误')
                if top_questions:
                    extraction={**extraction,'questions':list(dict.fromkeys([*(extraction.get('questions') or []),*top_questions]))}
                if sid=='current':
                    group_sources={'current':quote}
                else:
                    group_sources={**({'current':current} if current else {}),sid:sources[sid]}
                groups.append((reference_key(ref),ref,extraction,group_sources))
            except RequirementsError:scope_problem=True
    elif isinstance(raw.get('office_reference'),dict):
        try:
            ref,quote,sid=_scoped_reference(raw['office_reference'],sources)
            if sid=='current':
                group_sources={'current':quote}
            else:
                group_sources={**({'current':current} if current else {}),sid:sources[sid]}
            groups=[(reference_key(ref),ref,{k:v for k,v in raw.items() if k in BASE_KEYS},group_sources)]
        except RequirementsError:scope_problem=True
    else:
        known_ref=contexts[active]['reference'] or contexts[active].get('property_id','')
        markers=REFERENCE.findall(current_business_text(current))
        known_norm=re.sub(r'[^\w]','',known_ref.casefold())
        different_marker=any(re.sub(r'[^\w]','',r.casefold())!=known_norm for r in markers)
        has_old=bool(contexts[active]['state'].get('facts'))
        previous_offices={t['office_id'] for t in state.get('last_question_targets',[])}
        if not control and has_old and (SWITCH.search(current_business_text(current)) or different_marker or (len(previous_offices)>1 and raw.get('updates'))):
            scope_problem=True
        else:
            scoped_sources={'current':current} if len(contexts)>1 else sources
            groups=[(active,contexts[active]['reference'],{k:v for k,v in raw.items() if k in BASE_KEYS},scoped_sources)]
    if len({g[0] for g in groups})!=len(groups):scope_problem=True
    if not groups or scope_problem:
        # No price or utility update is applied until the room is unambiguous.
        office=contexts[active];child=copy.deepcopy(office['state']);child['validation_issues']=[{'field':'','code':'office_scope_unclear'}]
        decision={'status':'collecting','missing':plan(child)['missing'],'next_fields':[],
                  'review_reasons':['请先明确本轮条件属于哪一间办公室，未沿用其他办公室的条件'],'clarification':True}
        office['state']=child
        reply=f"{reply_greeting(state_style(state))}\n\n{_scope_question(state_style(state))}"
        questions=raw.get('questions',[])
        if not isinstance(questions,list):questions=[]
        reply=preface_answers({'reply_preferences':dict(preferences or {}),'intent':'business',
            'style_id':state.get('style_id'),'current_message_key':str(message_key),
            'recent_replies':list(prior_replies),
            'questions':[q for q in questions if isinstance(q,str) and q and q in current]},reply)
        from .rentflow_agent.prompt_guard import sanitize_live_reply
        reply,_guard_report=sanitize_live_reply(reply)
        state['recent_replies']=list(prior_replies)
        return state,[(active,office,child,decision)],{'reply':reply,'active_plan':decision,
            'handoff_after_send':False,'stop_contact':False,'metadata':metadata,'clarification':True,'scope_ambiguous':True}
    results=[];bodies=[];targets=[]
    previous_targets=state.get('last_question_targets',[])
    for office_id,ref,extraction,scoped_sources in groups:
        if office_id in (controlled_offices or set()):continue
        if office_id not in contexts:
            contexts[office_id]={'reference':ref,'property_id':ref,'state':{'workflow_version':VERSION,'facts':{},'conflicts':{},'style_id':state.get('style_id','standard')}}
        office=contexts[office_id];child=copy.deepcopy(office['state'])
        child['reply_preferences']=dict(preferences or {})
        child['current_business_text']=sources['current']
        child['current_message_key']=str(message_key)
        child['recent_replies']=list(prior_replies)
        child['office_reference']=ref
        child['identity_gate']=identity_answer(sources['current'],preferences,style_id=state_style(state),salt=str(message_key)) or None
        # Bare acknowledgements can only answer a single actually submitted target.
        allowed=actual_question_confirmed and (not previous_targets or (len(previous_targets)==1 and previous_targets[0]['office_id']==office_id))
        if not allowed:
            child['last_asked_fields']=[];child['last_negotiation_fields']=[]
        elif len(previous_targets)==1:
            child['last_asked_fields']=[previous_targets[0]['field']]
            child['last_negotiation_fields']=child['last_asked_fields'] if previous_targets[0].get('negotiation') else []
        scoped_metadata={**metadata,**{name:[i for i in metadata[name] if (not i.get('reference') and len(groups)==1) or i.get('reference')==ref] for name in ('conditions','commitments','opportunities')}}
        inferred_conditions=conditional_bills(scoped_sources.get('current',''))
        explicit_fields={item['field'] for item in scoped_metadata['conditions']}
        scoped_metadata['conditions']=[*scoped_metadata['conditions'],
            *(item for field,item in inferred_conditions.items() if field not in explicit_fields)]
        if rent_total_uncertain(scoped_sources.get('current','')):
            if 'monthly_rent' in child.get('facts',{}):
                child.setdefault('unverified_previous',{})['monthly_rent']=child['facts'].pop('monthly_rent')
        conditional={i['field'] for i in scoped_metadata['conditions']}
        for field in conditional:
            if field in child.get('facts',{}):child.setdefault('conditional_previous',{})[field]=child['facts'].pop(field)
        extraction=copy.deepcopy(extraction)
        if isinstance(extraction.get('updates'),list):extraction['updates']=[u for u in extraction['updates'] if not (isinstance(u,dict) and u.get('field') in conditional)]
        raw_quotes=extraction.get('quotes') if isinstance(extraction.get('quotes'),list) else (
            raw.get('quotes') if len(groups)==1 and isinstance(raw.get('quotes'),list) else [])
        if raw_quotes:
            merge_quotes(child,normalize_quotes(raw_quotes,sources,message_key))
        child.pop('recent_changes',None)
        child=safe_extract(child,extraction,scoped_sources,message_key,last_question)
        from .rental_autonomy import enabled as autonomous
        if autonomous():
            from .rental_extra_fees import update as update_extra_fees
            child['unapproved_charges']=update_extra_fees(child.get('unapproved_charges'),scoped_sources.get('current',''),message_key)
        for field,item in child.get('facts',{}).items():
            if item.get('message_key')==str(message_key) and field not in conditional:
                child.get('conditions',{}).pop(field,None)
        child['opportunities']=scoped_metadata['opportunities']
        child['commitments']=scoped_metadata['commitments']
        decision=_adapt_plan(child,scoped_metadata)
        if control=='human':decision={**decision,'status':'review_required','next_fields':[],'review_reasons':decision['review_reasons']+[control_reason]}
        from .rental_autonomy import enabled as autonomous,decide,outgoing_text
        if autonomous():decision,_=decide(child,decision,scoped_metadata,message_key)
        child['last_asked_fields']=decision['next_fields'] if child.get('intent')=='business' else []
        child['last_negotiation_fields']=decision.get('negotiation_fields',[]) if child.get('intent')=='business' else []
        office['state']=child;office['decision']=decision;active=office_id;results.append((office_id,office,child,decision))
        body='' if control=='human' else _render(child,decision)
        if autonomous():body=outgoing_text(child,decision,_render(child,decision))
        if body:bodies.append((ref,body))
        targets.extend({'office_id':office_id,'field':f,'negotiation':f in decision.get('negotiation_fields',[])} for f in child['last_asked_fields'])
    if not results:
        decision={'status':'application_in_progress','missing':[],'next_fields':[],'review_reasons':['此办公室由人工跟进']}
        return state,[],{'reply':'','active_plan':decision,'handoff_after_send':False,'stop_contact':False,'metadata':metadata}
    child=contexts[active]['state'];state.update({k:copy.deepcopy(v) for k,v in child.items() if k!='office_contexts'})
    state.update(office_contexts=contexts,active_office=active,last_question_targets=targets)
    stop=any(item[3]['status']=='withdrawn' for item in results)
    if stop:
        scope=metadata['stop_scope'] or ('contact' if re.search(r'unsubscribe|stop (?:all )?(?:email|contact)|do not contact|don.t contact|不要再联系|退订',current,re.I) else 'conversation')
        metadata['stop_scope']=scope
        if scope!='office':bodies=[]
    if len(bodies)==1:reply=bodies[0][1]
    else:
        greeting=reply_greeting(state_style(state))
        parts=[f"Regarding {ref or 'this office'}:\n"+body.removeprefix(greeting+'\n\n') for ref,body in bodies]
        reply=greeting+'\n\n'+'\n\n'.join(parts) if parts else ''
    from .rentflow_agent.prompt_guard import sanitize_live_reply
    reply,_guard_report=sanitize_live_reply(reply)
    recent_replies=[*prior_replies,*([reply] if reply else [])][-6:]
    for _,office,child_state,_decision in results:
        child_state['recent_replies']=list(recent_replies)
    state['recent_replies']=list(recent_replies)
    other_collecting=any(office_id not in (controlled_offices or set()) and (office.get('reference') or office['state'].get('facts'))
        and office.get('decision',plan(office['state']))['status'] in {'collecting','waiting_options'} for office_id,office in contexts.items())
    terminal=all(i[3]['status'] in {'ready_for_application','review_required'} for i in results) and not other_collecting
    return state,results,{'reply':reply,'active_plan':results[-1][3],
        'handoff_after_send':bool(reply and terminal and not autonomous()),'stop_contact':stop and metadata['stop_scope']!='office',
        'metadata':metadata,'human_control':control=='human' and not autonomous(),'clarification':any(i[3].get('clarification') for i in results)}


DIALOGUE_EXTENSION='''
Optional multi-office output: offices=[{"reference":"verbatim address/suite","source_id":"current|attachment_N|link_N","evidence":"contiguous paragraph for THIS office including its reference","extraction":{intent,updates,questions,ambiguities,compensation_refusals}}]. Each update's evidence must occur inside that office paragraph/source. Never copy facts between offices. For a single explicitly identified office you may use office_reference={reference,source_id,evidence} with the ordinary top-level extraction. When changing offices always supply its explicit reference. If multiple offices are offered, scope each set separately, never put mixed facts in top-level updates. Brochure attachments (source_id attachment_N) can define separate offices when each office has its own reference in the quoted attachment text.
Optional quotes=[...] records per-property/per-suite rate quotes and areas from the current mail, attachments or read listing pages; see the extraction rules. A per-square-foot or base-only quote is not a confirmed total monthly rent.
Optional commitments/conditions/opportunities are lists of {field,kind,source_id,evidence,description,condition,reference}. Evidence must be verbatim current mail; description and condition must themselves be verbatim parts of it. Do not invent dates. conditions mark requirements available only AFTER a prerequisite, not already satisfied. opportunities kind is viewing/application_offer. conversation_intent may be viewing/application_offer/no_options. No available office is not the same as stop all contact.
Optional stop_scope={scope:"contact|conversation|office",source_id,evidence} must reflect the actual scope requested. Do not infer global unsubscribe from one unsuitable room.
For an unclear currency/unit or unsupported claim, omit that uncertain update and keep other grounded facts; do not guess USD from a bare $.
'''
