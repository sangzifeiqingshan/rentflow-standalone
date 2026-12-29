"""Persistent, offline soak test with fresh OS processes and synthetic mail only."""
import argparse
import hashlib
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def artifact_root():
    common=subprocess.check_output(['git','rev-parse','--path-format=absolute','--git-common-dir'],cwd=ROOT,text=True).strip()
    return Path(common).parent/'artifacts/unattended'


def source_digest():
    files=[*list((ROOT/'email_system').rglob('*.py')),*list((ROOT/'tools').glob('*.py')),ROOT/'asgi.py']
    digest=hashlib.sha256()
    for path in sorted(files):
        digest.update(str(path.relative_to(ROOT)).encode());digest.update(path.read_bytes())
    return digest.hexdigest()


def now():return datetime.now(timezone.utc).isoformat()


def step(root,phase,cycle):
    if not root.resolve().is_relative_to(artifact_root().resolve()):raise ValueError('Only isolated artifact instances are accepted')
    owner=json.loads((root/'owner.json').read_text())
    if owner['kind']!='rentflow-offline-soak':raise ValueError('Not an owned test instance')
    if owner.get('source_digest')!=source_digest():raise RuntimeError('Source changed during soak; refuse mixed-version validation')
    os.environ['RENTAL_AUTONOMOUS_ENABLED']='true'
    os.environ['DATABASE_REMOTE_ENABLED']='false'
    from tools.run_separated_demo import create_demo,external_network_forbidden
    sys.addaudithook(external_network_forbidden)
    from email_system.db import get_db
    from email_system import local_simulation as simulation
    app=create_demo(root/'runtime');runtime=app.state.runtime
    # One synthetic sender produces >2,500 replies during this stress run.
    # Production quotas remain enabled and are covered by independent tests.
    assert runtime.config.get('DEMO_MODE') and runtime.config['RENTAL_OPERATING_MODE']=='local_review'
    runtime.config['MAIL_DAILY_LIMIT']=0
    checkpoint=root/('cycle-'+str(cycle)+'.json')
    with runtime.context():
        db=get_db()
        if phase=='prepare':
            ids=[simulation.create(db,runtime,'Soak '+str(cycle)+' '+str(i),bool(i==0)) for i in range(2)]
            for index,scene in enumerate(('qualification','services','fees','fees_accepted')):
                for ident in ids:simulation.deliver(db,runtime,ident,scene,str(index))
            for ident in ids:
                current=simulation.snapshot(db,runtime,ident)
                assert all(c['recipient']==current['selected']['peer'] for c in current['cases'])
                before=len(current['outbox'])
                simulation.deliver(db,runtime,ident,'fees_accepted','3')
                assert len(simulation.snapshot(db,runtime,ident)['outbox'])==before
                assert all(not c['automation'].get('requires_human') for c in simulation.snapshot(db,runtime,ident)['cases'])
                simulation.deliver(db,runtime,ident,'stop','stop')
                assert len(simulation.snapshot(db,runtime,ident)['outbox'])==before
            fault=simulation.create(db,runtime,'Soak interrupted delivery '+str(cycle))
            simulation.deliver(db,runtime,fault,'qualification','fault',True)
            for n in range(3):simulation.deliver(db,runtime,fault,'','retry-'+str(n),True,True)
            data=simulation.snapshot(db,runtime,fault)
            assert data['messages'][0]['status']=='retrying' and not data['outbox']
            checkpoint.write_text(json.dumps({'fault':fault,'contacts':ids,'prepare_pid':os.getpid(),'pending_message_id':data['messages'][0]['message_id']}),encoding='utf-8')
        else:
            saved=json.loads(checkpoint.read_text())
            assert saved['prepare_pid']!=os.getpid()
            data=simulation.snapshot(db,runtime,saved['fault'])
            assert data['messages'][0]['message_id']==saved['pending_message_id'] and data['messages'][0]['status']=='retrying'
            simulation.deliver(db,runtime,saved['fault'],'','resume',False,True)
            data=simulation.snapshot(db,runtime,saved['fault'])
            assert len(data['outbox'])==1 and data['messages'][0]['status']=='replied'
            simulation.deliver(db,runtime,saved['fault'],'qualification','fault')
            assert len(simulation.snapshot(db,runtime,saved['fault'])['outbox'])==1
            assert not db.execute("SELECT 1 FROM rental_application_cases WHERE outcome='leased'").fetchone()
            wall_file=root/'wall-clock-retry.json'
            if not wall_file.exists():
                wall_id=simulation.create(db,runtime,'Real elapsed retry deadline')
                simulation.deliver(db,runtime,wall_id,'qualification','wall',True)
                for n in range(3):simulation.deliver(db,runtime,wall_id,'','wall-'+str(n),True,True)
                wall_data=simulation.snapshot(db,runtime,wall_id)
                wall_file.write_text(json.dumps({'run_id':wall_id,'queued_at':now(),'due_at':wall_data['messages'][0]['next_retry_at'],'recovered':False}))
            else:
                wall=json.loads(wall_file.read_text())
                due=datetime.fromisoformat(wall['due_at']).replace(tzinfo=timezone.utc)
                if not wall['recovered'] and datetime.now(timezone.utc)>=due:
                    simulation.deliver(db,runtime,wall['run_id'],'','real-deadline-resume',False,True)
                    assert len(simulation.snapshot(db,runtime,wall['run_id'])['outbox'])==1
                    wall.update(recovered=True,recovered_at=now(),real_deadline_respected=True)
                    wall_file.write_text(json.dumps(wall))
        db.commit()
    print(json.dumps({'phase':phase,'cycle':cycle,'passed':True,'pid':os.getpid()}))


def main():
    if not __debug__:raise RuntimeError('Verification requires Python assertions enabled')
    p=argparse.ArgumentParser();p.add_argument('--duration',type=float,default=86400);p.add_argument('--interval',type=float,default=300)
    p.add_argument('--step',choices=['prepare','recover']);p.add_argument('--root',type=Path);p.add_argument('--cycle',type=int,default=0)
    args=p.parse_args()
    if args.step:step(args.root,args.step,args.cycle);return 0
    if args.duration<1 or args.interval<1:raise ValueError('Positive test duration and interval required')
    root=artifact_root()/uuid.uuid4().hex[:12];root.mkdir(parents=True)
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    (root/'owner.json').write_text(json.dumps({'kind':'rentflow-offline-soak','source_digest':source_digest(),'source_commit':commit,'source_root':str(ROOT)}))
    report={'status':'running','started_at':now(),'requested_seconds':args.duration,'interval_seconds':args.interval,'cycles':0,'real_mail_sent':0,
            'model':'synthetic','retry_clock_advanced':True,'synthetic_daily_quota_disabled':True,'os_process_restart':True,'max_cycle_gap_seconds':0,'source_commit':commit,
            'checks':['interleaved_contacts','no_human_gate','replayed_message_dedup','stop_contact','persistent_problem_queue','os_process_restart','one_recovered_delivery','no_fake_lease']}
    started=time.monotonic()
    def save():
        report['elapsed_seconds']=round(time.monotonic()-started,2);report['updated_at']=now()
        if (root/'wall-clock-retry.json').exists():
            report['real_deadline_retry']=json.loads((root/'wall-clock-retry.json').read_text())
        draft=root/'report.tmp';draft.write_text(json.dumps(report,indent=2));os.replace(draft,root/'report.json')
    print(json.dumps({'report':str(root/'report.json'),'status':'running'}),flush=True);save()
    try:
        last_cycle=started
        while True:
            report['max_cycle_gap_seconds']=round(max(report['max_cycle_gap_seconds'],time.monotonic()-last_cycle),2)
            last_cycle=time.monotonic()
            cycle=report['cycles']+1
            for phase in ('prepare','recover'):
                result=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--step',phase,'--root',str(root),'--cycle',str(cycle)],capture_output=True,timeout=180)
                (root/('cycle-'+str(cycle)+'-'+phase+'.log')).write_bytes(result.stdout+result.stderr)
                if result.returncode:raise RuntimeError('Synthetic soak phase failed: '+phase)
            report['cycles']=cycle;save();print(json.dumps({'cycle':cycle,'elapsed':report['elapsed_seconds'],'status':'running'}),flush=True)
            remaining=args.duration-(time.monotonic()-started)
            if remaining<=0:break
            time.sleep(min(args.interval,remaining))
        save()
        if args.duration>=3700 and not report.get('real_deadline_retry',{}).get('recovered'):raise RuntimeError('Real retry deadline was not recovered')
        report['status']='completed_with_gaps' if report['max_cycle_gap_seconds']>args.interval*3+180 else 'completed'
        report['completed_at']=now()
    except Exception as exc:
        report.update(status='failed',error=type(exc).__name__+': '+str(exc),completed_at=now())
    save();print(json.dumps(report),flush=True)
    return int(report['status']!='completed')


if __name__=='__main__':raise SystemExit(main())
