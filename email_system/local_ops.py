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
    from .unattended_status import latest
    soak=latest()
    checks.append({'name':'持续运行验收','status':'verified' if soak['day_soak_verified'] else soak['status'],'detail':soak['detail']})
    from .deployment_readiness import assess
    readiness=assess(app.config)
    missing=[c['name'] for c in readiness['checks'] if c['status']=='missing']
    checks.append({'name':'上线配置预检','status':'warning' if missing else 'configured',
                   'detail':('尚缺：'+'、'.join(missing) if missing else '配置项已填写')+'；仅静态检查，不代表生产验收'})
    overdue=db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE status='open' AND due_at<?",(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),)).fetchone()['n']
    uncertain=db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE delivery_stage='unknown' OR (status='failed' AND error_message LIKE '%投递结果待确认%')").fetchone()['n']
    uncertain+=db.execute("SELECT COUNT(*) n FROM auto_reply_messages WHERE status='uncertain'").fetchone()['n']
    checks.append({'name':'到期自动任务','status':'warning' if overdue else 'ok','detail':str(overdue)+'项到期未处理；等待后台调度或故障恢复'})
    checks.append({'name':'投递结果不确定','status':'warning' if uncertain else 'ok','detail':str(uncertain)+'封；保留原Message-ID，不自动重复投递'})
    auth_ready=bool(app.config.get('MAIL_AUTH_HEADER_SANITIZED') and app.config.get('MAIL_TRUSTED_AUTH_SERVERS'))
    checks.append({'name':'敏感资料发信认证','status':'configured' if auth_ready else 'warning','detail':'已声明可信MTA认证头边界，仍需实际收件验证' if auth_ready else '未配置可信MTA；普通问询继续，敏感公司资料保留等待认证'})
    quarantined=db.execute("SELECT COUNT(*) n FROM settings WHERE key LIKE 'mail_ingest_issue:%'").fetchone()['n']
    checks.append({'name':'收件解析隔离','status':'warning' if quarantined else 'ok','detail':str(quarantined)+'封大小或MIME结构超限，已保留原邮箱邮件'})
    if archives and backup['status']=='verified':
        try:
            age_days=(datetime.now(timezone.utc).date()-datetime.strptime(archives[0].stem.removeprefix('mailpilot-'),'%Y-%m-%d').date()).days
            backup['age_days']=age_days
            checks.append({'name':'备份时效','status':'warning' if age_days>2 else 'ok','detail':'最近完整备份距今'+str(age_days)+'天'})
        except ValueError:pass
    return {'mail_problems':pending(db),'mode':mode(app.config),'external_automation_enabled':mode(app.config)=='live','checks':checks,'backup':backup,'deployment_readiness':readiness,'unattended_soak':soak,
            'counts':counts,'restoration_requires_new_directory':True,'trial_results_are_not_business_outcomes':True}
