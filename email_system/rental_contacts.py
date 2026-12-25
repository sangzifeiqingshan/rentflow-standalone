"""Authorized correspondents, stable sending identity and scoped suppression."""
from email.utils import getaddresses
import hashlib
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def normalize(email):
    email = str(email or '').strip().lower()
    if not re.fullmatch(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+', email) or len(email) > 320:
        raise ValueError('请输入有效联系邮箱')
    return email


def canonical(db, email):
    email = str(email or '').strip().lower()
    seen = set()
    while email and email not in seen:
        seen.add(email)
        row = db.execute('SELECT canonical FROM rental_contact_links WHERE alias=?', (email,)).fetchone()
        if not row:
            break
        email = row['canonical']
    return email


def registered(db, email):
    email = str(email or '').strip().lower()
    root = canonical(db, email)
    row = db.execute('SELECT active FROM rental_contacts WHERE email=?', (root,)).fetchone()
    if row:
        return bool(row['active'])
    return bool(db.execute('SELECT 1 FROM knowledge_emails WHERE LOWER(email)=?', (root,)).fetchone())


def event(db, kind, payload, root_key='', case_id=None, actor='system'):
    db.execute('INSERT INTO rental_events(case_id,root_key,kind,actor,payload_json) VALUES(?,?,?,?,?)',
               (case_id, root_key, kind, actor, json.dumps(payload, ensure_ascii=False)))


def save_contact(db, email, label='', timezone='', owner_account_id=None, source='operator'):
    email = normalize(email)
    if db.execute('SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=?', (email,)).fetchone():
        raise ValueError('系统绑定邮箱不能作为租赁联系人')
    if timezone:
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError('联系人时区无效') from None
    if owner_account_id and not db.execute('SELECT 1 FROM mail_accounts WHERE id=?', (owner_account_id,)).fetchone():
        raise ValueError('发件邮箱不存在')
    old = db.execute('SELECT owner_account_id FROM rental_contacts WHERE email=?', (email,)).fetchone()
    if old and old['owner_account_id'] and owner_account_id and old['owner_account_id'] != owner_account_id:
        if db.execute("SELECT 1 FROM mail_jobs WHERE account_id=? AND LOWER(recipients)=? AND status IN ('queued','sending','sent')",
                      (old['owner_account_id'], email)).fetchone():
            raise ValueError('该联系人已有固定发件身份及往来，请保留原邮箱，避免重复联系')
    db.execute('''INSERT INTO rental_contacts(email,label,timezone,owner_account_id,source)
        VALUES(?,?,?,?,?) ON CONFLICT(email) DO UPDATE SET
          label=excluded.label,timezone=excluded.timezone,
          owner_account_id=COALESCE(excluded.owner_account_id,rental_contacts.owner_account_id),
          updated_at=CURRENT_TIMESTAMP''', (email, str(label)[:200], timezone, owner_account_id or None, source))
    event(db, 'contact.updated', {'email': email, 'timezone': timezone}, actor='operator')
    return email


def owner_for(db, email, account_ids):
    email = canonical(db, email)
    account_ids = sorted(account_ids)
    if not account_ids:
        raise ValueError('没有可用发件邮箱')
    row = db.execute('SELECT owner_account_id FROM rental_contacts WHERE email=?', (email,)).fetchone()
    if row and row['owner_account_id']:
        if row['owner_account_id'] not in account_ids:
            raise ValueError('该联系人的固定发件邮箱当前不可用')
        return row['owner_account_id']
    previous=db.execute("SELECT account_id FROM mail_jobs WHERE LOWER(recipients)=? AND status IN ('queued','sending','sent') ORDER BY id LIMIT 1",(email,)).fetchone()
    if previous and previous['account_id'] not in account_ids:
        raise ValueError('请使用该联系人历史往来的发件邮箱')
    account = previous['account_id'] if previous else account_ids[int(hashlib.sha256(email.encode()).hexdigest()[:8], 16) % len(account_ids)]
    db.execute("INSERT INTO rental_contacts(email,owner_account_id,source) VALUES(?,?,'existing_contact') "
               'ON CONFLICT(email) DO UPDATE SET owner_account_id=excluded.owner_account_id,updated_at=CURRENT_TIMESTAMP',
               (email, account))
    return account


def suppression(db, email, root_key='', office_key=''):
    targets = [('contact', canonical(db, email)), ('conversation', root_key), ('office', office_key)]
    for scope, target in targets:
        if target:
            row = db.execute('SELECT reason FROM rental_suppressions WHERE scope=? AND target=?', (scope, target)).fetchone()
            if row:
                return row['reason']
    return ''


def suppress(db, scope, target, reason):
    if scope not in {'contact', 'conversation', 'office'} or not target:
        raise ValueError('停止联系范围无效')
    if scope == 'contact':
        target = canonical(db, normalize(target))
    db.execute('INSERT INTO rental_suppressions(scope,target,reason) VALUES(?,?,?) '
               'ON CONFLICT(scope,target) DO UPDATE SET reason=excluded.reason', (scope, target, str(reason)[:2000]))
    if scope == 'contact':
        emails = [target, *[r['alias'] for r in db.execute('SELECT alias FROM rental_contact_links WHERE canonical=?', (target,))]]
        for email in emails:
            db.execute("UPDATE rental_tasks SET status='cancelled',note=? WHERE recipient=? AND status IN ('open','blocked','queued')",
                       (reason, email))
    elif scope == "office":
        db.execute("UPDATE rental_tasks SET status='cancelled',note=? WHERE case_id IN (SELECT id FROM rental_application_cases WHERE conversation_key=?) AND status IN ('open','blocked','queued')",(reason,target))
    else:
        db.execute("UPDATE rental_tasks SET status='cancelled',note=? WHERE root_key=? AND status IN ('open','blocked','queued')",
                   (reason, target))
    event(db, 'contact.suppressed', {'scope': scope, 'target': target, 'reason': reason})


def link_actor(db, alias, parent, account_id=None, thread_key='', source='operator'):
    alias, parent = normalize(alias), canonical(db, normalize(parent))
    if alias == parent:
        return
    existing = db.execute('SELECT canonical FROM rental_contact_links WHERE alias=?', (alias,)).fetchone()
    if existing and existing['canonical'] != parent:
        raise ValueError('该邮箱已关联另一联系人，不能自动覆盖')
    if registered(db, alias) and canonical(db, alias) != parent:
        raise ValueError('不能自动合并两个独立登记的联系人')
    db.execute('INSERT INTO rental_contact_links(alias,canonical,account_id,thread_key,source) VALUES(?,?,?,?,?) '
               'ON CONFLICT(alias) DO NOTHING', (alias, parent, account_id, thread_key, source))
    event(db, 'contact.linked', {'alias': alias, 'canonical': parent, 'source': source})


def remember_cc(db, account_id, thread, sender, message):
    if not thread or canonical(db, sender) != canonical(db, thread['peer']):
        return
    bound = {r['email_address'].lower() for r in db.execute('SELECT email_address FROM mail_accounts')}
    for _, email in getaddresses(message.get_all('Cc', [])):
        email = email.lower()
        if not email or email in bound or email == sender.lower():
            continue
        try:
            link_actor(db, email, sender, account_id, thread['thread_key'], 'known_correspondent_cc')
        except ValueError:
            continue


def inspect_unknown(db, account_id, sender, message, raw, message_id):
    """A thread reference alone creates a review candidate, never blanket permission."""
    refs = re.findall(r'<[^<>\s]+>', str(message.get('In-Reply-To', '')) + ' ' + str(message.get('References', '')))[-20:]
    if not refs:
        return None
    placeholders = ','.join('?' for _ in refs)
    rows = db.execute(f'''SELECT t.thread_key,t.peer,j.recipients,j.cc,j.bcc FROM mail_jobs j
        JOIN auto_reply_threads t ON t.account_id=j.account_id
          AND t.thread_key=COALESCE(NULLIF(j.external_thread_key,''),j.outbound_id)
        WHERE j.account_id=? AND j.status='sent' AND j.outbound_id IN ({placeholders})''',
        (account_id, *refs)).fetchall()
    parents = {canonical(db, row['peer']) for row in rows}
    if len(parents) != 1:
        return None
    row = rows[0]; parent = canonical(db, row['peer'])
    recipients = {email.lower() for item in rows for _, email in getaddresses([item['recipients'],item['cc'],item['bcc']])}
    if sender.lower() in recipients:
        link_actor(db, sender, parent, account_id, row['thread_key'], 'explicit_outbound_recipient')
        return parent
    from .auto_reply import _message_body
    payload = raw if raw and len(raw) <= 20 * 1024 * 1024 else None
    db.execute('''INSERT INTO rental_contact_candidates
        (account_id,message_id,sender,canonical,thread_key,subject,preview,raw_message,note)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id,message_id) DO NOTHING''',
        (account_id,message_id,sender.lower(),parent,row['thread_key'],str(message.get('Subject',''))[:500],
         _message_body(message, limit=12000),payload,
         '' if payload else '邮件超过保留上限，需从原邮箱重新读取，不会假装已保存附件'))
    return None


def approve_candidate(db, candidate_id):
    row = db.execute('SELECT * FROM rental_contact_candidates WHERE id=?', (candidate_id,)).fetchone()
    if not row or row['status'] not in {'pending','approved'}:
        raise ValueError('候选来信不存在或已处理')
    if row['raw_message'] is None:
        raise ValueError('未保留完整邮件，请从原邮箱读取后再处理')
    link_actor(db,row['sender'],row['canonical'],row['account_id'],row['thread_key'],'operator_approved')
    db.execute("UPDATE rental_contact_candidates SET status='approved' WHERE id=?",(candidate_id,))


def list_contacts(db):
    emails = {r['email'].lower() for r in db.execute('SELECT DISTINCT email FROM knowledge_emails')}
    emails |= {r['email'] for r in db.execute('SELECT email FROM rental_contacts')}
    result = []
    for email in sorted(emails):
        row = db.execute('SELECT * FROM rental_contacts WHERE email=?',(email,)).fetchone()
        item = dict(row) if row else {'email':email,'label':'','timezone':'','owner_account_id':None,'active':1,'source':'knowledge'}
        item['suppressed'] = suppression(db,email)
        item['aliases'] = [r['alias'] for r in db.execute('SELECT alias FROM rental_contact_links WHERE canonical=?',(email,))]
        result.append(item)
    return result
