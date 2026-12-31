"""DSN/bounce parsing, mail_jobs writeback, and hard-bounce suppression.

Bounce notices arrive as system mail and are still archived as ``ignored`` in
``auto_reply_messages`` (classification is unchanged). This module records the
structured bounce in ``mail_bounces``, links it to the matching sent job or
automatic reply, and suppresses only permanent recipient/domain failures.
Sender-IP policy blocks (Spamhaus, Proofpoint, ...) and temporary failures are
recorded for monitoring but never permanently suppress a valid recipient.
"""
import re
from datetime import datetime, timezone

from .rental_contacts import canonical, event, normalize, suppress

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_bounces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reply_id INTEGER NOT NULL REFERENCES auto_reply_messages(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL,
    recipient TEXT NOT NULL DEFAULT '',
    bounce_type TEXT NOT NULL DEFAULT 'unknown',
    status_code TEXT NOT NULL DEFAULT '',
    diagnostic TEXT NOT NULL DEFAULT '',
    job_id INTEGER,
    outbound_reply_id INTEGER,
    matched_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(reply_id, recipient)
);
CREATE INDEX IF NOT EXISTS idx_mail_bounces_job ON mail_bounces(job_id);
CREATE INDEX IF NOT EXISTS idx_mail_bounces_created ON mail_bounces(created_at);
"""

EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+"
)
MESSAGE_ID_RE = re.compile(r'<[^<>\s]{3,500}>')

_HIGH_PATTERNS = (
    r'(?im)^\s*(?:Final-Recipient|Original-Recipient)\s*:\s*([^\n]+)$',
    r'(?im)^\s*X-Failed-Recipients\s*:\s*([^\n]+)$',
    r'(?is)Delivery to the following recipient(?:\(s\))? failed permanently\s*:?\s*\n+(.{0,300})',
    r"(?is)Your message to\s+(.+?)\s+couldn't be delivered",
    r'(?is)The following recipient(?:\(s\))? could not be reached\s*:?\s*\n+(.{0,300})',
    r'(?is)could not be delivered to one or more recipients[^\n]*\n+(.{0,300})',
    r'(?m)^\s*<([^<>\s]+@[^<>\s]+)>\s*:',
    r'(?m)^\s*([^\s<>:@]+@[^\s<>:]+)\s*:\s*(?:host|mx\d*|mail|smtp|connection|4\d\d|5\d\d)\b',
)

_POLICY_RE = re.compile(
    r'spamhaus|listed by css|proofpoint|blocked using|block ?list|black ?list|bad reputation|'
    r'zen\.mimecast|administrative prohibition|envelope blocked|detected as spam|'
    r'rejected as spam|spam filter|policy rejection|relay access denied|'
    r'sender address rejected|client host .{0,80}blocked|ip address .{0,80}listed|ip reputation|blocked by',
    re.I,
)
_HARD_RE = re.compile(
    r'user unknown|unknown user|no such user|no such recipient|does not exist|doesn\'t exist|'
    r'recipient not found|address not found|invalid recipient|invalid address|unrouteable|'
    r'mailbox unavailable|mailbox not found|no mailbox|mailbox disabled|account disabled|'
    r'account has been disabled|recipient address rejected|host or domain name not found|'
    r'name service error|domain not found|no such domain|nxdomain|nullmx|null mx|no valid mx|'
    r'mx record.{0,30}not found|unable to route|not a valid mailbox|unknown recipient|'
    r'recipient rejected|mailbox does not exist|address rejected|no such address',
    re.I,
)
_SOFT_RE = re.compile(
    r'mailbox full|over quota|quota exceeded|insufficient system storage|try again later|'
    r'temporary|temporarily|greylist|grey list|greylisted|deferred|timed out|timeout|'
    r'connection refused|connection timed out|resources temporarily|too many connections|'
    r'rate limit|throttl|service unavailable|mailbox busy|please retry|retry later',
    re.I,
)
_ENHANCED_RE = re.compile(r'\b([245]\.\d{1,3}\.\d{1,3})\b')
_SMTP_RE = re.compile(r'\b([245]\d\d)\b')


def _utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _clean_address(value):
    value = str(value or '').strip().strip('<>"\'(),;:')
    if value.lower().startswith('rfc822;'):
        value = value[7:].strip()
    match = EMAIL_RE.search(value)
    return match.group(0).rstrip('.').lower() if match else ''


def _excluded(address, own_addresses):
    if address in own_addresses:
        return True
    local = address.partition('@')[0]
    if local in {'mailer-daemon', 'postmaster', 'noreply', 'no-reply', 'donotreply', 'do-not-reply'}:
        return True
    return local.startswith(('mailer-daemon', 'postmaster'))


def extract_recipients(body, *, own_addresses=(), known_recipients=()):
    """Extract failed recipient address(es) from a DSN body, highest-confidence first."""
    text = str(body or '')
    own = {str(item).strip().lower() for item in own_addresses if item}
    known = {str(item).strip().lower() for item in known_recipients if item}

    def filtered(values):
        result = []
        for value in values:
            address = _clean_address(value)
            if address and EMAIL_RE.fullmatch(address) and not _excluded(address, own) and address not in result:
                result.append(address)
        return result

    high = []
    for pattern in _HIGH_PATTERNS:
        for match in re.finditer(pattern, text):
            high.extend(EMAIL_RE.findall(match.group(1)))
    high = filtered(high)
    if known:
        preferred = [address for address in high if address in known]
        if preferred:
            high = preferred
    if high:
        return high[:5]
    medium = []
    for match in re.finditer(r'(?im)^\s*(?:To|X-Original-To|Delivered-To|X-Rcpt-To)\s*:\s*(.+?)\s*$', text):
        medium.extend(EMAIL_RE.findall(match.group(1)))
    medium = filtered(medium)
    if medium:
        return medium[:3]
    return filtered(EMAIL_RE.findall(text))[:1]


def _diagnostic_text(body, recipient):
    text = str(body or '')
    index = text.lower().find(str(recipient or '').lower()) if recipient else -1
    if index >= 0:
        window = text[max(0, index - 120):index + len(recipient) + 900]
    else:
        window = text[:1600]
    return ' '.join(window.split())[:500]


def status_code(text):
    """Return the enhanced status code (5.1.1) when present, else the SMTP code (550)."""
    text = str(text or '')
    enhanced = _ENHANCED_RE.search(text)
    if enhanced:
        return enhanced.group(1)
    smtp = _SMTP_RE.search(text)
    return smtp.group(1) if smtp else ''


def classify_bounce(diagnostic):
    """Classify a DSN diagnostic as hard, soft, policy or unknown.

    ``hard`` = permanent recipient/domain failure (safe to suppress).
    ``soft`` = temporary failure (retry later, never permanently suppress).
    ``policy`` = sender IP/reputation/spam policy block (not the recipient's fault).
    """
    text = str(diagnostic or '')
    code = status_code(text)
    if _POLICY_RE.search(text):
        return 'policy'
    if code.startswith('4'):
        return 'soft'
    if _HARD_RE.search(text):
        return 'hard'
    if _SOFT_RE.search(text):
        return 'soft'
    if code.startswith('5.1.') or code.startswith('5.2.1'):
        return 'hard'
    if code.startswith('5.2.2'):
        return 'soft'
    if code.startswith('5.7.'):
        return 'policy'
    return 'unknown'


def is_bounce_notice(sender='', subject='', body=''):
    sender = str(sender or '').lower()
    subject = str(subject or '').lower()
    body_lower = str(body or '').lower()
    if any(token in sender for token in ('mailer-daemon', 'postmaster')):
        return True
    if any(token in subject for token in (
            'delivery status notification', 'undelivered mail', 'undeliverable',
            'failure notice', 'mail delivery failed', 'returned mail', 'delivery failure', '退信')):
        return True
    return bool(re.search(
        r"your message to .{1,200}couldn't be delivered|delivery to the following recipient|"
        r"final-recipient:|the mail system|message could not be delivered|"
        r"could not be delivered to one or more recipients|mail delivery failed", body_lower))


def _own_addresses(db):
    return {str(row['email_address']).strip().lower()
            for row in db.execute('SELECT email_address FROM mail_accounts').fetchall()
            if row['email_address']}


def _known_recipients(db, account_id):
    rows = db.execute(
        """SELECT LOWER(TRIM(recipients)) AS recipient FROM mail_jobs
           WHERE account_id=? AND external_thread_key='' AND recipients<>''
           ORDER BY id DESC LIMIT 500""", (account_id,)).fetchall()
    return list(dict.fromkeys(row['recipient'] for row in rows if row['recipient']))


def _match_outbound(db, account_id, recipient, body, bounce_time):
    """Link the DSN to the sent mail_jobs row (or auto reply) it refers to."""
    message_ids = list(dict.fromkeys(MESSAGE_ID_RE.findall(str(body or ''))))
    job_id = None
    outbound_reply_id = None
    matched_by = ''
    for start in range(0, len(message_ids), 50):
        chunk = message_ids[start:start + 50]
        marks = ','.join('?' for _ in chunk)
        row = db.execute(
            f"""SELECT id FROM mail_jobs WHERE account_id=? AND outbound_id IN ({marks})
                AND status='sent' ORDER BY id DESC LIMIT 1""", (account_id, *chunk)).fetchone()
        if row:
            job_id = row['id']
            matched_by = 'message_id'
            break
        row = db.execute(
            f"""SELECT id FROM auto_reply_messages WHERE account_id=? AND outbound_id IN ({marks})
                AND status IN ('replied','uncertain') ORDER BY id DESC LIMIT 1""",
            (account_id, *chunk)).fetchone()
        if row:
            outbound_reply_id = row['id']
            matched_by = 'message_id'
            break
    if job_id is None and outbound_reply_id is None:
        candidates = []
        rows = db.execute(
            """SELECT id, sent_at FROM mail_jobs WHERE account_id=? AND status='sent'
               AND LOWER(TRIM(recipients))=? ORDER BY id DESC LIMIT 20""",
            (account_id, recipient)).fetchall()
        for row in rows:
            if bounce_time and row['sent_at'] and row['sent_at'] > bounce_time:
                continue
            candidates.append((row['sent_at'] or '', 'job', row['id']))
        replies = db.execute(
            """SELECT id, replied_at FROM auto_reply_messages WHERE account_id=?
               AND LOWER(TRIM(sender))=? AND status IN ('replied','uncertain')
               ORDER BY id DESC LIMIT 20""", (account_id, recipient)).fetchall()
        for row in replies:
            if bounce_time and row['replied_at'] and row['replied_at'] > bounce_time:
                continue
            candidates.append((row['replied_at'] or '', 'reply', row['id']))
        if candidates:
            _, kind, ident = max(candidates, key=lambda item: item[0])
            matched_by = 'recipient_account'
            if kind == 'job':
                job_id = ident
            else:
                outbound_reply_id = ident
    return job_id, outbound_reply_id, matched_by


def record_bounce(db, reply_id, account_id, *, sender='', subject='', body='',
                  received_at='', own_addresses=None, known_recipients=None):
    """Parse one stored DSN notice and write back its bounce. Idempotent, no commit."""
    body = str(body or '')
    if not is_bounce_notice(sender, subject, body):
        return []
    row = db.execute('SELECT received_at FROM auto_reply_messages WHERE id=?', (reply_id,)).fetchone()
    bounce_time = str(received_at or (row['received_at'] if row and row['received_at'] else '') or _utc_now())
    own = set(own_addresses) if own_addresses is not None else _own_addresses(db)
    known = list(known_recipients) if known_recipients is not None else _known_recipients(db, account_id)
    recipients = extract_recipients(body, own_addresses=own, known_recipients=known)
    results = []
    for recipient in recipients:
        diagnostic = _diagnostic_text(body, recipient)
        bounce_type = classify_bounce(diagnostic)
        code = status_code(diagnostic)
        job_id, outbound_reply_id, matched_by = _match_outbound(
            db, account_id, recipient, body, bounce_time)
        existing = db.execute(
            'SELECT * FROM mail_bounces WHERE reply_id=? AND recipient=?', (reply_id, recipient)).fetchone()
        created = False
        if existing:
            job_id = job_id or existing['job_id']
            outbound_reply_id = outbound_reply_id or existing['outbound_reply_id']
            matched_by = matched_by or existing['matched_by']
        else:
            db.execute(
                """INSERT INTO mail_bounces(reply_id,account_id,recipient,bounce_type,status_code,
                       diagnostic,job_id,outbound_reply_id,matched_by,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (reply_id, account_id, recipient, bounce_type, code, diagnostic,
                 job_id, outbound_reply_id, matched_by, bounce_time))
            created = True
        if job_id:
            db.execute(
                """UPDATE mail_jobs SET delivery_stage='bounced', bounce_type=?, bounced_at=?
                   WHERE id=? AND status='sent'""", (bounce_type, bounce_time, job_id))
        if outbound_reply_id:
            db.execute(
                """UPDATE auto_reply_messages SET delivery_stage='bounced'
                   WHERE id=? AND status IN ('replied','uncertain')""", (outbound_reply_id,))
        suppressed = False
        if bounce_type == 'hard':
            reason = '硬退信：收件地址永久无法投递' + (f'（{code}）' if code else '')
            try:
                target = normalize(recipient)
                root = canonical(db, target)
                if not db.execute(
                        "SELECT 1 FROM rental_suppressions WHERE scope='contact' AND target IN (?,?)",
                        (target, root)).fetchone():
                    suppress(db, 'contact', target, reason)
                    suppressed = True
            except ValueError:
                pass
        if created:
            event(db, 'mail.bounced', {
                'reply_id': reply_id, 'account_id': account_id, 'recipient': recipient,
                'bounce_type': bounce_type, 'status_code': code,
                'job_id': job_id, 'outbound_reply_id': outbound_reply_id,
            })
        results.append({
            'reply_id': reply_id, 'recipient': recipient, 'bounce_type': bounce_type,
            'status_code': code, 'job_id': job_id, 'outbound_reply_id': outbound_reply_id,
            'matched_by': matched_by, 'suppressed': suppressed, 'created': created,
        })
    return results


def backfill_bounces(db, *, since='', limit=0):
    """Idempotently process stored bounce notices. Caller commits or rolls back."""
    sql = """SELECT m.id AS reply_id, m.account_id, m.sender, m.subject, m.received_at,
                    COALESCE(NULLIF(r.source_body,''), NULLIF(m.question,''), NULLIF(c.body,'')) AS body
             FROM auto_reply_messages m
             LEFT JOIN reply_resources r ON r.reply_id=m.id
             LEFT JOIN reply_detail_cache c ON c.reply_id=m.id
             WHERE (LOWER(m.sender) LIKE '%mailer-daemon%' OR LOWER(m.sender) LIKE '%postmaster%'
                    OR LOWER(m.subject) LIKE '%delivery status notification%'
                    OR LOWER(m.subject) LIKE '%undelivered%' OR LOWER(m.subject) LIKE '%undeliverable%'
                    OR LOWER(m.subject) LIKE '%failure notice%' OR LOWER(m.subject) LIKE '%mail delivery failed%'
                    OR LOWER(m.subject) LIKE '%returned mail%' OR m.subject LIKE '%退信%'
                    OR LOWER(COALESCE(r.source_body,'')) LIKE '%final-recipient:%'
                    OR LOWER(COALESCE(r.source_body,'')) LIKE '%the mail system%'
                    OR LOWER(COALESCE(r.source_body,'')) LIKE '%delivery status notification%')
               AND NOT EXISTS (SELECT 1 FROM mail_bounces b WHERE b.reply_id=m.id)"""
    params = []
    if since:
        sql += " AND m.received_at>=?"
        params.append(since)
    sql += " ORDER BY m.id"
    if limit and int(limit) > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = db.execute(sql, tuple(params)).fetchall()
    stats = {
        'scanned': len(rows), 'bounces': 0, 'linked_jobs': 0, 'linked_replies': 0,
        'suppressed': 0, 'skipped_no_body': 0, 'skipped_no_recipient': 0,
        'by_type': {},
    }
    for row in rows:
        body = str(row['body'] or '')
        if not body.strip():
            stats['skipped_no_body'] += 1
            continue
        results = record_bounce(
            db, row['reply_id'], row['account_id'], sender=row['sender'], subject=row['subject'],
            body=body, received_at=row['received_at'])
        if not results:
            stats['skipped_no_recipient'] += 1
            continue
        for item in results:
            stats['bounces'] += 1
            stats['by_type'][item['bounce_type']] = stats['by_type'].get(item['bounce_type'], 0) + 1
            if item['job_id']:
                stats['linked_jobs'] += 1
            if item['outbound_reply_id']:
                stats['linked_replies'] += 1
            if item['suppressed']:
                stats['suppressed'] += 1
    return stats
