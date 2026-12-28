"""Per-landlord reply archives. Historical test imports use a separate SQLite file.

Archive content is never a global answer, contact registration, or permission to send.
"""
import csv
import hashlib
import io
import json
import re
import sqlite3
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses,parseaddr
from html.parser import HTMLParser
from pathlib import Path

MAX_IMPORT_BYTES=8*1024*1024
MAX_ROWS=2000
ARCHIVE_SCHEMA='''
CREATE TABLE IF NOT EXISTS landlord_archive_messages (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 source_key TEXT NOT NULL UNIQUE,
 mailbox TEXT NOT NULL,
 landlord_email TEXT NOT NULL,
 actual_sender TEXT NOT NULL,
 direction TEXT NOT NULL DEFAULT 'inbound',
 subject TEXT NOT NULL DEFAULT '',
 body TEXT NOT NULL,
 message_id TEXT NOT NULL DEFAULT '',
 thread_key TEXT NOT NULL DEFAULT '',
 property_reference TEXT NOT NULL DEFAULT '',
 received_at TEXT NOT NULL DEFAULT '',
 source_kind TEXT NOT NULL,
 source_record TEXT NOT NULL DEFAULT '',
 source_label TEXT NOT NULL DEFAULT '',
 metadata_json TEXT NOT NULL DEFAULT '{}',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_landlord_archive_contact ON landlord_archive_messages(mailbox,landlord_email,id);
CREATE INDEX IF NOT EXISTS idx_landlord_archive_source ON landlord_archive_messages(source_record);
CREATE TABLE IF NOT EXISTS landlord_archive_sources (
 source_record TEXT PRIMARY KEY,
 archive_message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS landlord_archive_items (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 source_key TEXT NOT NULL UNIQUE,
 mailbox TEXT NOT NULL,
 landlord_email TEXT NOT NULL,
 property_reference TEXT NOT NULL DEFAULT '',
 conversation_key TEXT NOT NULL DEFAULT '',
 field_name TEXT NOT NULL,
 label TEXT NOT NULL,
 value_json TEXT NOT NULL,
 evidence TEXT NOT NULL,
 message_key TEXT NOT NULL DEFAULT '',
 source_kind TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'reported',
 source_message_id INTEGER,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_landlord_archive_items ON landlord_archive_items(mailbox,landlord_email,property_reference,id);
CREATE TABLE IF NOT EXISTS landlord_archive_imports (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 digest TEXT NOT NULL UNIQUE,
 filename TEXT NOT NULL,
 data BLOB NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
'''


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def _email(value):
    from .rental_contacts import normalize
    return normalize(parseaddr(str(value or ''))[1])


def test_store_path(app):
    configured=app.config.get('LANDLORD_TEST_DATABASE','')
    path=Path(configured).expanduser().resolve() if configured else (Path(app.instance_path)/'test-knowledge'/'landlord-replies.sqlite3').resolve()
    production=Path(app.config['DATABASE']).resolve()
    if str(path).casefold()==str(production).casefold():raise ValueError('测试知识库不能使用正式业务数据库路径')
    return path


@contextmanager
def store(app,environment,live_db=None):
    if environment=='live':
        if live_db is None:raise ValueError('正式档案缺少数据库上下文')
        yield live_db
        return
    if environment!='test':raise ValueError('知识库环境必须明确为 live 或 test')
    path=test_store_path(app);path.parent.mkdir(parents=True,exist_ok=True)
    connection=sqlite3.connect(path,timeout=30);connection.row_factory=sqlite3.Row
    try:
        tables={row['name'] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        allowed={'landlord_archive_messages','landlord_archive_sources','landlord_archive_items','landlord_archive_imports','sqlite_sequence','test_archive_metadata'}
        if tables-allowed:raise ValueError('指定文件含业务或其他数据库表，拒绝将其作为测试知识库')
        connection.execute('PRAGMA journal_mode=WAL')
        connection.executescript(ARCHIVE_SCHEMA)
        connection.execute('CREATE TABLE IF NOT EXISTS test_archive_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        connection.execute("INSERT INTO test_archive_metadata(key,value) VALUES('environment','test-only-no-mail') ON CONFLICT(key) DO NOTHING")
        marker=connection.execute("SELECT value FROM test_archive_metadata WHERE key='environment'").fetchone()[0]
        if marker!='test-only-no-mail':raise ValueError('测试档案环境标识不符')
        yield connection
        connection.commit()
    except Exception:
        connection.rollback();raise
    finally:connection.close()


def save_message(db,record,*,source_kind,source_record='',source_label=''):
    mailbox=_email(record.get('mailbox'));sender=_email(record.get('sender') or record.get('landlord_email'))
    landlord=_email(record.get('landlord_email') or sender)
    if mailbox==landlord:raise ValueError('房东邮箱不能与我方邮箱相同')
    direction=record.get('direction') or ('outbound' if sender==mailbox else 'inbound')
    if direction not in {'inbound','outbound'}:raise ValueError('邮件方向必须为 inbound 或 outbound')
    body=record.get('body');subject=record.get('subject','');date=record.get('received_at','');message_id=record.get('message_id','')
    if not isinstance(body,str) or not body.strip() or len(body)>262144:raise ValueError('每封邮件正文需为1至262144字的文本')
    if any(not isinstance(v,str) for v in (subject,date,message_id)):raise ValueError('主题、日期和邮件编号必须是文本')
    if len(subject)>2000 or len(date)>200 or len(message_id)>1000:raise ValueError('邮件主题、日期或编号过长')
    source_key=_hash(mailbox,landlord,direction,message_id,subject,body,date if not message_id else '')
    result=db.execute('''INSERT INTO landlord_archive_messages(source_key,mailbox,landlord_email,actual_sender,
        direction,subject,body,message_id,thread_key,property_reference,received_at,source_kind,source_record,source_label,metadata_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_key) DO NOTHING RETURNING id''',
        (source_key,mailbox,landlord,sender,direction,subject,body,message_id,str(record.get('thread_key',''))[:1000],
         str(record.get('property_reference',''))[:500],date,source_kind,source_record,source_label[:300],json.dumps(record.get('metadata',{}),ensure_ascii=False)))
    inserted=result.fetchone()
    message_id=inserted['id'] if inserted else db.execute('SELECT id FROM landlord_archive_messages WHERE source_key=?',(source_key,)).fetchone()['id']
    if source_record:
        db.execute('INSERT INTO landlord_archive_sources(source_record,archive_message_id) VALUES(?,?) ON CONFLICT(source_record) DO UPDATE SET archive_message_id=excluded.archive_message_id',(source_record,message_id))
    return message_id,bool(inserted)


def archive_inbound(db,inbound_id):
    row=db.execute('''SELECT i.*,a.email_address FROM external_inbound i JOIN mail_accounts a ON a.id=i.account_id
        WHERE i.id=?''',(inbound_id,)).fetchone()
    if not row:return None
    from .rental_contacts import canonical
    attachments=[dict(a) for a in db.execute('SELECT id,filename,content_type,size_bytes FROM external_attachments WHERE inbound_id=? ORDER BY id',(inbound_id,))]
    return save_message(db,{'mailbox':row['email_address'],'sender':row['sender'],'landlord_email':canonical(db,row['sender'],row['account_id'],row['thread_key']),
        'body':row['body'] or '[此邮件没有正文，见邮件附件记录]','subject':row['subject'],'message_id':row['message_id'],'thread_key':row['thread_key'],
        'metadata':{'attachments':attachments},
        'received_at':row['created_at']},source_kind='received_mail',source_record='external:'+str(inbound_id))


def archive_detail(db,account_id,detail,source_record=''):
    """Persist an already-read known reply, even if subsequent AI analysis fails."""
    from .rental_contacts import registered,canonical
    sender=parseaddr(str(detail.get('sender','')))[1].lower()
    if not registered(db,sender) or not detail.get('body'):return None
    account=db.execute('SELECT email_address FROM mail_accounts WHERE id=?',(account_id,)).fetchone()
    if not account or sender==account['email_address'].lower():return None
    return save_message(db,{'mailbox':account['email_address'],'landlord_email':canonical(db,sender),'sender':sender,
        'subject':detail.get('subject',''),'body':detail['body'],'message_id':detail.get('message_id',''),
        'thread_key':detail.get('in_reply_to',''),'received_at':str(detail.get('date') or ''),
        'metadata':{'attachments':[{k:a.get(k) for k in ('filename','content_type','size_bytes')} for a in detail.get('attachments',[]) if isinstance(a,dict)]}},
        source_kind='synchronized_reply',source_record=source_record)


def archive_case(db,row):
    from .rental_requirements import LABELS
    account=db.execute('SELECT email_address FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone()
    if not account:return
    from .rental_contacts import canonical
    mailbox=account['email_address'].lower();landlord=canonical(db,row['recipient']);state=json.loads(row['state_json'])
    for field,item in state.get('facts',{}).items():
        if field not in LABELS or not item.get('evidence'):continue
        message_key=str(item.get('message_key') or row['last_message_key']);value=json.dumps(item['value'],ensure_ascii=False,sort_keys=True)
        source=db.execute('''SELECT id FROM landlord_archive_messages WHERE mailbox=? AND landlord_email=?
            AND (message_id=? OR id=(SELECT archive_message_id FROM landlord_archive_sources WHERE source_record=?)) ORDER BY id DESC LIMIT 1''',(mailbox,landlord,message_key,'external:'+message_key)).fetchone()
        db.execute('''INSERT INTO landlord_archive_items(source_key,mailbox,landlord_email,property_reference,conversation_key,
            field_name,label,value_json,evidence,message_key,source_kind,status,source_message_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET
              source_message_id=COALESCE(excluded.source_message_id,landlord_archive_items.source_message_id),status=excluded.status''',
            (_hash(mailbox,landlord,row['conversation_key'],field,value,item['evidence'],message_key),mailbox,landlord,
             row['office_reference'] or row['property_id'],row['conversation_key'],field,LABELS[field],value,item['evidence'],
             message_key,'saved_condition','conflicting' if field in state.get('conflicts',{}) else 'reported',source['id'] if source else None))


def backfill_live(db):
    """Explicit local backfill only; no mailbox fetch, model invocation, or mail jobs."""
    from .rental_contacts import registered,canonical
    inserted=0;processed=0
    rows=db.execute('''SELECT i.id FROM external_inbound i WHERE NOT EXISTS
        (SELECT 1 FROM landlord_archive_sources m WHERE m.source_record='external:' || CAST(i.id AS TEXT))
        ORDER BY i.id LIMIT 2000''').fetchall()
    for row in rows:
        result=archive_inbound(db,row['id']);inserted+=bool(result and result[1]);processed+=1
    rows=db.execute('''SELECT m.*,a.email_address FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id
        WHERE m.question<>'' AND NOT EXISTS (SELECT 1 FROM external_inbound i WHERE i.account_id=m.account_id AND i.message_id=m.message_id)
        AND NOT EXISTS (SELECT 1 FROM landlord_archive_sources k WHERE k.source_record='auto:' || CAST(m.id AS TEXT))
        ORDER BY m.id LIMIT 2000''').fetchall()
    for row in rows:
        landlord=canonical(db,row['sender'],row['account_id'],row['thread_key'])
        if not registered(db,landlord):continue
        _,created=save_message(db,{'mailbox':row['email_address'],'landlord_email':landlord,
            'sender':row['sender'],'subject':row['subject'],'body':row['question'],'message_id':row['message_id'],
            'thread_key':row['thread_key'],'received_at':row['received_at'] or ''},source_kind='saved_reply',source_record='auto:'+str(row['id']))
        inserted+=created;processed+=1
    for row in db.execute('SELECT * FROM rental_application_cases ORDER BY id'):
        archive_case(db,row)
    return {'inserted':inserted,'processed':processed,'batch_limit':2000}


def _scope(db,mailbox,landlord,environment):
    mailbox=_email(mailbox) if mailbox else ''
    landlord=_email(landlord) if landlord else ''
    aliases=[landlord] if landlord else []
    if landlord and environment=='live':
        from .rental_contacts import canonical
        landlord=canonical(db,landlord)
        aliases=[landlord,*[r['alias'] for r in db.execute('SELECT alias FROM rental_contact_links WHERE canonical=?',(landlord,))]]
    return mailbox,landlord,aliases


def search(db,environment,*,mailbox='',landlord='',q='',page=1):
    mailbox,landlord,aliases=_scope(db,mailbox,landlord,environment)
    q=str(q).strip()[:200];page=max(1,int(page or 1));where=[];params=[]
    if mailbox:where.append('mailbox=?');params.append(mailbox)
    if aliases:where.append('landlord_email IN ('+','.join('?' for _ in aliases)+')');params+=aliases
    if q:
        where.append('(subject LIKE ? OR body LIKE ? OR property_reference LIKE ? OR landlord_email LIKE ?)');params +=['%'+q+'%']*4
    clause=' WHERE '+' AND '.join(where) if where else ''
    total=db.execute('SELECT COUNT(*) AS n FROM landlord_archive_messages'+clause,tuple(params)).fetchone()['n']
    page=min(page,max(1,(total+29)//30))
    messages=[dict(r) for r in db.execute('SELECT * FROM landlord_archive_messages'+clause+' ORDER BY received_at DESC,id DESC LIMIT 30 OFFSET ?',(*params,(page-1)*30))]
    item_where=[];item_params=[]
    if mailbox:item_where.append('mailbox=?');item_params.append(mailbox)
    if aliases:item_where.append('landlord_email IN ('+','.join('?' for _ in aliases)+')');item_params+=aliases
    if q:item_where.append('(label LIKE ? OR evidence LIKE ? OR property_reference LIKE ?)');item_params+=['%'+q+'%']*3
    item_clause=' WHERE '+' AND '.join(item_where) if item_where else ''
    items=[dict(r) for r in db.execute('SELECT * FROM landlord_archive_items'+item_clause+' ORDER BY id DESC LIMIT 200',tuple(item_params))]
    from .rental_application import _display
    for item in items:
        item['value']=json.loads(item['value_json']);item['display']=_display(item['field_name'],item['value'])
        item['status_label']='存在矛盾，需核实' if item['status']=='conflicting' else '历史表述，未核验'
    contacts=[dict(r) for r in db.execute('''SELECT mailbox,landlord_email,COUNT(*) AS messages,MAX(received_at) AS latest_reply
        FROM landlord_archive_messages GROUP BY mailbox,landlord_email ORDER BY latest_reply DESC,landlord_email LIMIT 1000''')]
    return {'environment':environment,'mailbox':mailbox,'landlord':landlord,'search':q,'page':page,'pages':max(1,(total+29)//30),
            'total':total,'messages':messages,'items':items,'contacts':contacts,'is_test':environment=='test'}


class _Text(HTMLParser):
    def __init__(self):super().__init__();self.parts=[];self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in {'script','style'}:self.hidden+=1
        if tag in {'br','p','div','li'}:self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in {'script','style'}:self.hidden=max(0,self.hidden-1)
    def handle_data(self,data):
        if not self.hidden:self.parts.append(data)


def parse_upload(upload,mailbox='',landlord=''):
    raw=upload.stream.read(MAX_IMPORT_BYTES+1)
    if not raw or len(raw)>MAX_IMPORT_BYTES:raise ValueError('历史邮件文件需为1字节至8MB')
    filename=Path(upload.filename or '').name;suffix=Path(filename).suffix.lower()
    if suffix=='.eml':
        mail=BytesParser(policy=policy.default).parsebytes(raw)
        part=mail.get_body(preferencelist=('plain','html'))
        if part is None:raise ValueError('EML没有可读取的正文')
        body=part.get_content()
        if part.get_content_type()=='text/html':
            text=_Text();text.feed(body);body=''.join(text.parts)
        sender=_email(str(mail.get('From','')))
        actual_mailbox=_email(mailbox)
        recipients=[email.lower() for _,email in getaddresses(mail.get_all('To',[])) if email.lower()!=actual_mailbox]
        owner=landlord or (recipients[0] if sender==actual_mailbox and len(recipients)==1 else '' if sender==actual_mailbox else sender)
        if not owner:raise ValueError('发信记录存在多个收件人，请明确房东邮箱')
        data=[{'mailbox':actual_mailbox,'landlord_email':owner,'sender':sender,'body':body,
            'subject':str(mail.get('Subject','')),'message_id':str(mail.get('Message-ID','')),'received_at':str(mail.get('Date','')),
            'thread_key':str(mail.get('In-Reply-To','')),'metadata':{'attachments':[str(p.get_filename()) for p in mail.iter_attachments()]}}]
    elif suffix in {'.json','.csv'}:
        try:
            text=raw.decode('utf-8-sig');data=json.loads(text) if suffix=='.json' else list(csv.DictReader(io.StringIO(text)))
        except (ValueError,UnicodeError,csv.Error) as exc:raise ValueError('请使用UTF-8编码的有效JSON或CSV') from exc
        if isinstance(data,dict):data=data.get('messages',[data])
    elif suffix=='.xlsx':
        from zipfile import ZipFile,BadZipFile
        from openpyxl import load_workbook
        try:
            with ZipFile(io.BytesIO(raw)) as archive:
                if sum(item.file_size for item in archive.infolist())>64*1024*1024:raise ValueError('Excel解压后过大')
            book=load_workbook(io.BytesIO(raw),read_only=True,data_only=True,keep_links=False)
            try:
                sheet=book.worksheets[0]
                if (sheet.max_row or 0)>MAX_ROWS+1 or (sheet.max_column or 0)>30:raise ValueError('每批最多2000封、30列')
                rows=list(sheet.iter_rows(max_row=MAX_ROWS+2,max_col=30,values_only=True))
                data=[dict(zip(rows[0],row)) for row in rows[1:] if any(v is not None for v in row)]
            finally:book.close()
        except (BadZipFile,KeyError,IndexError,OSError) as exc:raise ValueError('Excel文件无效') from exc
    else:raise ValueError('支持EML、CSV、JSON、XLSX历史邮件；当前导入只写测试知识库')
    if not isinstance(data,list) or not data or len(data)>MAX_ROWS:raise ValueError('每批需要1至2000封邮件')
    aliases={'房东邮箱':'landlord_email','我方邮箱':'mailbox','发件人':'sender','主题':'subject','正文':'body','时间':'received_at',
             '邮件编号':'message_id','办公室':'property_reference','direction':'direction','from':'sender','date':'received_at'}
    records=[]
    for index,item in enumerate(data,1):
        if not isinstance(item,dict):raise ValueError(f'第{index}封邮件不是有效对象')
        record={aliases.get(str(k).strip().lower(),str(k).strip().lower()):v for k,v in item.items() if k is not None}
        record['mailbox']=record.get('mailbox') or mailbox
        record['landlord_email']=record.get('landlord_email') or landlord or record.get('sender')
        record['received_at']=str(record.get('received_at') or '')
        record['subject']=str(record.get('subject') or '')
        if not isinstance(record.get('metadata',{}),dict):raise ValueError(f'第{index}封邮件的metadata必须是对象')
        records.append(record)
    return records,filename,raw


def import_test(app,upload,mailbox='',landlord=''):
    """No live connection argument by design. Imports are atomic and never send."""
    records,filename,raw=parse_upload(upload,mailbox,landlord);inserted=0
    with store(app,'test') as db:
        digest=hashlib.sha256(raw).hexdigest()
        db.execute('INSERT INTO landlord_archive_imports(digest,filename,data) VALUES(?,?,?) ON CONFLICT(digest) DO NOTHING',(digest,filename,raw))
        import_id=db.execute('SELECT id FROM landlord_archive_imports WHERE digest=?',(digest,)).fetchone()['id']
        for index,record in enumerate(records,1):
            record['metadata']={**record.get('metadata',{}),'import_id':import_id}
            try:
                _,created=save_message(db,record,source_kind='historical_test_import',source_record=f'import:{filename}:{index}',source_label=filename)
                inserted+=created
            except ValueError as exc:raise ValueError(f'第{index}封邮件：{exc}') from exc
    return {'environment':'test','inserted':inserted,'duplicates':len(records)-inserted,'filename':filename,'total':len(records),'import_id':import_id}
