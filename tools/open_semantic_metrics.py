"""Gold-case checks; deferred answers never inflate effective answer coverage.

Intent routing is measured against labelled fact IDs (not an exact model label).
Factual checks combine gold literals/forbidden text and the independent original-
mail/ledger review. This is acceptance evidence, not proof of all future accuracy.
"""
import re


def score(case,result):
    report=result.get('reply_pipeline',{});plan=report.get('decision',{})
    actual=plan.get('answers',[]);rows={r['question_id']:r for r in report.get('question_loop',[])}
    unmatched=list(actual);checks=[]
    for index,gold in enumerate(case['expected']):
        q=next((q for q in unmatched if gold.get('topic')==q.get('topic')),None) if gold.get('topic') else (unmatched[0] if unmatched else None)
        if q:unmatched.remove(q)
        refs=set(q.get('support_ids',[])) if q else set()
        required=set(gold.get('sources',[]));any_refs=set(gold.get('any_sources',[]))
        grounded=required.issubset(refs) and (not any_refs or bool(any_refs & refs))
        pending=gold.get('pending',False)
        policy_refusal=bool(gold.get('allow_policy_refusal') and refs and refs.issubset({'policy.payment_and_signing','policy.qualification_requirements'}))
        routing=bool(q and (grounded if not pending else not refs or policy_refusal))
        row=rows.get(q['id'],{}) if q else {};text=row.get('reply_span','')
        literal_ok=all(re.search(pattern,text,re.I) for pattern in gold.get('contains',[]))
        handled=bool(text and report.get('approved') and literal_ok and routing)
        if gold.get('coverage')=='partial':handled &= bool(q and q.get('coverage')=='partial' and row.get('status') not in {'ready','answered'})
        retained=bool(q and row.get('status') not in {'ready','answered'} and (not text or q['disposition']=='clarify'))
        checks.append({'index':index+1,'question_id':q['id'] if q else None,'meaning_correct':routing,
            'answerable':not pending,'effective_answer':handled if not pending else False,
            'missing_answer':not pending and not handled,'off_topic':bool(text and not routing),
            'pending_preserved':retained or policy_refusal if pending else True,
            'literal_facts_correct':bool(literal_ok),'original':q.get('text','') if q else '',
            'reply_span':text,'source_ids':sorted(refs),'status':row.get('status')})
    forbidden=[v for v in case.get('forbidden',[]) if v.casefold() in result.get('reply','').casefold()]
    factual=bool(report.get('approved') and not forbidden and all(c['literal_facts_correct'] for c in checks))
    return {'questions':checks,'extra_questions':[q['text'] for q in unmatched],
        'forbidden_found':forbidden,'factual_checks_passed':factual,
        'passed':not unmatched and not forbidden and all(c['meaning_correct'] and c['pending_preserved'] and (not c['answerable'] or c['effective_answer']) for c in checks)
            and (factual or all(not c['answerable'] for c in checks) and not result.get('reply'))}


def aggregate(entries):
    scored=[e['metrics'] for e in entries if 'metrics' in e]
    qs=[q for s in scored for q in s['questions']];answerable=[q for q in qs if q['answerable']]
    ratio=lambda n,d:round(n/d,4) if d else None
    replied=[e for e in entries if e.get('result',{}).get('reply') and 'metrics' in e]
    return {'scored_cases':len(scored),'expected_questions':len(qs),
        'intent_evidence_routing_accuracy':ratio(sum(q['meaning_correct'] for q in qs),len(qs)),
        'effective_answer_coverage':ratio(sum(q['effective_answer'] for q in answerable),len(answerable)),
        'omission_rate':ratio(sum(q['missing_answer'] for q in answerable),len(answerable)),
        'off_topic_rate':ratio(sum(q['off_topic'] for q in qs),sum(bool(q['reply_span']) for q in qs)),
        'factual_check_pass_rate':ratio(sum(e['metrics']['factual_checks_passed'] for e in replied),len(replied)),
        'execution_failures':sum('metrics' not in e for e in entries),
        'extra_question_count':sum(len(s['extra_questions']) for s in scored)}
