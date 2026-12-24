"""Read-only views of actual sent content and header-based inbound/outbound relationships."""

from email.utils import getaddresses, parseaddr

from .external_mail import MESSAGE_ID_PATTERN


def _peer(value):
    """Normalize a displayed From header to its mailbox identity."""
    return parseaddr(value or '')[1].strip().lower()


def _sent_by_id(db, account_id, message_id, peer):
    """Find a verified recorded send within the receiving account and correspondent."""
    job = db.execute("SELECT j.*,a.email_address FROM mail_jobs j JOIN mail_accounts a ON a.id=j.account_id WHERE j.account_id=? AND j.outbound_id=? AND j.status='sent' LIMIT 1",
                     (account_id, message_id)).fetchone()
    if job:
        recipients = {address.lower() for _, address in getaddresses([value for value in (job['recipients'], job['cc'], job['bcc']) if value and value.strip()])}
        if peer in recipients:
            return {'subject': job['subject'], 'body': job['body'], 'is_html': job['is_html'],
                    'from': job['email_address'], 'to': job['recipients'], 'sent_at': job['sent_at'],
                    'message_id': job['outbound_id'], 'kind': '发送任务', 'status': 'sent'}
    reply = db.execute("SELECT m.*,a.email_address FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id WHERE m.account_id=? AND m.outbound_id=? AND LOWER(TRIM(m.sender))=? AND m.status='replied' LIMIT 1",
                       (account_id, message_id, peer)).fetchone()
    if reply:
        return {'subject': reply['subject'], 'body': reply['reply_body'], 'is_html': 0,
                'from': reply['email_address'], 'to': reply['sender'], 'sent_at': reply['replied_at'],
                'message_id': reply['outbound_id'], 'kind': '自动回复', 'status': 'sent'}
    return None


def inbound_context(db, account_id, detail):
    """Use direct parent headers first; a References match is explicitly only an ancestor."""
    peer = _peer(detail.get('sender', ''))
    result = {'parent': None, 'match': '', 'responses': []}
    if not peer:
        return result
    direct = MESSAGE_ID_PATTERN.findall(detail.get('in_reply_to', ''))
    references = MESSAGE_ID_PATTERN.findall(detail.get('references', ''))
    for candidate, match in [(x, 'direct') for x in direct[-1:]] + [(x, 'reference') for x in reversed(references[-20:])]:
        sent = _sent_by_id(db, account_id, candidate, peer)
        if not sent:
            alias = db.execute('SELECT outbound_id FROM mail_gateway_references WHERE account_id=? AND gateway_id=?', (account_id, candidate)).fetchone()
            if alias:
                sent = _sent_by_id(db, account_id, alias['outbound_id'], peer)
                if sent:
                    match = 'gateway' if match == 'direct' else 'reference'
        if sent:
            result.update(parent=sent, match=match)
            break
    message_ids = MESSAGE_ID_PATTERN.findall(detail.get('message_id', ''))
    if message_ids:
        message_id = message_ids[0]
        direct_reply = db.execute("SELECT outbound_id FROM auto_reply_messages WHERE account_id=? AND message_id=? AND status='replied' AND LOWER(TRIM(sender))=?",
                                  (account_id, message_id, peer)).fetchone()
        if direct_reply:
            sent = _sent_by_id(db, account_id, direct_reply['outbound_id'], peer)
            if sent:
                result['responses'].append(sent)
        jobs = db.execute("SELECT outbound_id FROM mail_jobs WHERE account_id=? AND reply_to_id=? AND status='sent' ORDER BY id", (account_id, message_id)).fetchall()
        known = {item['message_id'] for item in result['responses']}
        for job in jobs:
            sent = _sent_by_id(db, account_id, job['outbound_id'], peer)
            if sent and sent['message_id'] not in known:
                result['responses'].append(sent)
                known.add(sent['message_id'])
    return result


def customer_history(db, sender, page):
    """Page received messages with their actual corresponding normal or queued replies."""
    total = db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages WHERE LOWER(TRIM(sender))=?', (sender,)).fetchone()['n']
    pages = max(1, (total + 29) // 30)
    page = max(1, min(page, pages))
    rows = db.execute('''SELECT m.*,a.email_address,
        CASE WHEN m.status='replied' THEN m.reply_body ELSE COALESCE(j.body,m.reply_body) END AS outgoing_body,
        CASE WHEN m.status='replied' THEN 'sent' ELSE COALESCE(j.status,m.status) END AS outgoing_status,
        CASE WHEN m.status='replied' THEN m.replied_at ELSE j.sent_at END AS outgoing_at
        FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id
        LEFT JOIN external_inbound i ON i.account_id=m.account_id AND i.message_id=m.message_id
        LEFT JOIN mail_jobs j ON CAST(j.id AS TEXT)=i.reply_job_id AND j.account_id=m.account_id
        WHERE LOWER(TRIM(m.sender))=? ORDER BY m.id DESC LIMIT 30 OFFSET ?''',
                      (sender, (page - 1) * 30)).fetchall()
    return rows, page, pages


def sent_history(db, account_id, page):
    """Combine normal sends and direct automatic replies without duplicating queued replies."""
    sql = '''SELECT j.id,'job' AS kind,j.subject,j.body,j.recipients AS recipient,j.sent_at,j.outbound_id
             FROM mail_jobs j WHERE j.account_id=? AND j.status='sent'
             UNION ALL
             SELECT m.id,'auto' AS kind,m.subject,m.reply_body,m.sender,m.replied_at,m.outbound_id
             FROM auto_reply_messages m WHERE m.account_id=? AND m.status='replied' '''
    total = db.execute('SELECT COUNT(*) AS n FROM (' + sql + ') sent', (account_id, account_id)).fetchone()['n']
    pages = max(1, (total + 29) // 30)
    page = max(1, min(page, pages))
    rows = db.execute("SELECT * FROM (" + sql + ") sent ORDER BY COALESCE(sent_at,'') DESC,id DESC LIMIT 30 OFFSET ?",
                      (account_id, account_id, (page - 1) * 30)).fetchall()
    return rows, page, pages
