"""Local, read-only dashboard projections; card and drilldown filters are shared.

Never polls a mailbox, calls a model, creates a task or reconciles a delivery.
All stored timestamps are UTC; a selected day is a California calendar day.
"""
import json
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parseaddr
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from .contact_timezone import is_within_working_hours, next_working_window
from .inbox_review import classify, contact_key, contact_links, message_summary
from .operation_logs import redact
from .runtime import current_runtime

ZONE = ZoneInfo('America/Los_Angeles')
PROACTIVE = "m.external_thread_key='' AND (m.campaign_send=1 OR m.scheduled_inquiry=1)"
METRICS = {
    'day_submitted': ('今日已提交', '封', '主动联系任务，按服务器接收时间归入所选加州日期；不代表进箱或已读。'),
    'day_pending': ('到期待首试', '封', '当前仍在排队、从未尝试且计划时间早于所选加州日期结束的主动联系任务，包含积压；受每日额度限制，不保证今天全部发出。'),
    'day_retry': ('到期待重试', '封', '当前仍在排队、已尝试且计划时间早于所选加州日期结束的主动联系任务，包含积压。'),
    'day_sending': ('主动联系发送中', '封', '当前正在提交且计划时间早于所选加州日期结束的主动联系任务；最终结果尚未确认。'),
    'day_uncertain': ('今日投递待核对', '封', '主动联系进入发送阶段的时间属于所选加州日期，结果仍不确定；不会自动重复发送。'),
    'business_mail': ('可跟进来信', '封', '累计有业务正文或已识别房源线索的来信；排除纯自动通知、退信及停止联系，不代表房源合格。'),
    'negotiating': ('跟进中联系人', '位', '按对方邮箱去重，已有未结束的租赁档案；同一联系人多套办公室只计一位。'),
    'calls_open': ('待电话跟进', '项', '当前待分配及已分配、尚未完成的电话请求；邮件协商可继续。'),
    'applications_open': ('申请推进中', '套', '已保存的申请准备、资料配置、申请提交、合同或交付阶段的办公室；不代表已租成。'),
    'leased_offices': ('已租成', '套', '只统计已保存真实租赁结果 outcome=leased 的办公室，不从条件齐全或报价推断成交。'),
    'reply_today': ('今日自动回复', '封', '按回复提交时间归入所选加州日期，仅统计服务器已接收的自动回复；不占主动联系额度。'),
    'reply_waiting': ('业务回复待处理', '封', '当前可跟进来信中，等待处理、处理中或等待重试的记录，包含等待加州工作时段。'),
    'reply_failed': ('业务回复处理失败', '封', '当前可跟进来信中明确处理失败的记录；投递不确定另列。'),
    'delivery_unknown': ('投递结果待核对', '封', '累计结果未知的主动/后续任务及自动回复；保留原记录，不触发重发。'),
    'bounce_notices': ('退信通知', '封', '累计退信通知，默认归档；详情保留原文。尚无可靠结构化判定时不猜测永久或临时退信。'),
    'sync_issues': ('收件连接异常', '个账号', '看板同步或自动回复收件轮询最近记录为失败的账号，两个通道按账号去重。'),
}
DAY_KEYS = {'day_submitted', 'day_pending', 'day_retry', 'day_sending', 'day_uncertain', 'reply_today'}
APPLICATION_PHASES = {'application_preparing', 'awaiting_application_configuration', 'application_sent', 'awaiting_contract', 'awaiting_handover'}


def _json(value):
    try:
        parsed = json.loads(value or '{}')
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def stamp(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def day_window(day=None, now=None):
    now = now or datetime.now(timezone.utc)
    selected = date.fromisoformat(day) if day else now.astimezone(ZONE).date()
    start = datetime.combine(selected, time(), ZONE)
    end = datetime.combine(selected + timedelta(days=1), time(), ZONE)
    return selected.isoformat(), stamp(start), stamp(end)


def href(metric, day):
    return '/overview/' + metric + ('?' + urlencode({'date': day}) if metric in DAY_KEYS else '')


def _job_filter(metric, start, end):
    filters = {
        'day_submitted': ("m.status='sent' AND m.sent_at>=? AND m.sent_at<?", [start, end]),
        'day_pending': ("m.status='queued' AND m.attempts=0 AND m.scheduled_at<?", [end]),
        'day_retry': ("m.status='queued' AND m.attempts>0 AND m.scheduled_at<?", [end]),
        'day_sending': ("m.status='sending' AND m.scheduled_at<?", [end]),
        'day_uncertain': ("m.delivery_stage='unknown' AND COALESCE(NULLIF(m.started_at,''),m.created_at)>=? AND COALESCE(NULLIF(m.started_at,''),m.created_at)<?", [start, end]),
    }
    where, args = filters[metric]
    return '(' + PROACTIVE + ') AND (' + where + ')', args


def _mail_rows(db):
    # No MIME, attachment text, message body or model calls on the overview.
    rows = [dict(r) for r in db.execute("""SELECT m.id,m.account_id,m.sender,m.subject,m.status,
        m.error_message,m.received_at,m.replied_at,m.next_retry_at,m.evidence_json,m.delivery_stage,
        a.email_address account_email,r.result_json resource_json,p.names_json,
        CASE WHEN LENGTH(m.question)>0 OR LENGTH(c.body)>0 OR LENGTH(i.body)>0 THEN 1 ELSE 0 END has_body,
        COALESCE(NULLIF(SUBSTR(m.question,1,180),''),NULLIF(SUBSTR(c.body,1,180),''),SUBSTR(i.body,1,180),'') preview
        FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id
        LEFT JOIN reply_detail_cache c ON c.reply_id=m.id
        LEFT JOIN reply_resources r ON r.reply_id=m.id
        LEFT JOIN external_inbound i ON i.account_id=m.account_id AND i.message_id=m.message_id
        LEFT JOIN broker_contact_profiles p ON p.email=LOWER(m.sender)
        ORDER BY m.received_at DESC,m.id DESC""")]
    for row in rows:
        row['has_property_content'] = bool(_json(row.pop('resource_json')).get('has_property_content'))
        row.update(classify(row))
        row.pop('evidence_json')
        names = row.pop('names_json')
        try:
            names = json.loads(names or '[]')
        except (ValueError, TypeError):
            names = []
        row['contact_name'] = ' / '.join(str(n) for n in names) if isinstance(names, list) else ''
        row['contact_name'] = row['contact_name'] or parseaddr(row['sender'])[0] or row['sender']
        row['detail_href'] = '/inbox/replies/' + str(row['id'])
        row['source_type'] = 'reply'
        row['source_type_label'] = '自动回复'
        row['error_message'] = redact(row['error_message'])
    return rows


def _group_contact_mail(rows, links):
    """Merge business mail from one contact into one row; keep system notices separate."""
    records = []
    by_key = {}
    for row in rows:
        sender_key = contact_key(row['account_id'], row['sender'], links) if row.get('message_kind') == '业务来信' else ''
        if sender_key:
            key = ('contact', row['account_id'], sender_key)
            group_key = f'contact:{row["account_id"]}:{sender_key}'
        else:
            key = ('message', row['id'])
            group_key = f'message:{row["id"]}'
        summary = message_summary(row)
        existing = by_key.get(key)
        if existing:
            existing['messages'].append(summary)
            existing['message_count'] += 1
            existing['message_ids'].append(row['id'])
            continue
        record = {**row, 'group_key': group_key, 'message_count': 1, 'message_ids': [row['id']], 'messages': [summary]}
        by_key[key] = record
        records.append(record)
    return records


def _case_rows(db):
    rows = [dict(r) for r in db.execute("""SELECT c.id,c.account_id,c.recipient,c.status,c.outcome,
        c.office_reference,c.property_id,c.updated_at,c.state_json,c.plan_json,a.email_address account_email
        FROM rental_application_cases c JOIN mail_accounts a ON a.id=c.account_id ORDER BY c.updated_at DESC,c.id DESC""")]
    for row in rows:
        state, plan = _json(row.pop('state_json')), _json(row.pop('plan_json'))
        auto = plan.get('automation') or state.get('automation') or {}
        auto = auto if isinstance(auto, dict) else {}
        row['phase'] = auto.get('phase', '')
        row['processing_label'] = auto.get('phase_label') or row['status']
        # Use the existing contact detail route, which includes the office boards.
        row['detail_href'] = '/inbox/follow-up/' + str(row['account_id']) + '/' + quote(row['recipient'], safe='')
    return rows


def _collections(db, start, end):
    mail = _mail_rows(db)
    useful = [r for r in mail if r['review_bucket'] == 'useful']
    cases = _case_rows(db)
    active = [r for r in cases if r['outcome'] not in {'leased', 'lost'} and r['phase'] not in {'stopped','not_suitable'} and r['status'] not in {'not_suitable','withdrawn'}]
    peers = {}
    for row in active:
        peers.setdefault(row['recipient'].strip().lower(), row)
    calls = [dict(r) for r in db.execute("""SELECT c.id,c.recipient,c.status,c.assignee,c.created_at,a.email_address account_email
        FROM rental_call_requests c JOIN mail_accounts a ON a.id=c.account_id
        WHERE c.status IN ('pending','assigned') ORDER BY c.id DESC""")]
    for row in calls:
        row['processing_label'] = '待分配' if row['status'] == 'pending' else '已分配，待跟进'
        row['detail_href'] = '/call-requests?' + urlencode({'status': 'all', 'q': row['recipient']})
    sync = [dict(r) for r in db.execute("""SELECT a.id,a.email_address account_email,s.error_message,p.last_error_at,
        s.next_poll_at FROM mail_accounts a LEFT JOIN inbox_sync_state s ON s.account_id=a.id
        LEFT JOIN auto_reply_poll_state p ON p.account_id=a.id
        WHERE COALESCE(s.error_message,'')<>'' OR COALESCE(p.last_error_at,'')<>'' ORDER BY a.id""")]
    for row in sync:
        row['error_message'] = redact(row['error_message'] or '自动回复收件轮询失败，后台将重试')
        row['detail_href'] = '/accounts'
    unknown_jobs = [dict(r) for r in db.execute("""SELECT m.id,m.recipients,m.subject,m.status,m.error_message,
        m.scheduled_at,m.sent_at,m.delivery_stage,a.email_address account_email
        FROM mail_jobs m JOIN mail_accounts a ON a.id=m.account_id WHERE m.delivery_stage='unknown' ORDER BY m.id DESC""")]
    for row in unknown_jobs:
        row['source_type'] = 'job'
        row['source_type_label'] = '发送任务'
        row['error_message'] = redact(row['error_message'])
    return {
        'business_mail': useful, 'negotiating': list(peers.values()), 'calls_open': calls,
        'applications_open': [r for r in active if r['status'] == 'application_in_progress' or r['phase'] in APPLICATION_PHASES],
        'leased_offices': [r for r in cases if r['outcome'] == 'leased'],
        'reply_today': [r for r in mail if r['status'] == 'replied' and start <= (r['replied_at'] or '') < end],
        'reply_waiting': [r for r in useful if r['status'] in {'received', 'processing', 'retrying'}],
        'reply_failed': [r for r in useful if r['status'] == 'failed' and r['delivery_stage'] != 'unknown'],
        'delivery_unknown': unknown_jobs + [r for r in mail if r['status'] == 'uncertain' or r['delivery_stage'] == 'unknown'],
        'bounce_notices': [r for r in mail if r['message_kind'] == '退信通知'], 'sync_issues': sync,
    }


def _card(key, count, day):
    label, unit, definition = METRICS[key]
    return dict(key=key, label=label, unit=unit, description=definition, count=count, href=href(key, day))


def dashboard(db, *, scheduled_enabled, auto_reply_enabled, campaign=None, now=None):
    now = now or datetime.now(timezone.utc)
    day, start, end = day_window(now=now)
    groups = _collections(db, start, end)
    values = {key: len(rows) for key, rows in groups.items()}
    for key in DAY_KEYS - {'reply_today'}:
        where, args = _job_filter(key, start, end)
        values[key] = db.execute('SELECT COUNT(*) n FROM mail_jobs m WHERE ' + where, args).fetchone()['n']
    cards = {key: _card(key, count, day) for key, count in values.items()}
    within = is_within_working_hours('America/Los_Angeles', now, weekdays_only=True)
    next_at = next_working_window('America/Los_Angeles', now, weekdays_only=True)
    heartbeat = db.execute("SELECT value FROM settings WHERE key='dispatch_heartbeat'").fetchone()
    beat = heartbeat['value'] if heartbeat else ''
    try:
        age = (now - datetime.fromisoformat(beat).replace(tzinfo=timezone.utc)).total_seconds()
        heartbeat_fresh = 0 <= age < 120
    except (TypeError, ValueError):
        heartbeat_fresh = False
    paused = bool(campaign and campaign['status'] in {'paused', 'expired'})
    def state(enabled):
        return '已暂停' if not enabled else '工作时段内，等待后台执行' if within else '等待加州工作时段'
    send_state = '异常自动暂停' if scheduled_enabled and campaign and campaign['status'] == 'paused' else '活动已结束' if scheduled_enabled and paused else state(scheduled_enabled)
    if heartbeat_fresh and within:
        if scheduled_enabled and not paused: send_state = '工作时段内，调度活跃'
        reply_state = '已启用，工作时段内' if auto_reply_enabled else '已暂停'
    else:
        reply_state = state(auto_reply_enabled)
    from .operating_mode import mode
    if mode() != 'live':
        send_state = reply_state = '本地模式，外发已禁用'
    issues = [cards[k] for k in ('delivery_unknown', 'reply_failed', 'sync_issues', 'bounce_notices')]
    latest = db.execute('SELECT MAX(received_at) latest FROM auto_reply_messages').fetchone()['latest']
    return {
        'local_day': day, 'california_now': now.astimezone(ZONE).strftime('%Y-%m-%d %H:%M:%S %Z'),
        'china_now': now.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S'),
        'generated_at': stamp(now), 'within_hours': within, 'next_window': next_at.astimezone(ZONE).strftime('%m-%d %H:%M %Z'),
        'send_state': send_state, 'reply_state': reply_state, 'heartbeat_fresh': heartbeat_fresh,
        'heartbeat_at': beat, 'latest_received_at': latest,
        'daily_limit_enabled': bool(current_runtime.config.get('OUTREACH_DAILY_LIMIT_ENABLED')),
        'daily_limit': current_runtime.config['OUTREACH_DAILY_TOTAL'],
        'per_account_limit': current_runtime.config['OUTREACH_DAILY_PER_ACCOUNT'],
        'today': [cards[k] for k in ('day_submitted', 'day_pending', 'day_retry', 'day_sending', 'day_uncertain')],
        'business': [cards[k] for k in ('business_mail', 'negotiating', 'calls_open', 'applications_open', 'leased_offices')],
        'replies': [cards[k] for k in ('reply_today', 'reply_waiting')],
        'issues': issues, 'recent': _group_contact_mail(groups['business_mail'], contact_links(db))[:8],
    }


def details(db, metric, query='', page=1, day=None, now=None):
    if metric not in METRICS: raise ValueError('统计项目不存在')
    day, start, end = day_window(day, now)
    query = query.strip()[:200]
    message_total = None
    if metric in DAY_KEYS - {'reply_today'}:
        where, args = _job_filter(metric, start, end)
        if query:
            value = '%' + query.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            where += " AND (LOWER(m.recipients) LIKE ? ESCAPE '!' OR LOWER(m.subject) LIKE ? ESCAPE '!' OR LOWER(a.email_address) LIKE ? ESCAPE '!')"
            args += [value] * 3
        base = ' FROM mail_jobs m JOIN mail_accounts a ON a.id=m.account_id WHERE ' + where
        total = db.execute('SELECT COUNT(*) n' + base, args).fetchone()['n']
        pages = max(1, (total + 49) // 50); page = max(1, min(int(page), pages))
        rows = [dict(r) for r in db.execute('SELECT m.id,m.recipients,m.subject,m.status,m.attempts,m.scheduled_at,m.sent_at,m.error_message,m.delivery_stage,m.body,a.email_address account_email' + base + ' ORDER BY m.id DESC LIMIT 50 OFFSET ?', (*args, (page-1)*50))]
        for row in rows: row['error_message'] = redact(row['error_message'])
        fields = 'id:ID,recipients:收件人,account_email:发件邮箱,subject:主题,scheduled_at:计划时间（UTC）,sent_at:服务器接收（UTC）,error_message:说明'
    else:
        groups = _collections(db, start, end)
        if metric == 'business_mail':
            message_total = len(groups['business_mail'])
            rows = _group_contact_mail(groups['business_mail'], contact_links(db))
        else:
            rows = groups[metric]
        if query:
            needle = query.casefold()
            def matches(record):
                parts = [str(record.get(k) or '') for k in ('recipient', 'recipients', 'sender', 'account_email', 'contact_name', 'subject', 'office_reference', 'property_id', 'error_message')]
                parts.extend(str(mail.get(k) or '') for mail in (record.get('messages') or []) for k in ('sender', 'subject', 'preview'))
                return needle in ' '.join(parts).casefold()
            rows = [r for r in rows if matches(r)]
        total = len(rows); pages = max(1, (total+49)//50); page = max(1, min(int(page), pages)); rows = rows[(page-1)*50:page*50]
        if metric == 'delivery_unknown':
            job_ids = [r['id'] for r in rows if r['source_type'] == 'job']
            bodies = {r['id']:r['body'] for r in db.execute('SELECT id,body FROM mail_jobs WHERE id IN (' + ','.join('?' for _ in job_ids) + ')', job_ids)} if job_ids else {}
            for row in rows:
                if row['source_type'] == 'job': row['body'] = bodies.get(row['id'], '')
        if metric == 'sync_issues': fields = 'account_email:发件邮箱,error_message:异常原因,last_error_at:轮询异常时间（UTC）,next_poll_at:同步下次尝试（UTC）'
        elif metric == 'calls_open': fields = 'id:编号,recipient:联系人,account_email:我方邮箱,processing_label:状态,assignee:负责人,created_at:创建时间（UTC）'
        elif metric in {'negotiating', 'applications_open', 'leased_offices'}: fields = 'recipient:联系人,account_email:我方邮箱,office_reference:办公室,property_id:房源标识,processing_label:当前阶段,updated_at:更新时间（UTC）'
        elif metric == 'delivery_unknown': fields = 'id:编号,source_type_label:记录类型,sender:来信方,recipients:任务收件人,account_email:我方邮箱,subject:主题,error_message:说明'
        elif metric == 'business_mail': fields = 'id:ID,contact_name:联系人,account_email:我方邮箱,subject:主题,message_count:来信数,processing_label:自动处理进度,received_at:收件时间（加州时间）,next_retry_at:继续处理时间（UTC）'
        else: fields = 'id:ID,contact_name:联系人,account_email:我方邮箱,subject:主题,processing_label:自动处理进度,received_at:收件时间（加州时间）,next_retry_at:继续处理时间（UTC）'
    definition, unit = METRICS[metric][2], METRICS[metric][1]
    if metric == 'business_mail':
        unit = '条'
        definition += ' 明细按联系人合并：同一我方邮箱下同一发件邮箱的业务来信合并为一行，展示最近一封并标出来信数；卡片仍按来信封数统计。'
    result = dict(metric=metric, label=METRICS[metric][0], definition=definition, unit=unit,
        date=day if metric in DAY_KEYS else '', rows=rows, total=total, page=page, pages=pages, query=query,
        columns=[dict(key=k, label=v) for k, v in (field.split(':', 1) for field in fields.split(','))])
    if message_total is not None:
        result['message_total'] = message_total
    return result
