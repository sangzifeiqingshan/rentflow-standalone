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


def page(db,status='pending'):
    if status not in {'all','pending','assigned','done'}:status='pending'
    rows=[dict(r) for r in db.execute('''SELECT c.*,a.email_address account_email,m.id reply_id
        FROM rental_call_requests c JOIN mail_accounts a ON a.id=c.account_id
        LEFT JOIN auto_reply_messages m ON m.account_id=c.account_id AND m.message_id=c.message_id
        WHERE c.status=? OR ?='all' ORDER BY c.id DESC LIMIT 500''',(status,status))]
    for r in rows:r['phone_numbers']=json.loads(r.pop('phone_numbers_json'))
    counts={r['status']:r['n'] for r in db.execute('SELECT status,COUNT(*) n FROM rental_call_requests GROUP BY status')}
    return {'requests':rows,'counts':counts,'status':status}


def update(db,ident,status,assignee='',note=''):
    if status not in {'pending','assigned','done'}:raise ValueError('电话事项状态无效')
    if len(assignee)>100 or len(note)>2000:raise ValueError('负责人或备注过长')
    db.execute('UPDATE rental_call_requests SET status=?,assignee=?,note=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(status,assignee,note,ident))


def export(db):
    output=io.StringIO();writer=csv.writer(output)
    writer.writerow(['编号','联系人邮箱','我方邮箱','对方电话号码（未核验）','原始请求','状态','负责人','备注','来源邮件编号'])
    for r in page(db,'all')['requests']:
        values=[r['id'],r['recipient'],r['account_email'],' / '.join(r['phone_numbers']),r['request_text'],r['status'],r['assignee'],r['note'],r['reply_id']]
        writer.writerow([("'"+str(v)) if str(v).startswith(('=','+','-','@')) else v for v in values])
    return ('\ufeff'+output.getvalue()).encode('utf-8')
