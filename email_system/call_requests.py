"""A source-linked telephone follow-up queue; never dials or sends a message."""
import csv
import io
import json
import re

SCHEMA="""
CREATE TABLE IF NOT EXISTS rental_call_requests (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 account_id INTEGER NOT NULL REFERENCES mail_accounts(id),
 message_id TEXT NOT NULL,thread_key TEXT NOT NULL,recipient TEXT NOT NULL,
 phone_numbers_json TEXT NOT NULL,request_text TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',assignee TEXT NOT NULL DEFAULT '',note TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(account_id,message_id)
);
CREATE TABLE IF NOT EXISTS rental_call_briefings (
 request_id INTEGER PRIMARY KEY REFERENCES rental_call_requests(id) ON DELETE CASCADE,
 details_json TEXT NOT NULL DEFAULT '{}',
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def requested(body):
    from .mail_content import current_business_text
    text=current_business_text(body)
    return bool(re.search(
        r'(?i)(?:(?:please|could you|can you|would you|give me|give us|let\'s)\b[^.\n]{0,40}(?:\bcall\b|\bphone\b)'
        r'|\bcall (?:me|us)\b|\bphone (?:me|us)\b'
        r'|(?:reach|contact) me (?:by phone|at \+?\d)'
        r'|my (?:phone|cell|mobile|number) is'
        r'|电话联系|给我(?:打)?电话|通话)', text))


def capture(db,account_id,message_id,thread_key,recipient,body):
    if not requested(body):return False
    numbers=[]
    for value in re.findall(r'(?<!\w)\+?\d[\d ()\-.]{6,24}\d(?!\w)',body):
        digits=re.sub(r'\D','',value)
        if 10<=len(digits)<=15 and digits not in {re.sub(r'\D','',v) for v in numbers}:numbers.append(value.strip())
    from .mail_content import current_business_text
    cur=db.execute('''INSERT INTO rental_call_requests(account_id,message_id,thread_key,recipient,phone_numbers_json,request_text)
        VALUES(?,?,?,?,?,?) ON CONFLICT(account_id,message_id) DO NOTHING''',
        (account_id,message_id,thread_key,recipient,json.dumps(numbers),current_business_text(body)[:6000]))
    return bool(cur.rowcount)


def rows(db,status='pending',query=''):
    if status not in {'all','pending','assigned','done'}:status='pending'
    # Export iterates every match; the on-screen list remains bounded.
    from .call_briefing import enrich
    from .broker_directory import source_rows_for
    cursor=db.execute('''SELECT c.*,a.email_address account_email,m.id reply_id,
        m.subject source_subject,m.received_at source_received_at,b.details_json
        FROM rental_call_requests c JOIN mail_accounts a ON a.id=c.account_id
        LEFT JOIN auto_reply_messages m ON m.account_id=c.account_id AND m.message_id=c.message_id
        LEFT JOIN rental_call_briefings b ON b.request_id=c.id
        WHERE c.status=? OR ?='all' ORDER BY c.id DESC''',(status,status))
    query=str(query or '').strip().casefold()[:200]
    while True:
        batch=[dict(r) for r in cursor.fetchmany(100)]
        if not batch:break
        emails=list({r['recipient'].lower() for r in batch})
        directory=source_rows_for(db,emails)
        profiles={r['email']:dict(r) for r in db.execute('SELECT email,names_json,companies_json FROM broker_contact_profiles WHERE email IN ('+','.join('?' for _ in emails)+')',emails)}
        for record in batch:
            email=record['recipient'].lower();item=enrich(db,record,directory.get(email,[]),profiles.get(email))
            text=' '.join(str(item.get(k) or '') for k in ('broker_name','broker_company','recipient','account_email','assignee','note','request_text'))
            text+=' '+json.dumps(item['properties'],ensure_ascii=False)+' '+' '.join(item['phone_numbers'])
            if not query or query in text.casefold():yield item


def page(db,status='pending',query=''):
    if status not in {'all','pending','assigned','done'}:status='pending'
    from itertools import islice
    selected=list(islice(rows(db,status,query),501));has_more=len(selected)>500
    counts={r['status']:r['n'] for r in db.execute('SELECT status,COUNT(*) n FROM rental_call_requests GROUP BY status')}
    return {'requests':selected[:500],'counts':counts,'status':status,'query':str(query or '')[:200],'has_more':has_more}


def update(db,ident,status,assignee='',note='',details=None):
    from .call_briefing import FIELDS
    if status not in {'pending','assigned','done'}:raise ValueError('电话事项状态无效')
    if len(assignee)>100 or len(note)>2000:raise ValueError('负责人或备注过长')
    if not db.execute('SELECT 1 FROM rental_call_requests WHERE id=?',(ident,)).fetchone():raise ValueError('电话事项不存在')
    if details is not None:
        if not isinstance(details,dict) or set(details)-FIELDS.keys():raise ValueError('补充资料字段无效')
        for key,value in details.items():
            if not isinstance(value,str) or len(value)>FIELDS[key] or '\x00' in value:raise ValueError('补充资料格式或长度无效：'+key)
    db.execute('UPDATE rental_call_requests SET status=?,assignee=?,note=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(status,assignee,note,ident))
    if details is not None:
        from .call_briefing import load
        previous=db.execute('SELECT details_json FROM rental_call_briefings WHERE request_id=?',(ident,)).fetchone()
        values=load(previous['details_json'],{}) if previous else {}
        values.update({k:v.strip() for k,v in details.items()})
        db.execute('''INSERT INTO rental_call_briefings(request_id,details_json) VALUES(?,?)
            ON CONFLICT(request_id) DO UPDATE SET details_json=excluded.details_json,updated_at=CURRENT_TIMESTAMP''',
            (ident,json.dumps(values,ensure_ascii=False)))
        from .rental_contacts import event
        event(db,'call.briefing_updated',{'request_id':ident,'fields':sorted(details)},actor='operator')


def export(db,status='all',query=''):
    return export_rows(rows(db,status,query))


EXPORT_HEADERS=['编号','中介姓名','中介公司','联系人邮箱','对方电话号码（未核验）','电话来源/类型','我方邮箱','承租公司',
        '房源地址','房号/套间','面积','报价/费用原话（非确认全包月租）','房源信息来源','房源核实状态','待沟通事项',
        '原始请求','状态','负责人','备注','来源邮件主题','收信时间（加州时间）','来源邮件编号','Message-ID','来源邮件路径',
        '资料原话依据','中介办公地址（非房源）','资料提醒','创建时间（UTC）','更新时间（UTC）']


def export_values(requests):
    """One authoritative row projection for both CSV and formatted Excel."""
    from .display_time import california_time
    for r in requests:
        for prop in r['properties'] or [{}]:
            yield [r['id'],r['broker_name'],r['broker_company'],r['recipient'],' / '.join(r['phone_numbers']),
                ' / '.join(p['label']+': '+p['number'] for p in r['phone_details']),r['account_email'],r['tenant_company'],
                prop.get('address') or '尚未提供',prop.get('suite',''),prop.get('area',''),prop.get('rent_quote',''),
                prop.get('source',''),prop.get('verification','待提供房源信息'),r['talking_points'],r['request_text'],
                r['status_label'],r['assignee'],r['note'],r['source_subject'],california_time(r['source_received_at']),r['reply_id'],
                r['message_id'],r['source_href'],prop.get('evidence',''),r['broker_office_address'],'；'.join(r['warnings']),r['created_at'],r['updated_at']]


def export_rows(requests):
    """Render a handoff snapshot; also usable for a read-only pre-deploy audit."""
    output=io.StringIO();writer=csv.writer(output);writer.writerow(EXPORT_HEADERS)
    for values in export_values(requests):
        writer.writerow([("'"+str(v)) if str(v).lstrip().startswith(('=','+','-','@')) else '' if v is None else v for v in values])
    return ('\ufeff'+output.getvalue()).encode('utf-8')
