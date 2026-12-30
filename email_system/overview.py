"""Read-only overview projections; counts and drilldowns share the same data."""
from email.utils import getaddresses
import json

METRICS = {
    'pending': ('待发送邮箱', '实际发送队列中等待发送的去重收件邮箱，不是全部联系人'),
    'contacted': ('已发送邮箱', '主动发信成功记录中按收件地址去重；不含抄送和密送'),
    'records': ('发送记录', '有效发送任务，包含待发和已发；不含已取消历史任务'),
    'sent': ('发送成功', '状态为发送成功的任务，表示服务器接收，不代表进箱或已读'),
    'failed': ('发送失败', '已确认失败的任务；投递结果待核对另在发送记录查看'),
    'replies': ('回复记录', '邮件处理记录，包含退信、自动邮件和业务来信；记录数不等于真人回信数'),
    'cancelled': ('已取消历史任务', '仅保留审计，不会发送，也不占用待发数量'),
}


def queued_recipients(db):
    return {address.lower() for row in db.execute("SELECT DISTINCT recipients FROM mail_jobs WHERE status='queued'")
            for _,address in getaddresses([row['recipients']]) if address}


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
    values = {'pending': len(queued_recipients(db)),
              'contacted': len(sent_to), 'records': sum(n for status,n in counts.items() if status!='cancelled'),
              'sent': counts.get('sent', 0), 'failed': db.execute("SELECT COUNT(*) AS n FROM mail_jobs WHERE status='failed' AND COALESCE(delivery_stage,'')<>'unknown'").fetchone()['n'],
              'replies': db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages').fetchone()['n']}
    return [{'key': k, 'label': label, 'description': description, 'count': values[k], 'href': '/overview/' + k+('?view=all'if k=='replies'else'')}
            for k, (label, description) in METRICS.items() if k!='cancelled']


def details(db, metric, query='', page=1,reply_view='all'):
    if metric not in METRICS:
        raise ValueError('统计项目不存在')
    if metric=='replies':
        from .inbox_review import page as review_page
        return review_page(db,reply_view,query,page)
    query = query.strip()[:200]
    if metric in {'pending', 'contacted'}:
        sent_to = contacted(db)
        known = directory(db, query)
        if metric == 'pending':
            queued=queued_recipients(db);by_email={r['email']:r for r in contacts(db)}
            rows=[by_email.get(email,{'email':email}) for email in sorted(queued)]
            if query:
                matches={r['email'] for r in known}
                rows=[r for r in rows if r['email'] in matches or query.casefold() in r['email'].casefold()]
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
        if metric=='records':where.append("m.status<>'cancelled'")
        if metric in {'sent', 'failed','cancelled'}:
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
        if replies:
            from .reply_details import message_kind
            from .rental_location_policy import render_location_policy
            for row in rows:
                row['message_kind']=message_kind(row)
                row['reply_body']=render_location_policy(row.get('reply_body') or '')
    return dict(metric=metric, label=METRICS[metric][0], definition=METRICS[metric][1],
                rows=rows, total=total, page=page, pages=pages, query=query)
