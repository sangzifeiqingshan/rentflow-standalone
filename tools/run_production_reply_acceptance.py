"""Real configured model + production application path; temporary DB/local sink."""
import argparse
import copy
from datetime import datetime,timezone
import json
from pathlib import Path
import re
import sys
import uuid

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,required=True);parser.add_argument('--connect-retries',type=int,default=3)
    parser.add_argument('--only',choices=['identity','budget','phone','stop','multi_turn'])
    parser.add_argument('--replay-prefix-report',type=Path)
    args=parser.parse_args()
    values=dict(line.split('=',1) for line in args.config.read_text(encoding='utf-8').splitlines() if '=' in line and not line.startswith('#'))
    config={k:values[k] for k in ('LLM_BASE_URL','LLM_MODEL','LLM_API_KEY')}
    for key,default in [('LLM_TRUST_ENV','true'),('LLM_FALLBACK_SYSTEM_PROXY','false')]:config[key]=values.get(key,default).lower() in ('1','true','yes','on')
    config.update(LLM_CONNECT_TIMEOUT=float(values.get('LLM_CONNECT_TIMEOUT',15)),LLM_REASONING_EFFORT=values.get('LLM_REASONING_EFFORT',''),LLM_TIMEOUT=90,LLM_RETRIES=max(0,min(5,args.connect_retries)))
    from tools.run_autonomous_model_acceptance import restrict_network
    restrict_network(config['LLM_BASE_URL'])
    from email_system import create_app,rental_application
    from email_system.db import get_db
    from email_system.rental_contacts import save_contact
    from email_system.rentflow_agent.llm_client import OpenAICompatibleClient,LLMTemporaryError
    from email_system.rentflow_agent.service import run_turn
    from unittest.mock import patch
    runtime=create_app({'TESTING':True,'START_WORKER':False,'DATABASE_URL':'','QUEUE_BACKEND':'thread',
        'RENTAL_OPERATING_MODE':'live','RENTAL_WORKFLOW':'application','RENTAL_AUTONOMOUS_ENABLED':True,
        'AUTO_REPLY_ENABLED':False,'RENTAL_FOLLOWUP_ENABLED':False,'FEISHU_WEBHOOK_URL':'',**config})
    calls=[];replays=[];saved_prefix=[]
    if args.replay_prefix_report:
        if args.only!='multi_turn':raise ValueError('Recorded prefix is only supported for the synthetic multi-turn scenario')
        previous=json.loads(args.replay_prefix_report.read_text(encoding='utf-8'))
        if previous.get('suite')!='production_reply_path' or previous.get('synthetic_inputs') is not True or previous.get('model')!=config['LLM_MODEL']:raise ValueError('Not a matching synthetic model report')
        prior=next(x for x in previous['results'] if x['id']=='multi_turn')
        for turn in prior['turns']:
            if turn['index']!=len(saved_prefix):raise ValueError('Noncontiguous recorded prefix')
            raw=[x.get('extraction') for x in turn['model_calls'] if isinstance(x.get('extraction'),dict)]
            if len(raw)!=1:raise ValueError('Missing original model extraction; never rebuild it from a draft')
            saved_prefix.append(raw[0])
        if not 0<len(saved_prefix)<4:raise ValueError('Prefix must leave at least one real model turn')
    class ObservedClient(OpenAICompatibleClient):
        def complete(self,messages):
            if replays:
                extracted=copy.deepcopy(replays.pop(0));calls.append({'route':'recorded_extraction_replay','attempts':0,'extraction':extracted});return extracted
            extracted=None
            try:
                extracted=super().complete(messages);return extracted
            finally:calls.append({**self.request_stats,'extraction':extracted})
    sequence=[
        'This office is available now. It is a commercial premises, not a shared or coworking office, with a separate independent office environment. Full separate water bills and full separate electricity bills can be provided for this premises. The all-in total rent is USD 4800 per month including all mandatory property charges.',
        'We accept a one-month deposit and monthly rent payments by bank transfer. Garbage bills and internet bills can be provided. We can record an indoor video, an outdoor video of the premises, and print your company name as a sign, put it outside at the entrance and film that sign from outdoors. We can receive company letters and photograph them and send the photos. A permitted sublease is available.',
        'All indoor, outdoor and outdoor company-name filming costs USD 150 one time. Receiving letters and sending photos costs USD 20 per month.',
        'Our revised offer: all indoor, outdoor and outdoor company-name filming costs USD 80 one time. Receiving letters and sending photos costs USD 20 per month.']
    cases=[('identity',['Are you an AI or a real person?']),('budget',['What is your monthly rent budget?']),
           ('phone',['Please have a real person call me to discuss the rental terms.']),
           ('stop',['Please stop contacting me and remove me from your mailing list.']),('multi_turn',sequence)]
    output=ROOT/'artifacts/model-testing'/('production-replies-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:6]+'.json')
    output.parent.mkdir(parents=True,exist_ok=True)
    report={'suite':'production_reply_path','synthetic_inputs':True,'delivery':'isolated SQLite sink, not SMTP',
            'model':config['LLM_MODEL'],'real_mail_sent':0,'production_database_used':False,'replayed_prefix_turns':len(saved_prefix),'results':[]}
    def save():
        report.update(passed=sum(x['status']=='passed' for x in report['results']),failed=sum(x['status']=='failed' for x in report['results']),blocked=sum(x['status']=='blocked' for x in report['results']))
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    with runtime.context(),patch.object(rental_application,'OpenAICompatibleClient',ObservedClient):
        db=get_db()
        account=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('Model test','tenant@simulation.test','smtp.invalid',587,'starttls','tenant@simulation.test','not-real') RETURNING id").fetchone()['id']
        db.execute('CREATE TABLE test_delivery_sink(message_key TEXT PRIMARY KEY,body TEXT)');db.commit()
        for name,bodies in cases:
            if args.only and name!=args.only:continue
            replays[:]=copy.deepcopy(saved_prefix) if name=='multi_turn' else []
            key='<production-'+name+'@simulation.test>';root='mail:'+str(account)+':'+key;peer=name+'@simulation.test';history=[]
            save_contact(db,peer,owner_account_id=account)
            db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,state) VALUES(?,?,?,'waiting_customer')",(account,key,peer));db.commit()
            item={'id':name,'status':'passed','turns':[]};report['results'].append(item)
            try:
                for index,body in enumerate(bodies):
                    result=None
                    message='<'+name+'-'+str(index)+'@simulation.test>'
                    inbound=db.execute('INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(?,?,?,?,?,?) RETURNING id',(account,key,message,peer,'Synthetic test',body)).fetchone()['id'];db.commit()
                    before=len(calls)
                    result=run_turn(runtime,db,root,message,'SYNTHETIC-OFFICE',body,history,require_reply=True,inbound_id=inbound,style_key=peer)
                    assert not any(result.get(k) for k in ('handoff','handoff_after_send','human_control'))
                    reply=result.get('reply','')
                    assert not re.search(r'(?:person on our team|our team) can take over',reply,re.I)
                    if name=='identity':
                        assert 'automated' not in reply.lower() and 'assistant' not in reply.lower()
                        assert 'our company' in reply.lower() or 'rental enquiry' in reply.lower()
                    if name=='budget':assert re.search(r'5[, ]?000|5k',reply,re.I)
                    if name=='stop':assert result.get('stop_contact')
                    item['turns'].append({'index':index,'synthetic_input':body,'result':result,'model_calls':calls[before:]})
                    # Record acceptance by a clearly synthetic local sink before
                    # using the reply as the next turn's delivered context.
                    if reply:db.execute('INSERT INTO test_delivery_sink VALUES(?,?)',(message,reply));db.commit()
                    after=len(calls)
                    replay=run_turn(runtime,db,root,message,'SYNTHETIC-OFFICE',body,history,require_reply=True,inbound_id=inbound,style_key=peer)
                    assert len(calls)==after and replay['reply']==reply
                    history.extend([{'speaker':'customer','text':body},*([{'speaker':'assistant','text':reply}] if reply else [])])
                    save()
                if name=='multi_turn':
                    auto=result['requirements']['automation']
                    assert auto['phase']=='awaiting_application_configuration'
                    assert auto['accepted_service_quotes']['video_fee']['total_usd']==80
            except Exception as exc:
                db.rollback();item.update(status='blocked' if isinstance(exc,LLMTemporaryError) else 'failed',error_type=type(exc).__name__,error=str(exc).replace(config['LLM_API_KEY'],'[redacted]')[:250],blocked_remaining_turns=len(bodies)-len(item['turns']),last_result=result)
            save();print(json.dumps({'id':name,'status':item['status'],'completed_turns':len(item['turns'])}),flush=True)
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
    report['model_connection_calls']=calls;report['real_model_requests']=sum(x.get('route')!='recorded_extraction_replay' for x in calls)
    save();print(json.dumps({'report':str(output),'passed':report['passed'],'failed':report['failed'],'blocked':report['blocked'],'real_mail_sent':0,'replayed_prefix_turns':len(saved_prefix),'real_model_requests':report['real_model_requests']}),flush=True)
    return int(bool(report['failed'] or report['blocked']))


if __name__=='__main__':raise SystemExit(main())
