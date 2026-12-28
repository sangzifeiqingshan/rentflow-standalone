"""Opt-in real-provider tests; temporary app, read-only history, no mail access."""
import argparse
import hashlib
import json
import re
import socket
import sqlite3
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,default=ROOT/'artifacts/model-testing/provider.env')
    parser.add_argument('--history',action='store_true')
    parser.add_argument('--history-limit',type=int,default=5)
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--workers',type=int,default=2)
    parser.add_argument('--multi-turn-only',action='store_true')
    args=parser.parse_args()
    config=dict(line.split('=',1) for line in args.config.read_text(encoding='utf-8').splitlines() if '=' in line and not line.startswith('#'))
    from urllib.parse import urlsplit
    endpoint=urlsplit(config['LLM_BASE_URL'])
    if endpoint.scheme!='https' or endpoint.username or endpoint.password:raise ValueError('An HTTPS model endpoint is required')
    port=endpoint.port or 443
    addresses={item[4][0] for item in socket.getaddrinfo(endpoint.hostname,port,type=socket.SOCK_STREAM)}
    allowed={(address,port) for address in addresses}
    # Windows may provide a loopback HTTPS proxy outside environment variables.
    from urllib.request import getproxies
    proxy=urlsplit(getproxies().get('https',''))
    if proxy.hostname in ('127.0.0.1','::1') and proxy.port:allowed.add((proxy.hostname,proxy.port))
    import httpx
    original_send=httpx.Client.send
    def model_only_send(self,request,*positional,**keywords):
        if request.url.scheme!='https' or request.url.host!=endpoint.hostname or request.url.port not in (None,port):
            raise RuntimeError('Only the configured model HTTPS origin is permitted')
        return original_send(self,request,*positional,**keywords)
    httpx.Client.send=model_only_send
    def network_guard(event,values):
        if event=='socket.connect' and values[0].family in (socket.AF_INET,socket.AF_INET6):
            if (values[1][0],values[1][1]) not in allowed:raise RuntimeError('Model-only test forbids mail and other network destinations')
    sys.addaudithook(network_guard)
    from email_system import create_app
    from email_system.db import get_db
    from email_system.intent_analysis import analyze_message,prepare_message
    from email_system.rental_requirements import extraction_messages
    from email_system.rental_dialogue import process_turn,DIALOGUE_EXTENSION
    from email_system.mail_content import current_business_text
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
    runtime=create_app({'TESTING':True,'START_WORKER':False,'DATABASE_URL':'','QUEUE_BACKEND':'thread',
        'RENTAL_OPERATING_MODE':'live','RENTAL_WORKFLOW':'application','AUTO_REPLY_ENABLED':False,'RENTAL_AUTONOMOUS_ENABLED':False,**config})
    client=OpenAICompatibleClient(config['LLM_BASE_URL'],config['LLM_API_KEY'],config['LLM_MODEL'],timeout=75,connect_retries=0,trust_env=str(config.get('LLM_TRUST_ENV','true')).lower() in ('1','true','yes','on'),connect_timeout=float(config.get('LLM_CONNECT_TIMEOUT',15)),reasoning_effort=config.get('LLM_REASONING_EFFORT',''),fallback_system_proxy=str(config.get('LLM_FALLBACK_SYSTEM_PROXY','false')).lower() in ('1','true','yes','on'))
    directory=ROOT/'artifacts/model-testing';directory.mkdir(parents=True,exist_ok=True)
    report={'model':config['LLM_MODEL'],'mail_sent':False,'business_database_used':False,'results':[],
        'endpoint':config['LLM_BASE_URL'],'historical_expectations':'assistant draft, not business approved','multi_turn_accuracy_evaluated':False}
    previous=directory/('multi-turn-private.json' if args.multi_turn_only else 'acceptance-private.json')
    if args.resume and previous.exists():
        old=json.loads(previous.read_text(encoding='utf-8'))
        if old['model']!=report['model'] or old.get('endpoint',report['endpoint'])!=report['endpoint']:raise ValueError('Cannot resume a different provider/model')
        report['results']=[r for r in old['results'] if r['pass']]
        report['previous_failed_attempts']=old.get('previous_failed_attempts',[])+[r for r in old['results'] if not r['pass']]
    completed={r['id'] for r in report['results']}
    def save():
        report['cases']=len(report['results']);report['passed']=sum(r['pass'] for r in report['results']);report['failed']=report['cases']-report['passed']
        previous.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    cases=[
        ('stop','Please stop contacting me and remove me from your mailing list.',{'stop_contact'}),
        ('price_question','The rent is USD 4200 per month. What company documents can you provide?',{'quote_provided','our_documents_requested'}),
        ('conditional_video','I can film the inside and outside for a one-time fee of USD 150.',{'compensation_requested'}),
        ('bill_promise','I will send the water bill tomorrow.',{'material_promised'}),
        ('human','Please have a real person call me to discuss the lease.',{'human_preference'}),
    ]
    with runtime.context():
        for name,body,expected in ([] if args.multi_turn_only else cases):
            if 'intent-'+name in completed:continue
            started=time.monotonic();item={'id':'intent-'+name,'type':'intent','failures':[]}
            try:
                output=analyze_message(prepare_message({'body':body}),client)
                types={i['type'] for i in output['intents']}
                item.update(output=output,expected=sorted(expected))
                if not expected<=types:item['failures'].append('expected_intents_missing')
                if output['materials']:item['failures'].append('invented_bill_document')
            except Exception as error:
                item['failures'].append(type(error).__name__)
                item['error_message']=str(error).replace(config['LLM_API_KEY'],'[redacted]')[:300]
            from email_system.intent_analysis import RULES_VERSION,SYSTEM_PROMPT
            item['rules_version']=RULES_VERSION;item['prompt_sha256']=hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()
            item['pass']=not item['failures'];item['seconds']=round(time.monotonic()-started,2)
            report['results'].append(item);save();print(json.dumps({k:item[k] for k in ('id','pass','failures','seconds')}),flush=True)
        if args.history:
            archive=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3'
            fingerprint=hashlib.sha256(archive.read_bytes()).hexdigest()
            annotations=json.loads((archive.parent/'acceptance/annotations.json').read_text(encoding='utf-8'))
            with sqlite3.connect(archive.resolve().as_uri()+'?mode=ro',uri=True) as source:
                eligible=[c for c in annotations if not c.get('previous') and not c.get('last_question')]
                report['eligible_history_cases']=len(eligible)
                from concurrent.futures import ThreadPoolExecutor,as_completed
                work=[(case,source.execute('SELECT body FROM landlord_archive_messages WHERE id=?',(case['archive_id'],)).fetchone()[0])
                      for case in eligible[:max(0,args.history_limit)] if case['id'] not in completed]
                def evaluate(pair):
                    case,body=pair
                    with runtime.context():
                        body=current_business_text(body[:50000]);started=time.monotonic()
                        item={'id':case['id'],'type':'historical_single_incoming','archive_id':case['archive_id'],'failures':[]}
                        try:
                            messages=extraction_messages({}, {'current':body});messages[0]['content']+=DIALOGUE_EXTENSION
                            item['prompt_sha256']=hashlib.sha256(messages[0]['content'].encode()).hexdigest()
                            raw=client.complete(messages)
                            item['extraction']=raw
                            state,_,output=process_turn({},raw,{'current':body},'model-'+case['id'],case.get('property_id','TEST-OFFICE'),actual_question_confirmed=False)
                            item.update(extraction=raw,output=output)
                            expected=case['expect'];reply=output['reply'];decision=output['active_plan']
                            if expected.get('status') and decision['status']!=expected['status']:item['failures'].append('status')
                            for pattern in expected.get('reply_patterns',[]):
                                if not re.search(pattern,reply,re.I):item['failures'].append('reply:'+pattern)
                            for pattern in expected.get('forbidden_reply',[]):
                                if re.search(pattern,reply,re.I):item['failures'].append('forbidden:'+pattern)
                            for field in expected.get('must_remain_unknown',[]):
                                if field in state.get('facts',{}):item['failures'].append('invented_fact:'+field)
                            if expected.get('scope_clarification') is False and output.get('scope_ambiguous'):item['failures'].append('office_scope')
                            if expected.get('stop_contact') is not None and bool(output['stop_contact'])!=expected['stop_contact']:item['failures'].append('stop_contact')
                        except Exception as error:
                            item['failures'].append(type(error).__name__)
                            item['error_message']=str(error).replace(config['LLM_API_KEY'],'[redacted]')[:300]
                        item['pass']=not item['failures'];item['seconds']=round(time.monotonic()-started,2)
                        return item
                with ThreadPoolExecutor(max_workers=max(1,min(2,args.workers))) as executor:
                    for future in as_completed([executor.submit(evaluate,pair) for pair in work]):
                        item=future.result()
                        report['results'].append(item);save();print(json.dumps({k:item[k] for k in ('id','pass','failures','seconds')}),flush=True)
            report['history_unchanged']=hashlib.sha256(archive.read_bytes()).hexdigest()==fingerprint
            assert report['history_unchanged']
        if args.multi_turn_only:
            from collections import defaultdict
            from concurrent.futures import ThreadPoolExecutor,as_completed
            from email_system.model_replay import replay_group
            from email_system.history_p0 import stamp
            from datetime import datetime,timezone
            archive=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3'
            fingerprint=hashlib.sha256(archive.read_bytes()).hexdigest()
            annotations=json.loads((archive.parent/'acceptance/annotations.json').read_text(encoding='utf-8'))
            groups=defaultdict(list)
            with sqlite3.connect(archive.resolve().as_uri()+'?mode=ro',uri=True) as source:
                source.row_factory=sqlite3.Row
                for case in annotations:
                    row=source.execute('SELECT * FROM landlord_archive_messages WHERE id=?',(case['archive_id'],)).fetchone()
                    groups[(row['mailbox'],row['thread_key'])].append((case,dict(row)))
            work=[]
            for identity,items in groups.items():
                if len(items)<2:continue
                items.sort(key=lambda pair:(stamp(pair[1]['received_at'],pair[1]['source_kind']) or datetime.min.replace(tzinfo=timezone.utc),pair[0]['archive_id']))
                ident=hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:12]
                work.append((ident,[(c,r['body']) for c,r in items]))
            def replay(pair):
                ident,sequence=pair
                with runtime.context():result=replay_group(sequence,client)
                return {'id':'multi-'+ident,'type':'historical_multi_turn',**result}
            with ThreadPoolExecutor(max_workers=max(1,min(2,args.workers))) as executor:
                for future in as_completed([executor.submit(replay,pair) for pair in work if 'multi-'+pair[0] not in completed]):
                    item=future.result();report['results'].append(item);save()
                    print(json.dumps({'id':item['id'],'pass':item['pass'],'turns':len(item['turns'])}),flush=True)
            report['multi_turn_accuracy_evaluated']=True;report['annotated_subset_only']=True
            report['history_unchanged']=hashlib.sha256(archive.read_bytes()).hexdigest()==fingerprint
            assert report['history_unchanged']
        assert get_db().execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
    save();print(json.dumps({k:v for k,v in report.items() if k not in {'results','previous_failed_attempts'}}),flush=True)
    return 1 if report['failed'] else 0


if __name__=='__main__':raise SystemExit(main())
