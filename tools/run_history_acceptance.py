"""Replay locally annotated historical scenarios without model or mail access."""
import argparse
import json
import re
import sqlite3
import os
import sys
from pathlib import Path

os.environ['RENTAL_AUTONOMOUS_ENABLED']='false'  # Explicit historical/manual contract replay.
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--archive',type=Path,default=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3')
    parser.add_argument('--annotations',type=Path,default=ROOT/'instance/preview-test-knowledge/acceptance/annotations.json')
    parser.add_argument('--output',type=Path,default=ROOT/'artifacts/history-testing/acceptance.json')
    args=parser.parse_args()
    calls=[]
    def guard(event,values):
        if event=='socket.connect':
            calls.append(event)
            raise RuntimeError('History acceptance forbids all network access')
    sys.addaudithook(guard)
    from email_system.rental_dialogue import process_turn
    tests=json.loads(args.annotations.read_text(encoding='utf-8'))
    db=sqlite3.connect('file:'+args.archive.resolve().as_posix()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    results=[]
    for case in tests:
        row=db.execute("SELECT id,body,direction FROM landlord_archive_messages WHERE id=?",(case['archive_id'],)).fetchone()
        if not row or row['direction']!='inbound':raise ValueError('Annotated source is not an incoming mail')
        previous=case.get('previous',{})
        state,rooms,output=process_turn(previous,case['extraction'],{'current':row['body']},'acceptance-'+case['id'],case.get('property_id','TEST-OFFICE'),case.get('last_question',''))
        failures=[]
        expect=case['expect'];reply=output['reply'];decision=output['active_plan']
        if expect.get('status') and decision['status']!=expect['status']:failures.append('status')
        for pattern in expect.get('reply_patterns',[]):
            if not re.search(pattern,reply,re.I):failures.append('reply:'+pattern)
        for pattern in expect.get('forbidden_reply',[]):
            if re.search(pattern,reply,re.I):failures.append('forbidden:'+pattern)
        for field in expect.get('must_remain_unknown',[]):
            if field in state.get('facts',{}):failures.append('invented_fact:'+field)
        if expect.get('scope_clarification') is False and output.get('scope_ambiguous'):failures.append('signature_or_quote_confused_with_office')
        if expect.get('stop_contact') is not None and bool(output['stop_contact'])!=expect['stop_contact']:failures.append('stop_contact')
        results.append({'id':case['id'],'archive_id':case['archive_id'],'category':case['category'],'pass':not failures,'failures':failures,'actual_status':decision['status'],'reply':reply})
    db.close()
    report={'stage':'offline_decision_replay','model_called':False,'smtp_called':False,'network_connections':len(calls),
        'extraction_source':'locally reviewed annotations; not model accuracy evaluation','cases':len(results),'passed':sum(r['pass'] for r in results),'failed':sum(not r['pass'] for r in results),'results':results}
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k!='results'}))
    print(json.dumps([{'id':r['id'],'failures':r['failures']} for r in results if not r['pass']]))
    return 1 if report['failed'] else 0

if __name__=='__main__':raise SystemExit(main())
