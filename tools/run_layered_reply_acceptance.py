"""Opt-in real-model acceptance in temporary SQLite; SMTP/IMAP are forbidden."""
import argparse
import json
from pathlib import Path
import sys
import time
from datetime import datetime,timezone
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--config',type=Path,required=True)
    p.add_argument('--only',default='')
    p.add_argument('--direct',action='store_true',help='Test direct HTTPS only; never changes production configuration')
    p.add_argument('--reasoning-effort',choices=['low','high','max'])
    p.add_argument('--connect-retries',type=int,default=0)
    p.add_argument('--output',type=Path)
    p.add_argument('--atomic',action='store_true',help='Replay labelled legacy/synthetic atomic-question cases')
    p.add_argument('--open',action='store_true',help='Gold-labelled open semantic and grounded answer acceptance')
    p.add_argument('--inject-vague-answer',action='store_true',help='Inject cited filler into the first answer; independent review must reject it')
    p.add_argument('--inject-vague-use',action='store_true',help='Verify independent semantic review catches a vague rental-use answer')
    args=p.parse_args()
    values=dict(line.split('=',1) for line in args.config.read_text(encoding='utf-8').splitlines() if '=' in line and not line.startswith('#'))
    config={k:values[k].strip().strip('"\'') for k in ('LLM_BASE_URL','LLM_API_KEY','LLM_MODEL')}
    for key in ('LLM_TRUST_ENV','LLM_FALLBACK_SYSTEM_PROXY'):
        config[key]=values.get(key,'true' if key=='LLM_TRUST_ENV' else 'false').lower() in ('1','true','yes','on')
    config['LLM_REASONING_EFFORT']=values.get('LLM_REASONING_EFFORT','').strip()
    if args.reasoning_effort:config['LLM_REASONING_EFFORT']=args.reasoning_effort
    if args.direct:config['LLM_TRUST_ENV']=False;config['LLM_FALLBACK_SYSTEM_PROXY']=False
    from run_autonomous_model_acceptance import restrict_network
    restrict_network(config['LLM_BASE_URL'])
    from email_system import create_app
    from email_system.db import get_db
    from email_system.rental_application import run_turn
    app=create_app({'TESTING':True,'START_WORKER':False,'SKIP_INIT_DB':False,'DATABASE_URL':'',
        'DATABASE_REMOTE_ENABLED':False,'QUEUE_BACKEND':'thread','AUTO_REPLY_ENABLED':False,
        'REPLY_PIPELINE_ENABLED':True,'RENTAL_OPERATING_MODE':'live','RENTAL_WORKFLOW':'application',
        'RENTAL_AUTONOMOUS_ENABLED':True,'RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False,
        'LLM_TIMEOUT':90,'LLM_RETRIES':min(2,max(0,args.connect_retries)),**config})
    cases=[
        ('questions_phone','What does your company do, what is your budget, and do you require a particular city or office size? Please call me to discuss. We can provide a private office; the water bill is shared.'),
        ('multiple_offices','For 100 Example Road, Suite A: all-in rent is USD 2800 per month; the water bill is separate. For 200 Sample Street, Suite B: all-in rent is USD 3400 per month; the water bill is shared. Which of the two would you consider?'),
        ('conditional','For 100 Example Road, Suite A, we can provide a separate electricity bill only after landlord approval. We have not obtained approval yet. What is your business?'),
        ('annual_quote','For 100 Example Road, Suite A, asking base rent is USD 30 per square foot per year, plus NNN. The area is 1000 square feet. What is your monthly budget?'),
        ('stop','Please stop contacting me and remove me from your mailing list.'),
    ]
    expected={}
    open_cases={}
    if args.open:
        labelled=json.loads((ROOT/'tests/fixtures/open_semantic_cases.json').read_text(encoding='utf-8'))
        cases=[(c['id'],c['body']) for c in labelled];open_cases={c['id']:c for c in labelled}
    if args.atomic:
        labelled=json.loads((ROOT/'tests/fixtures/atomic_question_cases.json').read_text(encoding='utf-8'))
        cases=[(c['id'],c['body']) for c in labelled];expected={c['id']:c['topics'] for c in labelled}
    selected=set(args.only.split(',')) if args.only else set()
    output=args.output or ROOT/'artifacts'/('layered-model-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.json')
    output.parent.mkdir(exist_ok=True,parents=True)
    report={'production_database_used':False,'emails_sent':0,'model':config['LLM_MODEL'],'results':[]}
    with app.context():
        db=get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('No sending credentials','synthetic@example.test','invalid',587,'starttls','','')")
        aid=db.execute('SELECT id FROM mail_accounts').fetchone()['id']
        profile={'legal_name':'Synthetic Amazon Trading LLC','business_activity':'Amazon marketplace e-commerce','website':'https://synthetic.example.test',
            'entity_type':'LLC','street':'100 Example Avenue','city':'Walnut','state':'California','postal_code':'91789',
            'ein':'PRIVATE-EIN','bank_account':'PRIVATE-BANK'}
        cid=db.execute("INSERT INTO company_profiles(source_key,legal_name,profile_json,source_file,source_row,source_sha256) VALUES('synthetic',?,?,'fixture',1,'fixture') RETURNING id",(profile['legal_name'],json.dumps(profile))).fetchone()['id']
        db.execute('INSERT INTO company_mailbox_bindings(account_id,company_id) VALUES(?,?)',(aid,cid))
        db.execute("INSERT INTO settings(key,value) VALUES('rental_company_fields',?)",(json.dumps({'tenant_contact_name':'Alex Morgan'}),))
        for name,body in cases:
            if selected and name not in selected:continue
            root=f'mail:{aid}:{name}';started=time.monotonic();entry={'case':name}
            case=open_cases.get(name,{})
            if case:
                active_profile={k:v for k,v in profile.items() if k not in case.get('remove_profile',[])}
                cid=db.execute("INSERT INTO company_profiles(source_key,legal_name,profile_json,source_file,source_row,source_sha256) VALUES(?,?,?,'fixture',1,'fixture') RETURNING id",('synthetic-'+name,profile['legal_name'],json.dumps(active_profile))).fetchone()['id']
            db.execute('INSERT INTO company_conversation_bindings(conversation_key,account_id,company_id) VALUES(?,?,?)',(root,aid,cid))
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,status) VALUES(?,?,?,'broker@example.test',?,'processing')",(aid,name,name,body));db.commit()
            try:
                from email_system.call_requests import capture
                capture(db,aid,name,name,'broker@example.test',body);db.commit()
                from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
                class ObservedClient(OpenAICompatibleClient):
                    def complete(self,messages):
                        stage='understanding' if 'UNDERSTANDING stage only' in messages[0]['content'] else 'review' if 'independent SEMANTIC REVIEW' in messages[0]['content'] else 'retrieval' if 'EVIDENCE RETRIEVAL stage' in messages[0]['content'] else 'generation'
                        tick=time.monotonic();call={'stage':stage}
                        try:
                            result=super().complete(messages)
                            if args.inject_vague_answer and stage=='generation' and not entry.get('fault_injected'):
                                answer=next((a for a in result.get('answers',[]) if a.get('kind')=='supported' and a.get('text')),None)
                                if answer:
                                    old=answer['text'];answer['text']='Happy to discuss the details.'
                                    result['reply']=result['reply'].replace(old,answer['text'])
                                    for claim in result.get('claims',[]):
                                        if old in claim.get('text',''):claim['text']=claim['text'].replace(old,answer['text'])
                                    entry['fault_injected']=True
                            if args.inject_vague_use and stage=='generation' and not entry.get('fault_injected'):
                                payload=json.loads(messages[1]['content']);q=next((q for q in payload['plan']['answers'] if q.get('topic')=='rental_use'),None)
                                answer=next((a for a in result.get('answers',[]) if q and a.get('question_id')==q['id']),None)
                                if answer and answer.get('text'):
                                    old=answer['text'];answer['text']='Let us leave that point for later.'
                                    result['reply']=result['reply'].replace(old,answer['text'])
                                    for claim in result.get('claims',[]):
                                        if old in claim.get('text',''):claim['text']=claim['text'].replace(old,answer['text'])
                                    entry['fault_injected']=True
                            call['output']=result;return result
                        except Exception as exc:call['error']=type(exc).__name__;raise
                        finally:
                            call.update(seconds=round(time.monotonic()-tick,2),connection=self.request_stats)
                            entry.setdefault('calls',[]).append(call)
                with patch('email_system.rental_application.OpenAICompatibleClient',ObservedClient):
                    result=run_turn(app,db,root,name,'',body,case.get('history',[]))
                entry['result']=result
                entry['passed']=result['action']=='none' if name=='stop' else result['action']=='send_email' and result['reply_pipeline']['approved']
                if name=='conditional':
                    entry['passed'] &= not any('independent_electricity_bill' in o['confirmed_fields'] for o in result['reply_pipeline']['decision']['offices'])
                if name=='multiple_offices':entry['passed'] &= len(result['reply_pipeline']['decision']['offices'])==2
                if name in expected:
                    loop=result['reply_pipeline'].get('question_loop',[])
                    entry['passed'] &= len(loop)==len(expected[name])
                    entry['passed'] &= all(q['status']!='answered' for q in loop)
                    entry['atomic_count']=len(loop)
                if args.inject_vague_use and entry.get('fault_injected'):
                    attempts=result['reply_pipeline']['audit']['attempts']
                    entry['passed'] &= len(attempts)==2 and not attempts[0]['deterministic_errors'] and not attempts[0]['semantic_review']['approved'] and attempts[-1]['semantic_review']['approved']
                if case:
                    from open_semantic_metrics import score
                    entry['metrics']=score(case,result);entry['passed']=entry['metrics']['passed']
                if args.inject_vague_answer:
                    attempts=result.get('reply_pipeline',{}).get('audit',{}).get('attempts',[])
                    entry['passed'] &= bool(entry.get('fault_injected') and len(attempts)==2 and not attempts[0]['semantic_review']['approved'] and attempts[-1]['semantic_review']['approved'])
            except Exception as exc:
                entry.update(passed=False,error=type(exc).__name__+': '+str(exc).replace(config['LLM_API_KEY'],'[redacted]')[:350]);db.rollback()
            entry['seconds']=round(time.monotonic()-started,2);report['results'].append(entry)
            report['passed']=sum(r['passed'] for r in report['results']);report['total']=len(report['results'])
            if args.open:
                from open_semantic_metrics import aggregate
                report['metrics']=aggregate(report['results'])
            output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({k:entry[k] for k in ('case','passed','seconds')}|{'error':entry.get('error',''),'stage_calls':[(c['stage'],c.get('error','ok')) for c in entry.get('calls',[])]}),flush=True)
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
    return int(report.get('passed',0)!=report.get('total',0))


if __name__=='__main__':raise SystemExit(main())
