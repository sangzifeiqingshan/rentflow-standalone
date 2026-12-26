"""Restart only the named P2 local databases; never connects to remote mail."""
import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError,URLError
from urllib.request import urlopen

ROOT=Path(__file__).resolve().parents[1]
REPORT=ROOT/'artifacts/p2-testing'
COMPOSE=['docker','compose','-p','rentflow-p2-local','--env-file',str(REPORT/'local.env'),'-f',str(ROOT/'compose.p2-local.yaml')]


def command(args):
    return subprocess.run(args,cwd=ROOT,capture_output=True,text=True,check=True,timeout=90).stdout.strip()


def ready():
    try:
        with urlopen('http://127.0.0.1:18020/health/ready',timeout=8) as response:return response.status
    except HTTPError as error:return error.code
    except (URLError,TimeoutError):return 0


def main():
    assert ready()==200,'Start P2 API first'
    report={'mail_sent':False,'full_container_build_verified':False,'linux_prefork_verified':False,'windows_solo_worker':True}
    for service in ('redis','postgres'):
        try:
            command(COMPOSE+['stop',service])
            assert ready()==503,service+' outage must fail readiness'
            report[service+'_outage_visible']=True
        finally:command(COMPOSE+['up','-d','--wait',service])
        for _ in range(25):
            if ready()==200:break
            time.sleep(1)
        assert ready()==200,service+' readiness failed to recover'
        command([sys.executable,'tools/p2_host_runtime.py','probe','--marker','after-'+service+'-restart'])
        report[service+'_restart_queue_verified']=True
    assert command(['docker','exec','rentflow-p2-local-redis-1','redis-cli','GET','p2:restore-marker'])=='synthetic-persistent-value'
    report['redis_aof_persistence']=True
    name='rentflow-p2-local-redis-restore-'+str(int(time.time()))
    dump=(REPORT/'redis-recovery.rdb').resolve()
    assert dump.is_file()
    try:
        command(['docker','run','-d','--name',name,'--user','redis','--network','rentflow-p2-local_local_only','--mount',
                 'type=bind,source='+str(dump)+',target=/data/dump.rdb,readonly','redis:7','redis-server','--save','','--appendonly','no'])
        value=''
        for _ in range(20):
            try:
                value=command(['docker','exec',name,'redis-cli','GET','p2:restore-marker'])
                if value=='synthetic-persistent-value':break
            except subprocess.CalledProcessError:pass
            time.sleep(1)
        assert value=='synthetic-persistent-value'
        report['rdb_restored_in_separate_container']=True
        report['old_queue_replayed']=False
    finally:command(['docker','rm','-f',name])
    command([sys.executable,'tools/p2_host_runtime.py','state'])
    report['state']=json.loads((REPORT/'state.json').read_text())
    assert report['state']['pending_jobs']==1 and report['state']['actual_leased']==0
    (REPORT/'infrastructure.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
