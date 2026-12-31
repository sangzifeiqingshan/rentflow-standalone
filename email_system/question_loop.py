"""Atomic incoming questions, authorized fact resolution and delivery-aware closure."""
import copy
import re

CONTRACT='atomic-question-loop-v1'
TOPICS={
 'payment_execution':('付款或签署请求',r'\b(?:(?:can|could|would|will) you (?:please )?|please )(?:wire|pay|transfer|sign)\b'),
 'company_profile':('公司介绍',r'\b(?:about (?:your |the )?company|company (?:information|details|profile|overview|background|introduction)|(?:information|details) (?:about|on) (?:your |the )?company)\b|公司(?:具体信息|详细信息|介绍|资料)|贵公司(?:的)?(?:具体|详细)?信息'),
 'company_name':('公司名称',r"\b(?:company(?:'s)?\s+(?:(?:legal|registered)\s+)?name|(?:legal|registered)\s+(?:entity|business)\s+name|legal entity|entity name|name of (?:your |the )?company|(?:what|which) company)\b|\byour company(?: please)?(?=\s*[?,.]|$)|\bcompany(?=\s*,\s*(?:website|intended|budget|lease))|公司(?:全称|名称|名)"),
 'contact_name':('联系人姓名',r'\b(?:your name|contact name|who am i communicating with|who are you)\b|联系人姓名|你叫什么'),
 'business_activity':('公司主营业务',r'\b(?:business(?!\s+name)(?:\s+(?:activity|type))?|what (?:does|do).{0,20}(?:company|you) do)\b|主营业务|经营范围|做什么业务'),
 'rental_use':('租赁用途',r'\b(?:(?:rental|intended|proposed|leasing)\s+(?:use|purpose)|type of use|warehouse|(?:office|space).{0,12}used for|use (?:of|for) (?:the |this )?(?:space|office|property)|what.{0,20}use.{0,20}(?:space|office))\b|租赁用途|租房用途|办公用途'),
 'budget':('租金预算',r'\b(?:budget|afford|spending limit|how much.{0,15}(?:spend|pay|afford))\b|预算'),
 'lease_term':('租期',r'\b(?:lease (?:term|length|duration)|rental (?:term|duration)|term|for how many months|how long(?:.{0,25}(?:lease|rent|stay))?)\b|租期|租赁期限'),
 'payment_method':('付款方式',r'\b(?:payment (?:methods?|forms?)|(?:method|form) of payment|how\s+(?:(?:do|will|would|can)\s+)?you\s+(?:pay|make payments)|pay (?:by|via|with))\b|付款方式|支付方式'),
 'deposit_terms':('押金及预付条件',r'\b(?:deposit|prepaid rent|prepayment)\b|押金|预付'),
 'website':('公司官网',r'\b(?:website|web site|company url)\b|官网|网址'),
 'location':('地区要求',r'\b(?:locations?|which cit\w*|what cit\w*|which area|what area|where in|would you like an? office in|where.{0,25}(?:looking|office|space))\b|城市|地区|地段'),
 'office_size':('面积要求',r'\b(?:office size|size|square feet|square footage|how much space|how large of space|floor area)\b|面积'),
 'phone':('电话沟通',r'\b(?:call|phone|telephone|name and number)\b|电话|通话'),
 'office_count':('办公室数量',r'\b(?:how many offices|number of offices)\b|几间办公室|办公室数量'),
 'reception':('前台要求',r'\breception(?: area)?\b|前台'),
 'break_room':('休息室要求',r'\bbreak room\b|休息室'),
 'budget_scope':('预算与附加费用范围',r'\b(?:include NNN|NNN fees|additional charges|in addition to|all.in budget)\b|预算是否包含|是否另付'),
 'headcount':('人员数量',r'\b(?:headcount|employees|staff|how many people)\b|员工人数|员工数量|几个人'),
 'tax_id':('税号或登记编号',r'\b(?:ein|tax id|tax number|registration number)\b|税号|登记编号'),
 'move_in_date':('入住日期',r'\b(?:move.in date|start date|when.{0,20}(?:move|start|occupy))\b|入住日期|什么时候入住'),
 'viewing':('看房安排',r'\b(?:viewing|tour|visit)\b|看房|参观'),
 'guarantor':('担保方信息',r'\b(?:guarantor|guarantee)\b|担保方|担保公司'),
 'other':('其他问题',r'(?!)'),
}


def _hits(text):
    hits=[]
    for topic,(_label,pattern) in TOPICS.items():
        for match in re.finditer(pattern,text,re.I):hits.append((match.start(),match.end(),topic))
    # A company legal/business name is one facet, not also a business activity.
    hits=[h for h in hits if not any(a<=h[0] and b>=h[1] and topic=='company_name' and h[2]=='business_activity' for a,b,topic in hits)]
    hits=[h for h in hits if not any(a<=h[0] and b>=h[1] and topic=='company_profile' and h[2] in {'company_name','business_activity'} for a,b,topic in hits)]
    if any(h[2]=='payment_execution' for h in hits):
        hits=[h for h in hits if h[2] not in {'deposit_terms','payment_method'}]
    # A quoted budget in an "include NNN?" question is a premise, not a new
    # independent request to state that amount. Preserve the actual scope ask.
    if any(h[2]=='budget_scope' for h in hits) and not re.search(r'(?i)what.{0,15}budget|state.{0,15}budget|预算是多少',text):
        hits=[h for h in hits if h[2]!='budget']
    return sorted(hits)


def atomize(questions,current,inventory=()):
    """A model splits semantics; lexical facets prevent merging common compound asks.

    Focus text and enclosing evidence are literal. Labels never become evidence.
    Deterministic fallback adds missed facets, not a duplicate parent question.
    """
    output=[]
    def add(item,fallback=False):
        quote=item['evidence']['quote'];text=item['text'];ref=item.get('property_ref','')
        if re.fullmatch(r'(?i)\s*(?:(?:can|could|would) you(?: please)? )?(?:please )?(?:answer|address) (?:the )?following questions\s*[:?]?\s*',text):return
        if re.fullmatch(r'(?i)\s*please (?:provide|confirm|send)(?: the following(?: details| information)?)?\s*:\s*',text):return
        # Do not turn a statement explicitly declining information into a request.
        if re.match(r"(?i)^\s*(?:we (?:do not|don't) need|no need|not asking|无需|不用提供)",text):return
        hits=[];topics_seen=set()
        for hit in _hits(text):
            if hit[2] not in topics_seen:hits.append(hit);topics_seen.add(hit[2])
        declared=item.get('topic')
        # One lexical hit is a hint, not a veto of grounded semantic meaning
        # (e.g. registered company address versus an office search location).
        if len(hits)<=1 and item.get('semantic_request') and isinstance(declared,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,79}',declared) and not any(h[2] in {'company_profile','payment_execution'} for h in hits):
            hits=[]
        if not hits:
            if fallback and any(q['text'] in text and (quote in q['evidence']['quote'] or q['evidence']['quote'] in quote) for q in output):return
            topic=item.get('topic') if isinstance(item.get('topic'),str) and re.fullmatch(r'[a-z][a-z0-9_]{0,79}',item['topic']) else 'other'
            candidates=[(text,topic)]
        else:candidates=[(text if len(hits)==1 else text[a:b],topic) for a,b,topic in hits]
        for focus,topic in candidates:
            duplicate=any(q['topic']==topic and (q['property_ref']==ref or fallback and not ref) and
                ((fallback and (quote in q['evidence']['quote'] or q['evidence']['quote'] in quote)) or
                 ((q['text'] in focus or focus in q['text']) and (quote in q['evidence']['quote'] or q['evidence']['quote'] in quote)))
                for q in output)
            if duplicate:continue
            label=TOPICS.get(topic,(topic,''))[0]
            output.append({'id':'q'+str(len(output)+1),'text':focus,'topic':topic,'label':label,
                'normalized_question':str(item.get('normalized_question') or label)[:500] if len(hits)<=1 and item.get('topic')==topic else label,
                'semantic_request':str(item.get('semantic_request') or '')[:1500] if len(hits)<=1 else '',
                'context_evidence':copy.deepcopy(item.get('context_evidence',[])),
                'property_ref':ref,'evidence':copy.deepcopy(item['evidence'])})
    for item in questions:add(item)
    in_list=False
    for line in current.splitlines():
        if re.fullmatch(r'(?i)\s*please (?:provide|confirm|send)(?: the following(?: details| information)?)?\s*:\s*',line):in_list=True;continue
        if not line.strip():continue
        if in_list:
            focus=re.sub(r'^\s*(?:[-*•]|\d+[.)])\s*','',line).strip()
            if len(focus)<150 and _hits(focus) and not re.search(r'[:=]',focus):
                add({'text':focus,'property_ref':'','evidence':{'source_id':'current','quote':focus}},True)
            else:in_list=False
    for text in inventory:
        if text and text in current:add({'text':text,'property_ref':'','evidence':{'source_id':'current','quote':text}},True)
    if len(output)>40:raise ValueError('独立问题超过40项，需要分批核对，不能截断后发送')
    return output


SOURCES={
 'payment_execution':['policy.payment_and_signing'],
 'company_profile':['company.legal_name','company.business_activity','company.website'],
 'company_name':['company.legal_name'], 'business_activity':['company.business_activity'],
 'contact_name':['policy.contact_name'],
 'rental_use':['company.business_activity','policy.business_purpose'],
 'budget':['policy.monthly_rent_limit'], 'lease_term':['policy.lease_length'],
 'budget_scope':['policy.monthly_rent_limit','policy.budget_scope'],
 'deposit_terms':['policy.deposit_months','policy.prepaid_months'],
 'website':['company.website'], 'location':['policy.search_area'], 'office_size':['policy.office_size'],
 'phone':['policy.phone_handling','decision.phone_request_recorded'],
}


def decisions(questions,ledger,offices):
    answers=[];asks=[]
    for q in questions:
        topic=q.get('topic','other');refs=[s for s in SOURCES.get(topic,[]) if s in ledger and ledger[s]['certainty']=='confirmed']
        # Payment method is not the same as deposit/period, nor proof of an
        # accepted transfer. Ask what the landlord accepts; never invent ours.
        company_only=topic in {'company_profile','company_name','business_activity','website','tax_id','headcount','guarantor'}
        if refs:disposition='answer';status='ready'
        elif topic in {'payment_method','budget_scope'}:disposition='clarify';status='pending_clarification'
        else:disposition='defer';status='pending_human'
        known_payment=topic=='payment_method' and any(v['kind']=='office' and k.endswith('.rent_payment_methods') and v['certainty']=='confirmed'
            and (not q.get('property_ref') and len(offices)==1 or any(o['id']==v['office'] and o['reference']==q.get('property_ref') for o in offices)) for k,v in ledger.items())
        if known_payment:disposition='defer';status='pending_human'
        answer={**q,'support_ids':refs,'answer_kind':'supported' if refs else 'clarification' if disposition=='clarify' else 'deferred',
            'topics':[topic],'company_only_sources':company_only,'must_answer':disposition=='answer',
            'disposition':disposition,'status':status,
            'reason':'已匹配当前授权事实' if refs else '对方已提供付款选项，但尚无我方授权选择；不重复问、不自动承诺支付' if known_payment else '需要对方补充计费或收款条件，不承诺支付' if disposition=='clarify' else '当前授权资料未覆盖，内部保留待确认；本封不编造也不暗示已知'}
        if topic=='company_profile' and refs:
            missing=[s for s in SOURCES[topic] if s not in refs]
            answer.update(required_support_ids=refs,coverage='partial' if missing else 'complete',missing_aspects=missing)
            if missing:answer.update(status='pending_human',reason='先介绍已授权公司信息，缺少的资料保留待确认，不冒充完整回答')
        if disposition=='clarify':
            aid='question.'+q['id'];answer['clarification_ask_id']=aid
            target=[o['id'] for o in offices if q.get('property_ref') and q['property_ref']==o['reference']]
            asks.append({'id':aid,'office':target[0] if len(target)==1 else '', 'property_ref':q.get('property_ref',''),
                'field':'','purpose':'ask_for_full_monthly_total_including_NNN_and_mandatory_charges_without_accepting_extra_fees' if topic=='budget_scope' else 'ask_which_payment_methods_the_landlord_accepts_without_promising_any_payment',
                'required':True,'question_id':q['id']})
        answers.append(answer)
    return answers,asks


def attach(plan,questions):
    answers,asks=decisions(questions,plan['ledger'],plan['offices'])
    plan['question_contract']=CONTRACT;plan['answers']=answers
    plan['asks']=[a for a in plan['asks'] if not a['id'].startswith('question.')]+([] if plan['stop_contact'] else asks)
    return plan


def substantive_errors(draft,plan):
    if plan.get('question_contract')!=CONTRACT:return []
    expected={q['id']:q for q in plan['answers']};errors=[]
    normalize=lambda text:re.sub(r'[^\w]','',str(text).casefold())
    for a in draft.get('answers',[]):
        q=expected.get(a['question_id']) if isinstance(a,dict) and isinstance(a.get('question_id'),str) else None
        if not q:continue
        span=a.get('text') or ''
        if not isinstance(span,str):continue
        if q['disposition']=='answer':
            if q.get('required_support_ids') and (not isinstance(a.get('source_ids'),list) or not all(isinstance(s,str) for s in a['source_ids']) or not set(q['required_support_ids']).issubset(a['source_ids'])):
                errors.append('atomic_answer_missing_retrieved_aspect')
            if q.get('topic')=='company_profile':
                for sid in q.get('required_support_ids',[]):
                    if sid in {'company.legal_name','company.website'} and normalize(plan['ledger'][sid]['value']) not in normalize(span):
                        errors.append('atomic_answer_missing_specific_company_profile')
            required={'company_name':'company.legal_name','contact_name':'policy.contact_name','website':'company.website','budget':'policy.monthly_rent_limit'}.get(q.get('topic'))
            if required:
                value=plan['ledger'][required]['value']
                if q['topic']=='budget':
                    from decimal import Decimal
                    present=Decimal(str(value)) in {Decimal(n.replace(',','')) for n in re.findall(r'\d+(?:,\d{3})*(?:\.\d+)?',span)}
                else:present=normalize(value) in normalize(span)
                if not present:errors.append('atomic_answer_missing_specific_'+q['topic'])
        if q['disposition']=='clarify' and not re.search(r'(?i)[?？]|\b(?:please|could|can|would|share|send|confirm|let us know)\b',span):
            errors.append('atomic_clarification_not_a_request')
    return errors


def valid_answer_sources(question,sources,plan):
    """Require this question's own proof; allow truthful shared-sentence context."""
    if not isinstance(sources,list) or not all(isinstance(s,str) for s in sources) or not set(sources).intersection(question['support_ids']):return False
    for sid in sources:
        fact=plan['ledger'].get(sid)
        if not fact or fact['certainty']!='confirmed':return False
        if fact['office']:
            matching=[o for o in plan['offices'] if o['id']==fact['office']]
            if not matching or question.get('property_ref')!=matching[0]['reference']:return False
    return True


def compile_nonanswers(draft,plan):
    """Fill only server-decided non-answer slots; never manufacture an answer.

    The independent reviewer still sees the full body and must validate each
    deferred item and actual clarification. Existing model slots are not fixed
    silently; contradictory annotations must fail lint and regenerate.
    """
    if plan.get('question_contract')!=CONTRACT or not isinstance(draft,dict) or not isinstance(draft.get('answers'),list) or not isinstance(draft.get('reply'),str):return []
    present={a.get('question_id') for a in draft['answers'] if isinstance(a,dict) and isinstance(a.get('question_id'),str)}
    asks={a.get('ask_id'):a for a in draft.get('asks',[]) if isinstance(a,dict) and isinstance(a.get('ask_id'),str)} if isinstance(draft.get('asks'),list) else {}
    filled=[]
    for q in plan['answers']:
        if q['id'] in present:continue
        if q['disposition']=='defer':
            item={'question_id':q['id'],'text':'','source_ids':[],'kind':'deferred'}
        elif q['disposition']=='clarify':
            ask=asks.get(q.get('clarification_ask_id'));span=ask.get('text') if ask else None
            if not isinstance(span,str) or not span or span not in draft.get('reply',''):continue
            item={'question_id':q['id'],'text':span,'source_ids':[],'kind':'clarification'}
        else:continue
        draft['answers'].append(item);filled.append(q['id'])
    return filled


def align_question_annotations(draft,plan):
    """Align exact question spans without editing the body or approving meaning.

    Combined approved asks may share their enclosing question, including '?'.
    Remove only empty-source claim duplicates of those exact request spans;
    the independent reviewer still checks the entire unchanged final email.
    """
    if not isinstance(draft,dict) or not isinstance(draft.get('reply'),str) or not isinstance(draft.get('asks'),list):return []
    body=draft['reply'];allowed={a['id'] for a in plan.get('asks',[])};changes=[];request_spans=set()
    for ask in draft['asks']:
        if not isinstance(ask,dict) or not isinstance(ask.get('ask_id'),str) or ask['ask_id'] not in allowed or not isinstance(ask.get('text'),str) or not ask['text']:continue
        span=ask['text'];start=body.find(span)
        if start<0:continue
        request_spans.add(span)
        if '?' in span or '？' in span:continue
        end=start+len(span)
        tail=re.match(r'[^.!?\n]*[?？]',body[end:])
        if not tail:continue
        # A fragment of a single combined question may be expanded; never
        # swallow a second sentence or change any text the reviewer sees.
        left=max(body.rfind('\n',0,start),body.rfind('?',0,start),body.rfind('!',0,start),body.rfind('.',0,start))+1
        full=body[left:end+tail.end()].strip()
        ask['text']=full;request_spans.add(full);changes.append('expanded:'+ask['ask_id'])
    if isinstance(draft.get('claims'),list):
        kept=[]
        for claim in draft['claims']:
            if isinstance(claim,dict) and claim.get('source_ids')==[] and isinstance(claim.get('text'),str) and claim['text'] in request_spans:
                changes.append('removed_empty_source_question_claim');continue
            kept.append(claim)
        draft['claims']=kept
    return changes


def review_checks(raw,plan,draft,current):
    """A review must close EVERY atomic ID with independent original evidence."""
    if plan.get('question_contract')!=CONTRACT:return []
    expected={q['id']:q for q in plan['answers']};reviews=raw.get('question_reviews',[])
    if not isinstance(reviews,list) or len(reviews)!=len(expected):return ['atomic_review_count_mismatch']
    seen=set();errors=[];body=draft.get('reply','')
    for item in reviews:
        if not isinstance(item,dict) or not isinstance(item.get('question_id'),str) or item['question_id'] not in expected:errors.append('atomic_review_unknown_question');continue
        qid=item['question_id'];q=expected[qid]
        if qid in seen:errors.append('atomic_review_duplicate_question')
        seen.add(qid)
        quote=item.get('evidence_quote');focus=item.get('focus_quote')
        if not isinstance(quote,str) or not quote or quote not in current or not isinstance(focus,str) or not focus or focus not in quote:
            errors.append('atomic_review_invalid_original_evidence')
        elif q.get('topic') in TOPICS and _hits(focus) and {h[2] for h in _hits(focus)}!={q.get('topic')}:
            errors.append('atomic_review_wrong_facet')
        if q.get('topic') in TOPICS and q.get('topic')!='other':
            if item.get('topic')!=q.get('topic'):errors.append('atomic_review_topic_mismatch')
        elif not isinstance(item.get('topic'),str) or not item['topic'].strip() or len(item['topic'])>200:
            # Open topics are bound by question ID, original evidence and
            # grounded facts; a reviewer may label them with a descriptive phrase.
            errors.append('atomic_review_topic_mismatch')
        disposition=q['disposition'];span=item.get('reply_span','');sources=item.get('source_ids',[])
        if disposition=='answer':
            if item.get('handling')!='answered' or item.get('substantive') is not True or not isinstance(span,str) or not span or span not in body:errors.append('atomic_answer_not_substantive')
            if not valid_answer_sources(q,sources,plan):errors.append('atomic_review_unsupported_answer')
            if q.get('required_support_ids') and (not isinstance(sources,list) or not all(isinstance(s,str) for s in sources) or not set(q['required_support_ids']).issubset(sources)):
                errors.append('atomic_review_missing_retrieved_aspect')
        elif disposition=='clarify':
            if item.get('handling')!='clarification_requested' or item.get('substantive') is not True or not isinstance(span,str) or not span or span not in body:errors.append('atomic_clarification_missing')
        else:
            if item.get('handling')!='deferred' or item.get('substantive') is not False or span or sources:errors.append('atomic_deferred_as_answered')
    if seen!=set(expected):errors.append('atomic_review_missing_question')
    return sorted(set(errors))


def ledger(plan,draft,audit):
    generated={a.get('question_id'):a for a in (draft or {}).get('answers',[]) if isinstance(a,dict) and isinstance(a.get('question_id'),str)}
    rows=[]
    for q in plan['answers']:
        answer=generated.get(q['id'],{})
        rows.append({'question_id':q['id'],'topic':q.get('topic','other'),'label':q.get('label',q['text']),
            'text':q['text'],'property_ref':q.get('property_ref',''),'evidence':q['evidence'],
            'status':'stopped' if plan['stop_contact'] else q.get('status','pending_human') if audit['approved'] else 'pending_review',
            'disposition':q.get('disposition','defer'),'reason':q.get('reason',''),
            'coverage':q.get('coverage','complete' if q['disposition']=='answer' else 'none'),
            'missing_aspects':q.get('missing_aspects',[]),'semantic_request':q.get('semantic_request',''),
            'context_evidence':q.get('context_evidence',[]),
            'reply_span':answer.get('text','') if audit['approved'] else '',
            'source_ids':answer.get('source_ids',[]) if audit['approved'] else [],'delivery':'not_sent'})
    return rows


def confirm_delivery(db,account,*,message_key=None,job_id=None):
    """Only an accepted, persisted exact body promotes ready -> answered."""
    import json
    from .pipeline_decision import body_digest
    if job_id:
        sent=db.execute("SELECT body FROM mail_jobs WHERE id=? AND account_id=? AND status='sent'",(job_id,account)).fetchone()
        rows=db.execute("SELECT id,result_json,body_hash FROM reply_pipeline_audits WHERE account_id=? AND job_id=? AND status='approved'",(account,job_id)).fetchall()
    else:
        sent=db.execute("SELECT reply_body AS body FROM auto_reply_messages WHERE account_id=? AND message_id=? AND status='replied'",(account,str(message_key))).fetchone()
        rows=db.execute("SELECT id,result_json,body_hash FROM reply_pipeline_audits WHERE account_id=? AND message_key=? AND job_id=0 AND status='approved'",(account,str(message_key))).fetchall()
    if not sent:return
    for row in rows:
        if body_digest(sent['body'])!=row['body_hash']:continue
        value=json.loads(row['result_json'])
        for item in value.get('question_loop',[]):
            item['delivery']='accepted'
            if item['status']=='ready':item['status']='answered'
        db.execute('UPDATE reply_pipeline_audits SET result_json=? WHERE id=?',(json.dumps(value,ensure_ascii=False),row['id']))
