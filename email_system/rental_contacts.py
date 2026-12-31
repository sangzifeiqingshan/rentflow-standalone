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


def canonical(db, email, account_id=None, thread_key=''):
    email = str(email or '').strip().lower()
    seen = set()
    while email and email not in seen:
        seen.add(email)
        if account_id and thread_key:
            scoped=db.execute('SELECT canonical FROM rental_participant_links WHERE account_id=? AND thread_key=? AND alias=?',(account_id,thread_key,email)).fetchone()
            if scoped:
                email=scoped['canonical'];continue
        row = db.execute('SELECT canonical,account_id,thread_key,source FROM rental_contact_links WHERE alias=?', (email,)).fetchone()
        if not row:
            break
        from .rental_autonomy import enabled
        if enabled() and row['source']!='operator' and row['account_id'] and row['thread_key'] and (row['account_id']!=account_id or row['thread_key']!=thread_key):break
        email = row['canonical']
    return email


def migrate_participant_links(db):
    """Constrain legacy automatic links without expanding any participant access."""
    for row in db.execute("SELECT * FROM rental_contact_links WHERE account_id IS NOT NULL AND thread_key<>'' AND source IN ('known_correspondent_cc','explicit_outbound_recipient','operator_approved')").fetchall():
        existing=db.execute('SELECT canonical FROM rental_participant_links WHERE account_id=? AND thread_key=? AND alias=?',(row['account_id'],row['thread_key'],row['alias'])).fetchone()
        if existing and existing['canonical']!=row['canonical']:continue
        db.execute('INSERT INTO rental_participant_links(account_id,thread_key,alias,canonical,source) VALUES(?,?,?,?,?) ON CONFLICT(account_id,thread_key,alias) DO NOTHING',(row['account_id'],row['thread_key'],row['alias'],row['canonical'],row['source']))
        db.execute('DELETE FROM rental_contact_links WHERE alias=?',(row['alias'],))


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
    if row and row['owner_account_id'] in account_ids:
        return row['owner_account_id']
    previous=db.execute("SELECT account_id FROM mail_jobs WHERE LOWER(recipients)=? AND status IN ('queued','sending','sent') ORDER BY id LIMIT 1",(email,)).fetchone()
    if previous and previous['account_id'] in account_ids:
        account=previous['account_id']
    else:
        account = account_ids[int(hashlib.sha256(email.encode()).hexdigest()[:8], 16) % len(account_ids)]
    if not row or not row['owner_account_id']:
        db.execute("INSERT INTO rental_contacts(email,owner_account_id,source) VALUES(?,?,'existing_contact') "
                   'ON CONFLICT(email) DO UPDATE SET owner_account_id=excluded.owner_account_id,updated_at=CURRENT_TIMESTAMP',
                   (email, account))
    return account


def suppression(db, email, root_key='', office_key=''):
    account_id=None;thread_key=''
    if root_key.startswith('mail:'):
        _,account,thread_key=root_key.split(':',2)
        account_id=int(account) if account.isdigit() else None
    elif root_key:
        row=db.execute('SELECT account_id,thread_key FROM rental_application_cases WHERE root_key=? OR conversation_key=? LIMIT 1',(root_key,root_key)).fetchone()
        if row:account_id,thread_key=row['account_id'],row['thread_key']
    targets = [('contact', canonical(db, email,account_id,thread_key)), ('conversation', root_key), ('office', office_key)]
    for scope, target in targets:
        if target:
            row = db.execute('SELECT reason FROM rental_suppressions WHERE scope=? AND target=?', (scope, target)).fetchone()
            if row:
                return row['reason']
    return ''


COLD_OUTREACH_REPLIED_REASON = '收件人已回复，不再发送冷外联'
COLD_OUTREACH_SUPPRESSED_PREFIX = '收件人已停止联系：'
COLD_OUTREACH_CANCELLED_NOTE = '收件人已回复或已停止联系，取消冷外联'


def outreach_block_reason(db, email):
    """Return a reason when cold outreach must not contact this address again.

    Applies to every sending account: a contact who replied to us or who is in
    rental_suppressions (including hard-bounced addresses) is excluded.
    """
    address = str(email or '').strip().lower()
    if not address:
        return ''
    canonical_address = canonical(db, address)
    targets = list(dict.fromkeys(target for target in (address, canonical_address) if target))
    for target in targets:
        reason = suppression(db, target)
        if reason:
            return COLD_OUTREACH_SUPPRESSED_PREFIX + reason
    if targets:
        placeholders = ','.join('?' for _ in targets)
        aliases = [r['alias'] for r in db.execute(
            f"SELECT alias FROM rental_contact_links WHERE canonical IN ({placeholders}) "
            f"UNION SELECT alias FROM rental_participant_links WHERE canonical IN ({placeholders})",
            (*targets, *targets)).fetchall()]
        lookup = list(dict.fromkeys([*targets, *aliases]))
        placeholders = ','.join('?' for _ in lookup)
        if db.execute(
                f"SELECT 1 FROM auto_reply_messages WHERE status IN ('replied','uncertain','handoff','failed') "
                f"AND LOWER(TRIM(sender)) IN ({placeholders}) LIMIT 1", tuple(lookup)).fetchone():
            return COLD_OUTREACH_REPLIED_REASON
    return ''


def cancel_cold_outreach_for_recipient(db, email, reason=''):
    """Cancel queued cold-outreach jobs for one recipient across all accounts."""
    address = str(email or '').strip().lower()
    if not address:
        return 0
    canonical_address = canonical(db, address)
    targets = list(dict.fromkeys(target for target in (address, canonical_address) if target))
    if not targets:
        return 0
    placeholders = ','.join('?' for _ in targets)
    aliases = [r['alias'] for r in db.execute(
        f"SELECT alias FROM rental_contact_links WHERE canonical IN ({placeholders}) "
        f"UNION SELECT alias FROM rental_participant_links WHERE canonical IN ({placeholders})",
        (*targets, *targets)).fetchall()]
    targets = list(dict.fromkeys([*targets, *aliases]))
    placeholders = ','.join('?' for _ in targets)
    rows = db.execute(
        f"""SELECT id FROM mail_jobs WHERE status='queued' AND external_thread_key=''
            AND (campaign_send=1 OR scheduled_inquiry=1)
            AND LOWER(TRIM(recipients)) IN ({placeholders})""", tuple(targets)).fetchall()
    ids = [row['id'] for row in rows]
    if not ids:
        return 0
    note = str(reason or COLD_OUTREACH_CANCELLED_NOTE)[:500]
    id_placeholders = ','.join('?' for _ in ids)
    db.execute(f"UPDATE mail_jobs SET status='cancelled', error_message=? "
               f"WHERE id IN ({id_placeholders}) AND status='queued'", (note, *ids))
    db.execute(f"UPDATE rental_tasks SET status='cancelled', note=?, updated_at=CURRENT_TIMESTAMP "
               f"WHERE job_id IN ({id_placeholders}) AND status IN ('open','blocked','queued')",
               (note, *ids))
    event(db, 'outreach.cancelled', {'recipient': canonical_address or address, 'job_ids': ids, 'reason': note})
    return len(ids)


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
        cancel_cold_outreach_for_recipient(db, target, '已停止联系：' + str(reason)[:200])
    elif scope == "office":
        db.execute("UPDATE rental_tasks SET status='cancelled',note=? WHERE case_id IN (SELECT id FROM rental_application_cases WHERE conversation_key=?) AND status IN ('open','blocked','queued')",(reason,target))
    else:
        db.execute("UPDATE rental_tasks SET status='cancelled',note=? WHERE root_key=? AND status IN ('open','blocked','queued')",
                   (reason, target))
    event(db, 'contact.suppressed', {'scope': scope, 'target': target, 'reason': reason})


def link_actor(db, alias, parent, account_id=None, thread_key='', source='operator'):
    from .rental_autonomy import enabled
    alias, parent = normalize(alias), canonical(db, normalize(parent))
    if alias == parent:
        return
    if enabled() and account_id and thread_key and source!='operator':
        existing=db.execute('SELECT canonical FROM rental_participant_links WHERE account_id=? AND thread_key=? AND alias=?',(account_id,thread_key,alias)).fetchone()
        if existing and existing['canonical']!=parent:raise ValueError('此会话中的参与人已关联另一联系人')
        if registered(db,alias) and canonical(db,alias)!=parent:raise ValueError('不能合并两个独立登记的联系人')
        db.execute('INSERT INTO rental_participant_links(account_id,thread_key,alias,canonical,source) VALUES(?,?,?,?,?) ON CONFLICT(account_id,thread_key,alias) DO NOTHING',(account_id,thread_key,alias,parent,source))
        event(db,'contact.linked',{'alias':alias,'canonical':parent,'source':source,'account_id':account_id,'thread_key':thread_key})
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
    if not thread or canonical(db, sender,account_id,thread['thread_key']) != canonical(db, thread['peer']):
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
    """References alone grant no access. Ask the known correspondent to confirm."""
    refs = re.findall(r'<[^<>\s]+>', str(message.get('In-Reply-To', '')) + ' ' + str(message.get('References', '')))[-20:]
    if not refs:
        return None
    placeholders = ','.join('?' for _ in refs)
    rows = db.execute(f'''SELECT t.thread_key,t.peer,j.recipients,j.cc,j.bcc FROM mail_jobs j
        JOIN auto_reply_threads t ON t.account_id=j.account_id
          AND t.thread_key=COALESCE(NULLIF(j.external_thread_key,''),j.outbound_id)
        WHERE j.account_id=? AND j.status='sent' AND j.outbound_id IN ({placeholders})''',
        (account_id, *refs)).fetchall()
    rows=[*rows,*db.execute(f'''SELECT t.thread_key,t.peer,m.sender AS recipients,'' AS cc,'' AS bcc
        FROM auto_reply_messages m JOIN auto_reply_threads t ON t.account_id=m.account_id AND t.thread_key=m.thread_key
        WHERE m.account_id=? AND m.status='replied' AND m.outbound_id IN ({placeholders})''',(account_id,*refs)).fetchall()]
    parents = {canonical(db, row['peer']) for row in rows}
    if len(parents) != 1 or len({r['thread_key'] for r in rows})!=1:
        return None
    row = rows[0]; parent = canonical(db, row['peer'])
    recipients = {email.lower() for item in rows for _, email in getaddresses([v for v in (item['recipients'],item['cc'],item['bcc']) if v and v.strip()]) if email}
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
    from .rental_autonomy import enabled
    if enabled():schedule_identity_confirmation(db,account_id,message_id)
    return None


def participant_thread(db,account_id,email,message=None,thread_key=''):
    """A scoped assistant is known only in the thread actually referenced."""
    if thread_key:
        row=db.execute('SELECT thread_key,canonical FROM rental_participant_links WHERE account_id=? AND thread_key=? AND alias=?',(account_id,thread_key,email)).fetchone()
        return row['thread_key'] if row and registered(db,row['canonical']) else ''
    if message is None:return ''
    refs=re.findall(r'<[^<>\s]+>',str(message.get('In-Reply-To',''))+' '+str(message.get('References','')))[-20:]
    matches=set()
    for row in db.execute('SELECT thread_key,canonical FROM rental_participant_links WHERE account_id=? AND alias=?',(account_id,email)):
        if not registered(db,row['canonical']):continue
        key=row['thread_key']
        for ref in refs:
            if ref==key or db.execute('SELECT 1 FROM auto_reply_threads WHERE account_id=? AND thread_key=? AND expected_id=?',(account_id,key,ref)).fetchone() or db.execute("SELECT 1 FROM mail_jobs WHERE account_id=? AND external_thread_key=? AND outbound_id=? AND status='sent'",(account_id,key,ref)).fetchone() or db.execute("SELECT 1 FROM auto_reply_messages WHERE account_id=? AND thread_key=? AND outbound_id=? AND status='replied'",(account_id,key,ref)).fetchone():
                matches.add(key)
    return next(iter(matches)) if len(matches)==1 else ''


def schedule_identity_confirmation(db,account_id,message_id):
    from .rental_workflow import task
    import secrets
    row=db.execute('SELECT * FROM rental_contact_candidates WHERE account_id=? AND message_id=?',(account_id,message_id)).fetchone()
    if not row or row['status'] not in {'pending','awaiting_confirmation'}:return
    if suppression(db,row['canonical']):return
    shared=db.execute("SELECT c.id FROM rental_contact_candidates c JOIN rental_contact_challenges v ON v.candidate_id=c.id WHERE c.account_id=? AND c.thread_key=? AND c.sender=? AND c.canonical=? AND c.status='awaiting_confirmation' ORDER BY c.id LIMIT 1",(account_id,row['thread_key'],row['sender'],row['canonical'])).fetchone()
    if shared and shared['id']!=row['id']:
        db.execute("UPDATE rental_contact_candidates SET status='awaiting_confirmation',note='复用此会话已经发起的身份确认，保留原信等待自动接续' WHERE id=?",(row['id'],));return
    db.execute('INSERT INTO rental_contact_challenges(candidate_id,token) VALUES(?,?) ON CONFLICT(candidate_id) DO NOTHING',(row['id'],secrets.token_hex(4).upper()))
    task(db,'participant:'+str(row['id']),'participant_confirmation',root=f"mail:{account_id}:{row['thread_key']}",account=account_id,recipient=row['canonical'],thread=row['thread_key'],payload={'candidate_id':row['id']},max_attempts=1,note='系统向原联系人确认新参与人身份；确认前不共享资料')
    db.execute("UPDATE rental_contact_candidates SET status='awaiting_confirmation',note='已安排向原联系人自动确认，等待邮件回复' WHERE id=?",(row['id'],))


def confirm_participant(db,account_id,thread_key,sender,content):
    """Accept only an explicit token returned by the original known peer."""
    from .mail_content import current_business_text
    text=current_business_text(content)
    for row in db.execute("SELECT c.*,v.token FROM rental_contact_candidates c JOIN rental_contact_challenges v ON v.candidate_id=c.id WHERE c.account_id=? AND c.thread_key=? AND c.canonical=? AND c.status='awaiting_confirmation'",(account_id,thread_key,sender.lower())).fetchall():
        pattern=r'(?im)^\s*AUTHORIZE\s+'+re.escape(row['sender'])+r'\s+'+re.escape(row['token'])+r'\s*[.!]?\s*$'
        sent=db.execute("SELECT 1 FROM rental_tasks t JOIN mail_jobs j ON j.id=t.job_id WHERE t.task_key=? AND j.status='sent'",('participant:'+str(row['id']),)).fetchone()
        natural=any(row['token'].casefold() in line.casefold() and row['sender'].casefold() in line.casefold()
                    and re.search(r'^\s*(?:yes[, ]+)?(?:(?:i|we)\s+(?:hereby\s+)?(?:authorize|approve|confirm)\b|(?:authorize|approve|confirm)\s+'+re.escape(row['sender'])+r'\b|(?:我|我们)(?:授权|确认))',line,re.I)
                    and not re.search(r"\b(?:no|not|never|deny|reject|cannot|unauthorized|unauthorised|whether|if)\b|n['’]t|不|拒绝|[?？]",line,re.I)
                    for line in text.splitlines())
        if sent and (re.search(pattern,text,re.I) or natural):
            link_actor(db,row['sender'],row['canonical'],account_id,thread_key,'peer_confirmed')
            db.execute("UPDATE rental_contact_candidates SET status='approved',note='原联系人已通过确认邮件授权，等待自动处理原信' WHERE account_id=? AND thread_key=? AND sender=? AND canonical=? AND status='awaiting_confirmation'",(account_id,thread_key,row['sender'],row['canonical']))
            event(db,'contact.automatically_confirmed',{'candidate_id':row['id'],'account_id':account_id,'thread_key':thread_key})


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
    saved = {r['email']:dict(r) for r in db.execute('SELECT * FROM rental_contacts')}
    emails |= set(saved)
    links = {r['alias']:dict(r) for r in db.execute('SELECT * FROM rental_contact_links')}
    aliases = {}
    for row in [*links.values(), *db.execute('SELECT alias,canonical FROM rental_participant_links')]:
        aliases.setdefault(row['canonical'],set()).add(row['alias'])
    stopped = {r['target']:r['reason'] for r in db.execute("SELECT target,reason FROM rental_suppressions WHERE scope='contact'")}
    from .rental_autonomy import enabled
    autonomous=enabled()
    result = []
    for email in sorted(emails):
        item = dict(saved[email]) if email in saved else {'email':email,'label':'','timezone':'','owner_account_id':None,'active':1,'source':'knowledge'}
        root,seen=email,set()
        while root in links and root not in seen:
            seen.add(root);link=links[root]
            if autonomous and link['source']!='operator' and link['account_id'] and link['thread_key']:
                break
            root=link['canonical']
        item['suppressed'] = stopped.get(root,'')
        item['aliases']=sorted(aliases.get(email,set()))
        result.append(item)
    return result
