"""Authorize one bounded California workday after actual mailbox/self-test checks."""
import argparse
import json
from pathlib import Path
import sys
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--local-date',required=True)
    p.add_argument('--total',type=int,default=200)
    p.add_argument('--per-account',type=int,default=10)
    p.add_argument('--days',type=int,default=1)
    p.add_argument('--expected-accounts',type=int,default=0)
    p.add_argument('--apply',action='store_true',required=True)
    args=p.parse_args()
    from email_system import create_app
    from email_system.db import get_db,begin_write
    from email_system.launch_campaign import configure,current,summary,stamp,assert_clean_queue
    from email_system.rental_dispatch import schedule_openings
    app=create_app({'START_WORKER':False})
    root=Path(app.instance_path)
    authfile=root/'launch-mailbox-preflight.json'
    auth=json.loads(authfile.read_text(encoding='utf-8'))
    test=json.loads((root/'launch-selftest-report.json').read_text(encoding='utf-8'))
    expected_accounts=args.expected_accounts or int(auth.get('accounts') or 0)
    if not expected_accounts or auth.get('accounts')!=expected_accounts or auth.get('smtp_ok')!=expected_accounts or auth.get('imap_ok')!=expected_accounts:
        raise RuntimeError(f'{expected_accounts or "全部"}个邮箱收发登录检查未全部通过')
    if datetime.now(timezone.utc).timestamp()-authfile.stat().st_mtime>3600:
        raise RuntimeError('邮箱检查已超过一小时，请刷新检查结果')
    if test.get('status')!='completed' or test.get('reply_status')!='replied' or test.get('emails_sent')!=2:
        raise RuntimeError('真实收发及Agent自测尚未闭环')
    if app.config.get('RENTAL_SEND_TIMEZONE')!='America/Los_Angeles' or not app.config.get('RENTAL_PROGRESSIVE_DISCOVERY') or not app.config.get('RENTAL_LAUNCH_REQUIRED'):
        raise RuntimeError('必须先部署统一加州时区与分阶段询租')
    with app.context():
        db=get_db();marker=db.execute("SELECT value FROM settings WHERE key='business_instance_marker'").fetchone()
        if not marker or marker['value']!='rentflow-live-v1':raise RuntimeError('请指定独立正式业务实例')
        accounts=db.execute('SELECT COUNT(*) n FROM mail_accounts').fetchone()['n']
        if accounts!=expected_accounts or args.total>accounts*args.per_account:raise RuntimeError('发件账号数量与首轮额度不匹配')
        db.commit();begin_write(db)
        try:
            configure(db,args.local_date,args.total,args.per_account,days=args.days)
            campaign=current(db)
            assert_clean_queue(db,campaign)
            if campaign['status'] in ('paused','expired'):raise RuntimeError('活动处于暂停或已结束状态，禁止通过准备脚本恢复')
            if stamp()>=campaign['ends_at']:raise RuntimeError('指定工作日已结束，未开启外联')
            for key in ('scheduled_inquiry_enabled','auto_reply_enabled','work_hours_send_enabled'):
                db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,'1'))
            db.execute("INSERT INTO settings(key,value) VALUES('rental_followup_enabled','0') ON CONFLICT(key) DO UPDATE SET value='0'")
            db.commit()
        except Exception:db.rollback();raise
    # Shared database lock + durable reservations prevent concurrent Beat ticks
    # from creating more than the authorized cap, including after a restart.
    created=0
    for _ in range((args.total+199)//200+2):
        batch=schedule_openings(app)
        created+=batch
        if not batch:break
    with app.context():
        db=get_db();result=summary(db)
        if result['reserved']>args.total:raise RuntimeError('首轮额度校验失败')
        report={'campaign':result,'new_jobs_created_by_this_process':created,
                'selftest':'passed_in_isolated_database','live_first_openings_sent':result['sent']}
        (root/'launch-day-preparation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
