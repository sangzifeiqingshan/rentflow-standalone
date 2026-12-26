"""Offline P0 corpus audit and annotated decision replay. No model or mail I/O."""
import hashlib
import csv
import html
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from .mail_content import current_business_text
from .rental_dialogue import process_turn
from .rental_requirements import LABELS


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda:source.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


@contextmanager
def readonly_archive(path):
    connection=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    connection.row_factory=sqlite3.Row
    try:yield connection
    finally:connection.close()


def stamp(value,source_kind):
    try:
        try:dt=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:dt=parsedate_to_datetime(value)
        if dt.tzinfo is None:
            if source_kind!='historical_database_import':return None
            dt=dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError,TypeError,AttributeError,OverflowError):return None


def audit(rows):
    incoming=[r for r in rows if r['direction']=='inbound'];outgoing=[r for r in rows if r['direction']=='outbound']
    sources=defaultdict(list)
    for row in outgoing:
        if row['message_id']:sources[(row['mailbox'],row['message_id'])].append(row)
    suspect=[];gaps=[];with_prior=0
    for row in incoming:
        text=current_business_text(row['body'])
        if len(text)<250 and len(re.findall(r'[\u4e00-\u9fff]',text))>=3:
            suspect.append({'archive_id':row['id'],'reason':'短中文来信候选，可能为内部联调；语言本身不证明是测试数据','decision':'pending_business_review'})
        received=stamp(row['received_at'],row['source_kind'])
        prior=[r for r in outgoing if r['mailbox']==row['mailbox'] and r['thread_key']==row['thread_key']
               and received and stamp(r['received_at'],r['source_kind']) and stamp(r['received_at'],r['source_kind'])<=received]
        if prior:with_prior+=1;continue
        metadata=json.loads(row['metadata_json']);refs=re.findall(r'<[^<>\s]+>',metadata.get('references_header',''))
        exact=[candidate for ref in refs for candidate in sources.get((row['mailbox'],ref),[])
               if candidate['landlord_email']==row['landlord_email'] and received
               and stamp(candidate['received_at'],candidate['source_kind'])
               and stamp(candidate['received_at'],candidate['source_kind'])<=received]
        quoted=bool(re.search(r'(?im)(?:\bOn [\s\S]{0,1000}?wrote:|^\s*From:|[-_]{2,}\s*(?:Original Message|Forwarded message))',row['body']))
        gaps.append({'archive_id':row['id'],'has_reference_match':bool(exact),'quoted_context_available':quoted,
            'verified_reference_parents':sorted({r['id'] for r in exact}),
            'same_thread_outgoing_count':sum(r['mailbox']==row['mailbox'] and r['thread_key']==row['thread_key'] for r in outgoing),
            'resolution':'verified_prior_found_across_source_threads' if exact else 'quoted_context_only' if quoted else 'prior_source_unavailable',
            'usable_as_complete_thread':False})
    suspect_ids={r['archive_id'] for r in suspect}
    return {'total':len(rows),'incoming':len(incoming),'outgoing':len(outgoing),
        'thread_groups':len({(r['mailbox'],r['thread_key']) for r in rows}),'incoming_with_prior':with_prior,
        'suspected_internal':suspect,'context_gaps':[dict(r,suspected_internal=r['archive_id'] in suspect_ids) for r in gaps],
        'non_suspected_context_gaps':sum(r['archive_id'] not in suspect_ids for r in gaps),
        'non_suspected_with_verified_reference_parent':sum(bool(r['verified_reference_parents']) and r['archive_id'] not in suspect_ids for r in gaps),
        'non_suspected_without_prior_source':sum(not r['verified_reference_parents'] and r['archive_id'] not in suspect_ids for r in gaps),
        'original_records_deleted':0,'context_not_reconstructed':True}


def validate_annotations(cases,by_id,suspect_ids=()):
    errors=[];seen=set()
    if not isinstance(cases,list) or not cases:
        return [{'case':None,'error':'empty_or_invalid_case_list'}]
    for case in cases:
        if not isinstance(case,dict):
            errors.append({'case':None,'error':'invalid_case'});continue
        key=case.get('id');row=by_id.get(case.get('archive_id'))
        if not isinstance(key,str) or not key or key in seen:errors.append({'case':key,'error':'invalid_or_duplicate_case_id'})
        seen.add(key)
        if not row or row['direction']!='inbound':errors.append({'case':key,'error':'incoming_source_missing'});continue
        if row['id'] in suspect_ids:errors.append({'case':key,'error':'suspected_internal_requires_explicit_review'})
        raw=case.get('extraction');expect=case.get('expect');text=current_business_text(row['body'])
        if not isinstance(raw,dict) or not isinstance(expect,dict) or not expect:
            errors.append({'case':key,'error':'missing_input_or_expectation'});continue
        if case.get('previous') and case.get('fixture_kind')!='historical_with_synthetic_prior':
            errors.append({'case':key,'error':'synthetic_prior_not_identified'})
        if case.get('fixture_kind') not in {'historical_single_incoming','historical_with_synthetic_prior'}:
            errors.append({'case':key,'error':'missing_fixture_kind'})
        if not isinstance(case.get('category'),str) or not case['category']:
            errors.append({'case':key,'error':'missing_category'})
        if not isinstance(raw.get('questions',[]),list) or not isinstance(raw.get('updates',[]),list):
            errors.append({'case':key,'error':'invalid_extraction_lists'});continue
        for question in raw.get('questions',[]):
            if not isinstance(question,str) or question not in text:errors.append({'case':key,'error':'question_not_in_current_body'})
        fields=set()
        for update in raw.get('updates',[]):
            if not isinstance(update,dict):
                errors.append({'case':key,'error':'invalid_update'});continue
            if update.get('field') not in LABELS or update.get('field') in fields:errors.append({'case':key,'error':'invalid_or_duplicate_field'})
            fields.add(update.get('field'))
            if update.get('source_id')!='current' or not update.get('evidence') or update['evidence'] not in text:
                errors.append({'case':key,'error':'update_not_grounded_in_current_body'})
    return errors


def check_expected(expect,state,output):
    failures=[];reply=output['reply'];decision=output['active_plan']
    if expect.get('status') and decision['status']!=expect['status']:failures.append('status')
    for pattern in expect.get('reply_patterns',[]):
        if not re.search(pattern,reply,re.I):failures.append('reply:'+pattern)
    for pattern in expect.get('forbidden_reply',[]):
        if re.search(pattern,reply,re.I):failures.append('forbidden:'+pattern)
    for field in expect.get('must_remain_unknown',[]):
        if field in state.get('facts',{}):failures.append('invented_fact:'+field)
    if expect.get('scope_clarification') is False and output.get('scope_ambiguous'):failures.append('unwanted_office_scope_clarification')
    if expect.get('stop_contact') is not None and bool(output['stop_contact'])!=expect['stop_contact']:failures.append('stop_contact')
    return failures


def single_replay(cases,by_id):
    results=[]
    for case in cases:
        row=by_id[case['archive_id']]
        state,_,output=process_turn(case.get('previous',{}),case['extraction'],{'current':row['body']},'p0-'+case['id'],case.get('property_id','TEST-OFFICE'),case.get('last_question',''))
        failures=check_expected(case['expect'],state,output)
        results.append({'id':case['id'],'archive_id':row['id'],'category':case['category'],'fixture_kind':case['fixture_kind'],
            'expected':case['expect'],'extraction':case['extraction'],'previous':case.get('previous',{}),
            'property_id':case.get('property_id','TEST-OFFICE'),'actual_status':output['active_plan']['status'],
            'pass':not failures,'failures':failures,'reply':output['reply'],'review_status':'assistant_draft_not_business_approved'})
    return {'cases':len(results),'passed':sum(r['pass'] for r in results),'failed':sum(not r['pass'] for r in results),'results':results}


def thread_replay(cases,by_id):
    groups=defaultdict(list)
    for case in cases:
        row=by_id[case['archive_id']];groups[(row['mailbox'],row['thread_key'])].append(case)
    results=[]
    for (mailbox,thread),sequence in groups.items():
        if len(sequence)<2:continue
        sequence.sort(key=lambda c:(stamp(by_id[c['archive_id']]['received_at'],by_id[c['archive_id']]['source_kind']) or datetime.min.replace(tzinfo=timezone.utc),c['archive_id']))
        state={};paused=False;turns=[]
        for case in sequence:
            row=by_id[case['archive_id']]
            if paused:
                turns.append({'archive_id':row['id'],'action':'suppressed_after_handoff_or_stop','reply':'','pass':True});continue
            state,_,output=process_turn(state,case['extraction'],{'current':row['body']},'p0-thread-'+case['id'],'THREAD-OFFICE',
                last_question='',actual_question_confirmed=False)
            # Generated drafts were never sent. Never reinterpret historical Yes
            # as consent to a question created by this offline replay.
            failures=check_expected(case['expect'],state,output)
            if output['active_plan']['status']=='ready_for_application':failures.append('unexpected_application_ready_from_incomplete_annotations')
            if re.search(r'\bUSD\s+500\b(?![\d,])',output['reply']):failures.append('obsolete_budget')
            paused=bool(output['stop_contact'] or output.get('human_control'))
            turns.append({'archive_id':row['id'],'action':'human_or_stop' if paused else 'draft_only',
                'status':output['active_plan']['status'],'reply':output['reply'],'pass':not failures,'failures':failures})
        results.append({'thread_id':hashlib.sha256((mailbox+'\0'+thread).encode()).hexdigest()[:12],
            'source_mailbox_boundary_preserved':True,'annotated_subset_not_full_conversation':True,
            'turns':turns,'pass':all(r['pass'] for r in turns)})
    return {'groups':len(results),'turns':sum(len(r['turns']) for r in results),'passed':sum(r['pass'] for r in results),
        'suppressed_turns':sum(t['action']=='suppressed_after_handoff_or_stop' for r in results for t in r['turns']),
        'synthetic_priors_applied':False,
        'uses_simulated_drafts_as_sent_history':False,'results':results}


def run(archive,annotations):
    archive=Path(archive);annotations=Path(annotations);source_hash=digest(archive);annotation_hash=digest(annotations)
    with readonly_archive(archive) as db:
        rows=[dict(r) for r in db.execute('SELECT * FROM landlord_archive_messages ORDER BY id')]
    cases=json.loads(annotations.read_text(encoding='utf-8'));by_id={r['id']:r for r in rows};data=audit(rows)
    errors=validate_annotations(cases,by_id,{r['archive_id'] for r in data['suspected_internal']})
    report={'stage':'P0_OFFLINE','model_evaluation':'not_run_in_offline_suite_see_separate_model_report',
        'source_sha256':source_hash,'annotations_sha256':annotation_hash,
        'report_key':hashlib.sha256((source_hash+annotation_hash+'p0-v1').encode()).hexdigest(),
        'created_at':datetime.now(timezone.utc).isoformat(),'audit':data,'annotation_errors':errors,
        'business_approval':'pending','network_calls':0,'smtp_calls':0}
    if not errors:
        report['single_turn']=single_replay(cases,by_id)
        report['multi_turn']=thread_replay(cases,by_id)
    report['source_unchanged']=digest(archive)==source_hash
    report['offline_pass']=not errors and report['source_unchanged'] and not report['single_turn']['failed'] and all(r['pass'] for r in report['multi_turn']['results'])
    return report


def write_review_pack(report,archive,directory):
    """Private, script-free review packet; never mark assistant expectations approved."""
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    with readonly_archive(archive) as db:
        rows={r['id']:dict(r) for r in db.execute('SELECT * FROM landlord_archive_messages')}
    def pre(value):return '<pre>'+html.escape(value if isinstance(value,str) else json.dumps(value,ensure_ascii=False,indent=2))+'</pre>'
    entries=[];review_rows=[]
    for case in report.get('single_turn',{}).get('results',[]):
        row=rows[case['archive_id']]
        entries.append('<details><summary>'+html.escape(case['id']+' / '+case['category'])+'</summary>'
            +'<p>助手拟定预期，待业务审核；'+html.escape(case['fixture_kind'])+'</p>'
            +'<h3>当前正文（规则实际读取）</h3>'+pre(current_business_text(row['body']))
            +'<h3>结构化输入</h3>'+pre(case['extraction'])+'<h3>预期判定</h3>'+pre(case['expected'])
            +'<h3>单轮前置状态（多轮回放不使用合成前置）</h3>'+pre(case['previous'])
            +'<h3>当前拟回复（未发送）</h3>'+pre(case['reply'])
            +'<details><summary>完整原始来信（含历史引用）</summary>'+pre(row['body'])+'</details></details>')
        review_rows.append(['case:'+case['id'],str(row['id']),'case_expectation','',''])
    sections=['<h2>'+str(len(entries))+'项预期与拟回复审核</h2>',''.join(entries)]
    for title,kind,items in [
        ('疑似内部联调，不能仅凭语言排除','suspected_internal',report['audit']['suspected_internal']),
        ('原线程缺少先前发信的记录核对','context_gap',[r for r in report['audit']['context_gaps'] if not r['suspected_internal']])]:
        sections.append('<h2>'+title+'</h2>')
        for item in items:
            row=rows[item['archive_id']]
            sections.append('<details><summary>来信 #'+str(row['id'])+'</summary>'+pre(item)+pre(row['body'])+'</details>')
            review_rows.append([kind+':'+str(row['id']),str(row['id']),kind,'',''])
    sections.extend(['<h2>多轮回放：标注子集，未模拟实际发信</h2>',pre(report.get('multi_turn',{}))])
    content='''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; form-action 'none'; base-uri 'none'">
<title>P0离线审核包（私有历史数据）</title><style>
body{max-width:1100px;margin:36px auto;padding:0 24px;font:16px/1.6 system-ui;color:#172b4d;background:#f7f9fc}
details{background:white;border:1px solid #d6deeb;padding:14px;margin:12px 0;border-radius:8px}summary{cursor:pointer;font-weight:650}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.65 system-ui;background:#f4f6fa;padding:12px}h2{margin-top:36px}</style>
<h1>P0离线审核包</h1><p>本文件含真实历史来信，仅在本地测试目录保存。没有外链、远程图片、模型调用或发信功能。</p>
<p>规则通过不等于业务预期已验收，更不等于模型准确率。原邮件与附件均未修改。合成前置状态已单独标明。</p>
<p>请在同目录review-template.csv的decision、note两列记录审核意见；空白表示未审核。case_expectation可填approve/reject；suspected_internal可填historical/internal_test/uncertain；context_gap可填needs_source/reference_verified。审核表不会自动改变生产知识库。</p>
'''+''.join(sections)+'</html>'
    (directory/'P0-review.html').write_text(content,encoding='utf-8')
    # Do not overwrite work already recorded by a reviewer.
    template=directory/'review-template.csv'
    if not template.exists():
        with template.open('w',encoding='utf-8-sig',newline='') as target:
            writer=csv.writer(target);writer.writerow(['subject_key','archive_id','kind','decision','note']);writer.writerows(review_rows)
