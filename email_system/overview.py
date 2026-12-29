"""Read-only overview projections; counts and drilldowns share the same data."""
from email.utils import getaddresses
import json

METRICS = {
    'pending': ('待发送邮箱', '允许联系、未停止联系且尚无成功主动发信记录的去重邮箱'),
    'contacted': ('已发送邮箱', '主动发信成功记录中按收件地址去重；不含抄送和密送'),
    'records': ('发送记录', '主动发信及跟进任务；同一任务重试不重复计数'),
    'sent': ('发送成功', '状态为发送成功的任务，表示服务器接收，不代表进箱或已读'),
    'failed': ('发送失败', '已确认失败的任务；投递结果待核对另在发送记录查看'),
    'replies': ('回复记录', '每封来信的自动处理记录，含待处理、已回复、失败及忽略'),
}


def contacts(db):
    """Small scalar directory, without biographies, raw messages or per-row queries."""
    rows = db.execute('''SELECT e.email,c.label,c.active,c.timezone,c.owner_account_id,
        p.intake_state,p.names_json,p.companies_json,
        s.reason AS suppressed
        FROM (SELECT LOWER(email) AS email FROM knowledge_emails UNION SELECT email FROM rental_contacts) e
        LEFT JOIN rental_contacts c ON c.email=e.email
        LEFT JOIN broker_contact_profiles p ON p.email=e.email
        LEFT JOIN rental_suppressions s ON s.scope='contact' AND s.target=e.email
        WHERE NOT EXISTS(SELECT 1 FROM mail_accounts a WHERE LOWER(a.email_address)=e.email)
        ORDER BY e.email''').fetchall()
    linked = {r['alias']: r['canonical'] for r in db.execute('SELECT alias,canonical FROM rental_contact_links')}
    stopped = {r['target']: r['reason'] for r in db.execute("SELECT target,reason FROM rental_suppressions WHERE scope='contact'")}
    result = []
    for row in rows:
        item = dict(row)
        root, seen = item['email'], set()
        while root in linked and root not in seen:
            seen.add(root); root = linked[root]
        item['suppressed'] = item['suppressed'] or stopped.get(root, '')
        item['active'] = 1 if item['active'] is None else item['active']
        item['names'] = json.loads(item.pop('names_json') or '[]')
        item['companies'] = json.loads(item.pop('companies_json') or '[]')
        result.append(item)
    return result


def contacted(db):
    result = {}
    for job in db.execute("SELECT id,recipients,sent_at FROM mail_jobs WHERE status='sent' ORDER BY id"):
        for address in {a.lower() for _, a in getaddresses([job['recipients']]) if a}:
            item = result.setdefault(address, {'email': address, 'sent_count': 0, 'last_sent_at': '', 'job_id': job['id']})
            item['sent_count'] += 1
            item['last_sent_at'] = job['sent_at'] or ''
            item['job_id'] = job['id']
    return result


def directory(db, query='', state=''):
    query = query.strip().casefold()
    from .broker_directory import search_emails
    from .rental_contacts import normalize
    exact_email = ''
    try:
        if query: exact_email = normalize(query)
    except ValueError:
        pass
    rows = contacts(db)
    if exact_email:
        return [r for r in rows if r['email'] == exact_email and (not state or r['intake_state'] == state)]
    source_matches = search_emails(db,query) if query else set()
    return [r for r in rows if (not query or r['email'] in source_matches or query in ' '.join(
        [r['email'], r['label'] or '', *r['names'], *r['companies']]).casefold())
        and (not state or r['intake_state'] == state)]


def cards(db):
    sent_to = contacted(db)
    counts = {r['status']: r['n'] for r in db.execute('SELECT status,COUNT(*) AS n FROM mail_jobs GROUP BY status')}
    values = {'pending': sum(bool(r['active']) and not r['suppressed'] and r['email'] not in sent_to for r in contacts(db)),
              'contacted': len(sent_to), 'records': sum(counts.values()),
              'sent': counts.get('sent', 0), 'failed': db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='failed' AND COALESCE(delivery_stage,'')<>'unknown'").fetchone()['n'],
              'replies': db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages').fetchone()['n']}
    return [{'key': k, 'label': label, 'description': description, 'count': values[k], 'href': '/overview/' + k}
            for k, (label, description) in METRICS.items()]


def details(db, metric, query='', page=1):
    if metric not in METRICS:
        raise ValueError('统计项目不存在')
    query = query.strip()[:200]
    if metric in {'pending', 'contacted'}:
        sent_to = contacted(db)
        known = directory(db, query)
        if metric == 'pending':
            rows = [r for r in known if r['active'] and not r['suppressed'] and r['email'] not in sent_to]
        else:
            by_email = {r['email']: r for r in contacts(db)}
            rows = [{**by_email.get(email, {}), **item} for email, item in sorted(sent_to.items())]
            rows = [r for r in rows if not query or query.casefold() in ' '.join(
                [r['email'], r.get('label') or '', *r.get('names', []), *r.get('companies', [])]).casefold()]
        total = len(rows); pages = max(1, (total + 49) // 50); page = max(1, min(page, pages))
        rows = rows[(page-1)*50:page*50]
    else:
        where, params = [], []
        replies = metric == 'replies'
        if metric in {'sent', 'failed'}:
            where.append('m.status=?'); params.append(metric)
        if metric == 'failed':
            where.append("COALESCE(m.delivery_stage,'')<>'unknown'")
        if query:
            fields = ['m.sender', 'm.subject', 'a.email_address'] if replies else ['m.recipients', 'm.subject', 'a.email_address']
            # Escape LIKE metacharacters, so mailbox underscores are literal.
            escaped = query.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_')
            where.append('(' + ' OR '.join("LOWER(" + f + ") LIKE ? ESCAPE '!'" for f in fields) + ')')
            params.extend(['%' + escaped + '%'] * len(fields))
        table = 'auto_reply_messages' if replies else 'mail_jobs'
        base = f' FROM {table} m JOIN mail_accounts a ON a.id=m.account_id'
        if where: base += ' WHERE ' + ' AND '.join(where)
        total = db.execute('SELECT COUNT(*) AS n' + base, params).fetchone()['n']
        pages = max(1, (total + 49) // 50); page = max(1, min(page, pages))
        fields = ('m.id,m.sender,m.subject,m.status,m.question,m.reply_body,m.error_message,m.received_at,m.replied_at,m.thread_key'
                  if replies else 'm.id,m.recipients,m.subject,m.body,m.status,m.attempts,m.error_message,m.scheduled_at,m.sent_at,m.delivery_stage')
        rows = [dict(r) for r in db.execute('SELECT ' + fields + ',a.email_address AS account_email' + base +
                     ' ORDER BY m.id DESC LIMIT 50 OFFSET ?', (*params, (page-1)*50)).fetchall()]
    return dict(metric=metric, label=METRICS[metric][0], definition=METRICS[metric][1],
                rows=rows, total=total, page=page, pages=pages, query=query)
