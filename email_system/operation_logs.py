"""Paged operational history using existing durable delivery and audit records."""
import json,re


def redact(text):
    from .runtime import current_runtime
    value=str(text or '')[:1500]
    for key in ('LLM_API_KEY','SECRET_KEY','CREDENTIAL_KEY','INTEGRATION_API_KEY'):
        secret=current_runtime.config.get(key)
        if isinstance(secret,str)and len(secret)>5:value=value.replace(secret,'[已隐藏]')
    return re.sub(r'(?i)(bearer\s+|password[=:]\s*|api[_-]?key[=:]\s*)\S+',r'\1[已隐藏]',value)


def page(db,page=1,category='all'):
    choices={
      'sending':"SELECT 'send:'||CAST(e.id AS TEXT) log_id,e.created_at,CASE WHEN e.result='failed' THEN '警告' ELSE '信息' END level,'首询投递' category,e.job_id,j.recipients recipient,e.result action,e.detail detail FROM rental_launch_events e LEFT JOIN mail_jobs j ON j.id=e.job_id",
      'reply':"SELECT 'reply:'||CAST(id AS TEXT) log_id,COALESCE(NULLIF(replied_at,''),received_at) created_at,CASE WHEN status IN ('failed','uncertain') THEN '警告' ELSE '信息' END level,'自动回复' category,NULL job_id,sender recipient,status action,error_message detail FROM auto_reply_messages",
      'system':"SELECT 'audit:'||CAST(id AS TEXT) log_id,created_at,'信息' level,'系统调度' category,NULL job_id,'' recipient,kind action,payload_json detail FROM rental_events WHERE SUBSTR(kind,1,6)='launch' OR SUBSTR(kind,1,15)='outreach_daily.' OR SUBSTR(kind,1,8)='mailbox.' OR kind='scheduled_inquiry_toggle'"
    }
    if category not in ('all',*choices):category='all'
    sql=' UNION ALL '.join(choices.values()if category=='all'else[choices[category]])
    total=db.execute('SELECT COUNT(*) n FROM ('+sql+') logs').fetchone()['n'];pages=max(1,(total+49)//50);page=max(1,min(int(page),pages))
    rows=[dict(r)for r in db.execute('SELECT * FROM ('+sql+') logs ORDER BY created_at DESC,log_id DESC LIMIT 50 OFFSET ?',((page-1)*50,))]
    for row in rows:
        if row['category']=='系统调度':
            try:
                data=json.loads(row['detail']);row['detail']='；'.join(str(data[k])for k in ('reason','local_day','next_at','jobs_checked','state','resume_after')if k in data)
            except (ValueError,TypeError):row['detail']='操作已记录'
        row['detail']=redact(row['detail'])
        row['action']={'sent':'服务器已接收','failed':'尝试失败','uncertain':'投递待确认','ignored':'已忽略','processing':'处理中','retrying':'等待重试','replied':'已自动回复','launch.paused':'故障自动暂停','launch.resumed':'探测通过恢复','outreach_daily.deferred':'顺延下一工作日','outreach_daily.backfill':'历史额度回填','outreach_daily.activated':'每日限制已启用','outreach_daily.maintenance':'规则升级维护'}.get(row['action'],row['action'])
    return {'rows':rows,'total':total,'page':page,'pages':pages,'category':category}
