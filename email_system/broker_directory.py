"""Typed broker fields and source-to-mailbox links, independent of property data.

An address may belong to several source records. Preserve all of them rather
than choosing one person's name/office and silently discarding the others.
The caller owns the transaction; this module never activates or sends mail.
"""
import hashlib
import json
import re

from .rental_contacts import normalize

FIELDS = (
    'broker_id', 'full_name', 'company_name', 'job_title', 'office_name',
    'office_address', 'city', 'state', 'postal_code', 'country', 'scope_status',
    'business_email', 'mobile_phone', 'office_phone', 'direct_phone', 'unknown_phone',
    'license_numbers', 'profile_urls', 'source_codes', 'biography_excerpt', 'last_seen_at',
)


def text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def synchronize_profiles(db, source_files=None):
    """Idempotently populate all 21 columns from retained, authorized raw rows.

    Immutable provenance keys are checked for contradictory data before any
    write. Existing contact statuses, labels, ownership and stop rules are not
    modified. Unknown file names remain empty, rather than being invented.
    """
    source_files = source_files or {}
    profiles = db.execute('SELECT email,source_hash,source_rows_json FROM broker_contact_profiles ORDER BY email').fetchall()
    records, links, excluded = {}, set(), set()
    for profile in profiles:
        email = normalize(profile['email'])
        rows = json.loads(profile['source_rows_json'])
        if not isinstance(rows, list):
            raise ValueError('经纪人来源记录必须为数组')
        for source in rows:
            if not isinstance(source, dict) or not isinstance(source.get('data'), dict):
                raise ValueError('经纪人来源记录缺少原始字段')
            values = {field: text(source['data'].get(field)) for field in FIELDS}
            source_hash = text(source.get('source_hash') or profile['source_hash'])
            sheet = text(source.get('source_sheet'))
            row = source.get('source_row')
            if not source_hash or not sheet or isinstance(row, bool) or not isinstance(row, int) or row < 1:
                raise ValueError('经纪人来源文件哈希、工作表或行号无效')
            key = (source_hash, sheet, row)
            if 'synthetic' in values['source_codes'].lower():
                excluded.add(key)
                continue
            if values['business_email']:
                addresses = {normalize(value) for value in re.split(r'[;,\r\n]+', values['business_email']) if value.strip()}
                if email not in addresses:
                    raise ValueError('联系人邮箱与原始来源行不一致')
            fingerprint = hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            item = {**values, 'source_hash': source_hash, 'source_file': text(source.get('source_file') or source_files.get(source_hash)),
                    'source_sheet': sheet, 'source_row': row, 'content_hash': fingerprint}
            if key in records and records[key]['content_hash'] != fingerprint:
                raise ValueError('同一来源行出现冲突数据，已停止导入')
            records[key] = item
            links.add((key, email))

    existing = {(r['source_hash'], r['source_sheet'], r['source_row']): dict(r) for r in
                db.execute('SELECT id,source_hash,source_sheet,source_row,content_hash FROM broker_directory_records')}
    for key, item in records.items():
        if key in existing and existing[key]['content_hash'] != item['content_hash']:
            raise ValueError('已入库的同一来源行发生冲突，已停止导入')
    columns = (*FIELDS, 'source_hash', 'source_file', 'source_sheet', 'source_row', 'content_hash')
    inserted = 0
    for key, item in records.items():
        if key not in existing:
            row = db.execute('INSERT INTO broker_directory_records(' + ','.join(columns) + ') VALUES(' +
                             ','.join('?' for _ in columns) + ') RETURNING id', [item[c] for c in columns]).fetchone()
            existing[key] = {'id': row['id'], 'content_hash': item['content_hash']}
            inserted += 1
    saved_links = {(r['record_id'], r['email']) for r in db.execute('SELECT record_id,email FROM broker_directory_emails')}
    inserted_links = 0
    for key, email in sorted(links):
        pair = (existing[key]['id'], email)
        if pair not in saved_links:
            db.execute('INSERT INTO broker_directory_emails(record_id,email) VALUES(?,?)', pair)
            saved_links.add(pair)
            inserted_links += 1
    return {'profile_emails': len(profiles), 'source_records': len(records), 'email_associations': len(links),
            'inserted_records': inserted, 'inserted_email_associations': inserted_links,
            'excluded_synthetic_rows': len(excluded), 'emails_sent': 0, 'outreach_status_changed': False}


def search_emails(db, query):
    """Search source fields without returning biographies in directory lists."""
    query = text(query).lower()[:200]
    if not query:
        return set()
    escaped = query.replace('!', '!!').replace('%', '!%').replace('_', '!_')
    clause = ' OR '.join("LOWER(r." + name + ") LIKE ? ESCAPE '!'" for name in FIELDS)
    return {r['email'] for r in db.execute(
        'SELECT DISTINCT e.email FROM broker_directory_emails e JOIN broker_directory_records r ON r.id=e.record_id WHERE ' + clause,
        ['%' + escaped + '%'] * len(FIELDS))}


def source_rows_for(db, emails):
    """Load typed source details only for the visible contact page."""
    if not emails:
        return {}
    result = {}
    for row in db.execute('''SELECT e.email,r.* FROM broker_directory_emails e
        JOIN broker_directory_records r ON r.id=e.record_id WHERE e.email IN (''' + ','.join('?' for _ in emails) +
        ') ORDER BY e.email,r.source_hash,r.source_sheet,r.source_row', list(emails)):
        item = {key: row[key] for key in ('id', 'source_hash', 'source_file', 'source_sheet', 'source_row')}
        item['data'] = {field: row[field] for field in FIELDS}
        result.setdefault(row['email'], []).append(item)
    return result


def enable_business_contact_pool(db):
    """Include imported business mailboxes regardless of source scope labels.

    This is an explicit operator action. Stop rules and bound sender addresses
    remain excluded; no mail jobs or automation switches are changed.
    """
    from .rental_contacts import list_contacts, event
    pool = {r['email'] for r in db.execute('SELECT DISTINCT email FROM broker_directory_emails')}
    senders = {r['email_address'].lower() for r in db.execute('SELECT email_address FROM mail_accounts')}
    rows = [r for r in list_contacts(db) if r['email'] in pool]
    targets = [r['email'] for r in rows if not r['active'] and not r['suppressed'] and r['email'] not in senders]
    for offset in range(0, len(targets), 500):
        batch = targets[offset:offset+500]
        db.execute('UPDATE rental_contacts SET active=1,updated_at=CURRENT_TIMESTAMP WHERE active=0 AND email IN (' +
                   ','.join('?' for _ in batch) + ')', batch)
    if targets:
        event(db, 'contact.business_pool_enabled', {'newly_enabled': len(targets),
              'source_labels_are_reference_only': True}, actor='operator')
    return {'business_contacts': len(pool), 'newly_enabled': len(targets),
            'stopped_contacts_skipped': sum(bool(r['suppressed']) for r in rows),
            'emails_sent': 0, 'automation_switches_changed': False}
