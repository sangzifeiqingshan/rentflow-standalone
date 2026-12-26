"""Read-only deployment/recovery diagnostics; never returns secrets or probes mail."""
from datetime import datetime,timezone
from pathlib import Path


def diagnostics(app,db):
    from .operating_mode import mode
    from .backup_recovery import verify_archive
    checks=[]
    try:
        db.execute('SELECT 1');db.commit();database='ok'
    except Exception:database='error'
    checks.append({'name':'业务数据库','status':database,'detail':'PostgreSQL' if app.config.get('DATABASE_URL') else 'SQLite'})
    queue='not_used'
    if app.config.get('DEMO_MODE'):queue='demo'
    elif app.config.get('QUEUE_BACKEND')=='celery':
        try:
            import redis
            with redis.from_url(app.config['REDIS_URL'],socket_connect_timeout=2,socket_timeout=2) as client:client.ping()
            queue='ok'
        except Exception:queue='error'
    checks.append({'name':'任务队列','status':queue,'detail':'演示页面不连接Redis' if queue=='demo' else '仅检查队列连接，不发邮件'})
    heartbeat=db.execute("SELECT value FROM settings WHERE key='dispatch_heartbeat'").fetchone()
    age=None
    if heartbeat:
        try:age=max(0,int((datetime.now(timezone.utc)-datetime.fromisoformat(heartbeat['value']).replace(tzinfo=timezone.utc)).total_seconds()))
        except ValueError:pass
    checks.append({'name':'Worker / Beat心跳','status':'ok' if age is not None and age<120 else 'not_observed',
                   'detail':'最近调度心跳距今'+str(age)+'秒' if age is not None else '尚未观察到实际后台调度，不代表已部署'})
    root=Path(app.config.get('BACKUP_DIRECTORY') or Path(app.instance_path)/'system_backups')
    archives=sorted(root.glob('mailpilot-*.zip'),reverse=True) if root.exists() else []
    backup={'status':'not_exercised','detail':'尚未生成可核验的系统备份'}
    if archives:
        try:
            verified=verify_archive(archives[0]);backup={'status':'verified','detail':archives[0].name,'bytes':verified['bytes']}
        except Exception:backup={'status':'invalid','detail':'最新备份尚未通过完整校验，禁止据此清理或恢复'}
    counts={}
    for table,key in [('mail_jobs','mail_jobs'),('rental_application_cases','offices')]:
        counts[key]=db.execute(f'SELECT COUNT(*) n FROM {table}').fetchone()['n']
    from .mail_problems import pending
    return {'mail_problems':pending(db),'mode':mode(app.config),'external_automation_enabled':mode(app.config)=='live','checks':checks,'backup':backup,
            'counts':counts,'restoration_requires_new_directory':True,'trial_results_are_not_business_outcomes':True}
