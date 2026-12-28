"""Exercise only the fixed isolated P2 compose project; no production/mail access."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

ROOT=Path(__file__).resolve().parents[1]
REPORT=ROOT/'artifacts/p2-testing'
DOCKER=shutil.which('docker') or r'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
COMPOSE=[DOCKER,'compose','-p','rentflow-p2-container','--env-file',str(REPORT/'local.env'),'-f',str(ROOT/'compose.p2-local.yaml')]


def main():
    REPORT.mkdir(parents=True,exist_ok=True)
    checks={};logs=[]
    marker=uuid.uuid4().hex[:10]
    def run(args,timeout=120):
        result=subprocess.run(args,cwd=ROOT,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=timeout)
        logs.append({'command':args,'returncode':result.returncode,'stdout':result.stdout,'stderr':result.stderr})
        if result.returncode:raise RuntimeError('Isolated container command failed; see private log')
        return result.stdout
    def compose(*args):return run(COMPOSE+list(args))
    def check(name):
        checks[name]=True
        print(json.dumps({'check':name,'passed':True}),flush=True)
    def probe(name,*flags):
        return compose('exec','-T','app','python','tools/p2_container_check.py',name,*flags)
    def ready():
        code="import urllib.request,urllib.error\ntry:\n print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready',timeout=8).status)\nexcept urllib.error.HTTPError as e:print(e.code)"
        return int(compose('exec','-T','app','python','-c',code).strip())
    try:
        assert ready()==200
        check('application_ready')
        probe('seed');check('synthetic_seed_verified')
        code="from email_system.celery_app import celery\nimport json\ns=celery.control.inspect(timeout=8).stats()\nassert s\npools=[v['pool'] for v in s.values()]\nassert all(p['max-concurrency']==2 and 'prefork' in p['implementation'] and len(p['processes'])==2 for p in pools)\nprint(json.dumps({'prefork_workers':len(pools),'concurrency':2}))"
        compose('exec','-T','worker','python','-c',code)
        check('linux_prefork_concurrency_2')
        probe('probe','--marker','baseline-'+marker);check('cross_process_delivery')
        try:
            compose('stop','worker')
            probe('probe','--marker','backlog-'+marker,'--submit-only')
        finally:
            compose('up','-d','worker')
        probe('await-probe','--marker','backlog-'+marker)
        check('worker_backlog_recovers_once')
        for service in ('redis','postgres'):
            try:
                compose('stop',service)
                assert ready()==503
                check(service+'_outage_visible')
            finally:
                compose('up','-d','--wait',service)
            assert ready()==200
            probe('probe','--marker',service+'-'+marker)
            check(service+'_restart_recovers')
        probe('backup');check('postgres_backup_and_isolated_restore')
        state=json.loads(probe('state').strip())
        assert state['dispatch_heartbeat_observed'] and state['pending_jobs']==1 and state['actual_leased']==0
        check('beat_heartbeat_and_no_business_delivery')
    except Exception as exc:
        checks['failure']=type(exc).__name__
        print(json.dumps({'passed':False,'failure':type(exc).__name__}),flush=True)
    finally:
        # This runner owns only its explicitly named test project. No volumes are
        # removed, and unrelated Docker projects are never stopped or modified.
        for service in ('postgres','redis','worker'):
            try:compose('up','-d',service)
            except Exception:pass
        (REPORT/'container-command-private.json').write_text(json.dumps(logs,ensure_ascii=False,indent=2),encoding='utf-8')
    report={'passed':'failure' not in checks,'checks':checks,'real_mail_sent':0,
            'scope':'isolated rentflow-p2-container only; synthetic fixtures',
            'production_deployment_verified':False}
    (REPORT/'container-acceptance.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report),flush=True)
    return int(not report['passed'])


if __name__=='__main__':raise SystemExit(main())
