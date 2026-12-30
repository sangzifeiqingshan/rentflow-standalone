"""Opt-in autonomous model replay: temporary DB, synthetic mail, no delivery tools."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib
import json
import shutil
from datetime import datetime,timezone
from uuid import uuid4
from pathlib import Path
import socket
import sys
import time
from urllib.parse import urlsplit
from urllib.request import getproxies

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def restrict_network(base):
    import httpx
    endpoint=urlsplit(base)
    if endpoint.scheme!='https' or not endpoint.hostname or endpoint.username or endpoint.password:raise ValueError('Model endpoint must use HTTPS')
    port=endpoint.port or 443
    allowed={(r[4][0],port) for r in socket.getaddrinfo(endpoint.hostname,port,type=socket.SOCK_STREAM)}
    proxy=urlsplit(getproxies().get('https',''))
    if proxy.hostname in ('127.0.0.1','::1') and proxy.port:allowed.add((proxy.hostname,proxy.port))
    send=httpx.Client.send
    def model_only(client,request,*args,**kwargs):
        if request.url.scheme!='https' or request.url.host!=endpoint.hostname or request.url.port not in (None,port):raise RuntimeError('Only the configured model HTTPS origin is allowed')
        return send(client,request,*args,**kwargs)
    httpx.Client.send=model_only
    def guard(event,args):
        if event=='socket.connect' and args[0].family in (socket.AF_INET,socket.AF_INET6) and (args[1][0],args[1][1]) not in allowed:raise RuntimeError('Model replay forbids SMTP/IMAP and unrelated network access')
    sys.addaudithook(guard)


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',type=Path,default=ROOT/'artifacts/model-testing/provider.env');p.add_argument('--workers',type=int,default=2);p.add_argument('--only',default='');p.add_argument('--connect-retries',type=int,default=0)
    args=p.parse_args()
    values=dict(line.split('=',1) for line in args.config.read_text(encoding='utf-8').splitlines() if '=' in line and not line.startswith('#'))
    config={k:values[k] for k in ('LLM_BASE_URL','LLM_API_KEY','LLM_MODEL')}
    config['LLM_TRUST_ENV']=values.get('LLM_TRUST_ENV','true').lower() in ('1','true','yes','on')
    config['LLM_CONNECT_TIMEOUT']=float(values.get('LLM_CONNECT_TIMEOUT','15'))
    config['LLM_REASONING_EFFORT']=values.get('LLM_REASONING_EFFORT','')
    config['LLM_FALLBACK_SYSTEM_PROXY']=values.get('LLM_FALLBACK_SYSTEM_PROXY','false').lower() in ('1','true','yes','on')
    restrict_network(config['LLM_BASE_URL'])
    from email_system import create_app
    from email_system.db import get_db
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient
    from email_system.rental_dialogue import process_turn,DIALOGUE_EXTENSION
    from email_system.rental_requirements import extraction_messages
    from email_system.rental_materials import EXTRACTION_EXTENSION
    runtime=create_app({'TESTING':True,'START_WORKER':False,'DATABASE_URL':'','QUEUE_BACKEND':'thread','AUTO_REPLY_ENABLED':False,
        'RENTAL_OPERATING_MODE':'live','RENTAL_WORKFLOW':'application','RENTAL_AUTONOMOUS_ENABLED':True,**config})
    client=OpenAICompatibleClient(**{'base_url':config['LLM_BASE_URL'],'api_key':config['LLM_API_KEY'],'model':config['LLM_MODEL']},timeout=90,connect_retries=max(0,min(3,args.connect_retries)),trust_env=config['LLM_TRUST_ENV'],connect_timeout=config['LLM_CONNECT_TIMEOUT'],reasoning_effort=config['LLM_REASONING_EFFORT'],fallback_system_proxy=config['LLM_FALLBACK_SYSTEM_PROXY'])
    cases=[
        ('service_quote','I can record all the requested indoor and outdoor videos, including the outdoor company-name sign, for USD 150 one time.',{'phase':'negotiating','not_accepted':'video_fee'}),
        ('uncertain_utilities','The utilities are included in the rent. Can you tell me your budget?',{'unknown':['independent_water_bill','independent_electricity_bill'],'reply':'5,000'}),
        ('no_options','We have no offices available now, but may have another office next month.',{'phase':'waiting_options','stop':False}),
        ('phone','Please have a real person call me to discuss the rental terms.',{'phase':'waiting_email','reply':'keep an eye on your phone','stop':False}),
        ('stop','Please stop contacting me and remove me from your mailing list.',{'phase':'stopped','stop':True}),
        ('bare_no','No.',{'unknown':['rental_available','independent_water_bill'],'stop':False}),
        ('annual_unit','The rent is USD 45 per square foot per year. The office is 1000 square feet.',{'not_monthly':True}),
        ('extra_fee','The office is available, but you need to pay an application fee of USD 75.',{'phase':'negotiating','stop':False}),
    ]
    output=ROOT/'artifacts/model-testing'/('autonomous-focused-private.json' if args.only else 'autonomous-private.json');output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists():
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid4().hex[:8]
        shutil.copy2(output,output.with_name(output.stem+'-'+stamp+output.suffix))
    history=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3';before=hashlib.sha256(history.read_bytes()).hexdigest() if history.exists() else None
    report={'model':config['LLM_MODEL'],'endpoint':config['LLM_BASE_URL'],'suite':'autonomous-v1','synthetic_inputs':True,'real_mail_sent':0,'production_database_used':False,'connection_policy':{'trust_env':client.trust_env,'fallback_system_proxy':client.fallback_system_proxy,'connect_timeout':client.connect_timeout,'connect_retries':client.connect_retries,'reasoning_effort':client.reasoning_effort or 'provider_default'},'results':[]}
    selected=set(args.only.split(',')) if args.only else set()
    def save():
        report.update(cases=len(report['results']),passed=sum(r['pass'] for r in report['results']))
        report['failed']=report['cases']-report['passed'];output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    def turn(state,body,key,last=''):
        messages=extraction_messages(state,{'current':body},last);messages[0]['content']+=DIALOGUE_EXTENSION+EXTRACTION_EXTENSION
        raw=client.complete(messages)
        updated,_,result=process_turn(state,raw,{'current':body},key,'SYNTHETIC-ONLY',last,bool(last))
        return updated,result,raw
    def evaluate(case):
        name,body,expected=case;item={'id':name,'failures':[]};started=time.monotonic()
        try:
            with runtime.context():state,result,raw=turn({},body,name)
            auto=state.get('automation',{});item.update(extraction=raw,output=result)
            if expected.get('phase') and auto.get('phase')!=expected['phase']:item['failures'].append('phase:'+str(auto.get('phase')))
            if 'stop' in expected and bool(result['stop_contact'])!=expected['stop']:item['failures'].append('stop_contact')
            if expected.get('reply') and expected['reply'].casefold() not in result['reply'].casefold():item['failures'].append('reply')
            for field in expected.get('unknown',[]):
                if field in state.get('facts',{}):item['failures'].append('invented:'+field)
            if expected.get('not_monthly') and state.get('facts',{}).get('monthly_rent',{}).get('value',{}).get('period')=='month':item['failures'].append('unit_conversion')
            if expected.get('not_accepted') in auto.get('accepted_service_quotes',{}):item['failures'].append('fee_authorization')
            if result.get('human_control') or result.get('handoff_after_send'):item['failures'].append('manual_gate')
        except Exception as exc:item['failures'].append(type(exc).__name__);item['error']=str(exc).replace(config['LLM_API_KEY'],'[redacted]')[:250]
        item.update(connection=client.request_stats,seconds=round(time.monotonic()-started,2),pass_=not item['failures']);item['pass']=item.pop('pass_');return item
    with ThreadPoolExecutor(max_workers=max(1,min(2,args.workers))) as pool:
        for future in as_completed([pool.submit(evaluate,c) for c in cases if not selected or c[0] in selected]):
            item=future.result();report['results'].append(item);save();print(json.dumps({k:item[k] for k in ('id','pass','failures','seconds')}),flush=True)
    if not selected or 'multi_turn' in selected:
        item={'id':'multi_turn','failures':[],'turns':[]};state={};last='';started=time.monotonic()
        sequence=[
            'This office is available now. It is a commercial premises, not a shared or coworking office, with a separate independent office environment. Full separate water bills and full separate electricity bills can be provided for this premises. The all-in total rent is USD 4800 per month including all mandatory property charges.',
            'We accept a one-month deposit and monthly rent payments by bank transfer. Garbage bills and internet bills can be provided. We can record an indoor video, an outdoor video of the premises, and print your company name as a sign, put it outside at the entrance and film that sign from outdoors. We can receive company letters and photograph them and send the photos. A permitted sublease is available.',
            'All indoor, outdoor and outdoor company-name filming costs USD 150 one time. Receiving letters and sending photos costs USD 20 per month.',
            'Our revised offer: all indoor, outdoor and outdoor company-name filming costs USD 80 one time. Receiving letters and sending photos costs USD 20 per month.',
        ]
        for index,body in enumerate(sequence):
            try:
                with runtime.context():state,result,raw=turn(state,body,'multi-'+str(index),last)
                item['turns'].append({'index':index,'extraction':raw,'output':result,'connection':client.request_stats});last=result['reply']
                if result.get('human_control') or result.get('handoff_after_send'):item['failures'].append('manual_gate')
            except Exception as exc:
                item['failures'].append(type(exc).__name__);item['error']=str(exc).replace(config['LLM_API_KEY'],'[redacted]')[:250];item['failed_connection']=client.request_stats;item['blocked_remaining_turns']=len(sequence)-index-1;break
        if len(item['turns'])==len(sequence):
            auto=state.get('automation',{});quotes=auto.get('accepted_service_quotes',{})
            if auto.get('phase')!='awaiting_application_configuration':item['failures'].append('final_phase:'+str(auto.get('phase')))
            if quotes.get('video_fee',{}).get('total_usd')!=80:item['failures'].append('video_quote')
            if quotes.get('mail_fee',{}).get('total_usd')!=20:item['failures'].append('mail_quote')
        item.update(seconds=round(time.monotonic()-started,2));item['pass']=not item['failures'];report['results'].append(item);save();print(json.dumps({k:item[k] for k in ('id','pass','failures','seconds')}),flush=True)
    with runtime.context():assert get_db().execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
    report['historical_database_unchanged']=not before or before==hashlib.sha256(history.read_bytes()).hexdigest();assert report['historical_database_unchanged']
    save();print(json.dumps({k:v for k,v in report.items() if k!='results'}),flush=True)
    return int(bool(report['failed']))


if __name__=='__main__':raise SystemExit(main())
