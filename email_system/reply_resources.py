"""Read-only PDF/listing resources, including archived automatic notices.

Resource processing cannot send mail or change delivery state. Remote content is
untrusted reference data, and never confirms a negotiated rental condition.
"""
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from datetime import datetime,timedelta,timezone
from html.parser import HTMLParser
from urllib.parse import urljoin,urlsplit,urlunsplit

SCHEMA="""
CREATE TABLE IF NOT EXISTS reply_resources (
 reply_id INTEGER PRIMARY KEY REFERENCES auto_reply_messages(id),
 source_body TEXT NOT NULL DEFAULT '',urls_json TEXT NOT NULL DEFAULT '[]',
 status TEXT NOT NULL DEFAULT 'pending',result_json TEXT NOT NULL DEFAULT '{}',
 last_error TEXT NOT NULL DEFAULT '',next_retry_at TEXT,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS reply_resource_files (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 reply_id INTEGER NOT NULL REFERENCES auto_reply_messages(id),
 filename TEXT NOT NULL,content_type TEXT NOT NULL,data BLOB NOT NULL,sha256 TEXT NOT NULL,
 UNIQUE(reply_id,filename,sha256)
);
"""
MAX_BYTES=20*1024**2


class ListingHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.parts=[];self.links=[];self.resource_links=[];self.hidden=0;self.anchor='';self.anchor_text=[]
    def handle_starttag(self,tag,attrs):
        if tag in {'script','style','head','template'}:self.hidden+=1
        if tag=='a':
            value=dict(attrs).get('href','')
            if value.startswith(('http://','https://','/')):self.links.append(value)
            self.anchor=value;self.anchor_text=[]
        if tag in {'p','br','div','tr','li'}:self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in {'script','style','head','template'}:self.hidden=max(0,self.hidden-1)
        if tag=='a':
            if self.anchor and re.search(r'(?i)download|brochure|flyer|listing|property|attachment|floor.?plan|下载|附件|房源|宣传',' '.join(self.anchor_text)):self.resource_links.append(self.anchor)
            self.anchor='';self.anchor_text=[]
    def handle_data(self,data):
        if not self.hidden:self.parts.append(data)
        if self.anchor and not self.hidden:self.anchor_text.append(data)


def urls_in(body,extra=()):
    urls=[*extra,*re.findall(r'https?://[^\s<>"\]\)]+',body)]
    return list(dict.fromkeys(u.rstrip('.,;') for u in urls if len(u)<3000 and u.startswith(('http://','https://'))))[:60]


def property_link(url,*,hinted=False):
    low=url.lower()
    if re.search(r'unsubscribe|optout|opt-out|privacy|cookies|preferences|linkedin|facebook|twitter|instagram|youtube|vcard|mailto:|confirm.*email|activate|reset.*password',low):return False
    return hinted or bool(re.search(r'\.pdf(?:[?#]|$)|brochure|flyer|listing|properties[./]|property|for.lease|loopnet|crexi|commercialcafe|availability',low))


def public_target(url):
    from .events import _require_public_ip
    target=urlsplit(url)
    if target.scheme not in {'http','https'} or not target.hostname or target.username or target.password or any(ord(c)<=32 for c in url):raise ValueError('不支持的资料链接')
    if target.port not in (None,80,443):raise ValueError('资料链接端口不支持')
    host=target.hostname.rstrip('.').lower()
    if host in {'localhost','localhost.localdomain'} or host.endswith(('.local','.internal')):raise ValueError('资料链接不能指向内部地址')
    try:address=ipaddress.ip_address(host)
    except ValueError:pass
    else:_require_public_ip(address)
    return target


def fetch_public(url):
    """Bounded GET with DNS pinning, TLS verification, and validated redirects."""
    from .events import _require_public_ip
    for _ in range(4):
        target=public_target(url);host=target.hostname;port=target.port or (443 if target.scheme=='https' else 80)
        addresses=socket.getaddrinfo(host,port,type=socket.SOCK_STREAM,proto=socket.IPPROTO_TCP)
        if not addresses:raise OSError('资料链接域名解析失败')
        for *_,address in addresses:_require_public_ip(ipaddress.ip_address(address[0]))
        family,kind,proto,_,address=addresses[0]
        connection=http.client.HTTPConnection(host,port,timeout=8)
        raw=socket.socket(family,kind,proto);raw.settimeout(8)
        try:
            raw.connect(address)
            connection.sock=ssl.create_default_context().wrap_socket(raw,server_hostname=host) if target.scheme=='https' else raw
            path=target.path or '/'
            if target.query:path+='?'+target.query
            connection.request('GET',path,headers={'User-Agent':'MailPilot-Property-Reader/1.0','Accept':'application/pdf,text/html','Accept-Encoding':'identity'})
            with connection.getresponse() as response:
                if response.status in {301,302,303,307,308}:
                    location=response.getheader('Location')
                    if not location:raise ValueError('资料链接跳转缺少地址')
                    url=urljoin(url,location);continue
                if response.status!=200:raise OSError('资料链接返回HTTP '+str(response.status))
                length=response.getheader('Content-Length')
                if length and int(length)>MAX_BYTES:raise ValueError('资料文件超过20MB')
                chunks=[];size=0;deadline=time.monotonic()+15
                while True:
                    if time.monotonic()>deadline:raise TimeoutError('资料下载超时')
                    chunk=response.read1(min(65536,MAX_BYTES+1-size))
                    if not chunk:break
                    chunks.append(chunk);size+=len(chunk)
                    if size>MAX_BYTES:raise ValueError('资料文件超过20MB')
                data=b''.join(chunks)
                return url,response.getheader('Content-Type','').split(';')[0],data
        finally:
            connection.close();raw.close()
    raise ValueError('资料链接跳转次数过多')


def capture_message(db,reply_id,message,body):
    from .inbox import _attachments
    if not hasattr(message,'iter_attachments'):
        from email import policy
        from email.parser import BytesParser
        message=BytesParser(policy=policy.default).parsebytes(message.as_bytes())
    extra=[];hints=[]
    for part in message.walk():
        if part.get_content_type()=='text/html':
            parser=ListingHTML()
            try:parser.feed((part.get_payload(decode=True) or b'').decode(part.get_content_charset() or 'utf-8',errors='replace'));extra.extend(parser.links);hints.extend(parser.resource_links)
            except (ValueError,LookupError):pass
    db.execute('''INSERT INTO reply_resources(reply_id,source_body,urls_json,result_json) VALUES(?,?,?,?)
        ON CONFLICT(reply_id) DO UPDATE SET source_body=excluded.source_body,urls_json=excluded.urls_json,result_json=excluded.result_json''',
        (reply_id,body[:200000],json.dumps(urls_in(body,extra)),json.dumps({'hinted_urls':urls_in('',hints)})))
    total=0
    for item in _attachments(message):
        data=item['data'];total+=len(data)
        if total>32*1024**2 or len(data)>MAX_BYTES:continue
        filename=re.sub(r'[\x00-\x1f\x7f]','',item['filename']).replace('\\','/').rsplit('/',1)[-1] or 'attachment'
        db.execute('''INSERT INTO reply_resource_files(reply_id,filename,content_type,data,sha256) VALUES(?,?,?,?,?)
            ON CONFLICT(reply_id,filename,sha256) DO NOTHING''',
            (reply_id,filename,item['content_type'],data,hashlib.sha256(data).hexdigest()))


def queue(db,reply_id):
    db.execute('''INSERT INTO reply_resources(reply_id) VALUES(?) ON CONFLICT(reply_id)
        DO UPDATE SET status='pending',last_error='',updated_at=CURRENT_TIMESTAMP WHERE reply_resources.status<>'processing' ''',(reply_id,))


def fetch_message(app,account,message_id):
    from .inbox import _open_inbox,_read_message
    if not message_id or any(c in message_id for c in '\r\n\x00'):raise ValueError('原邮件标识无效')
    term='"'+message_id.replace('\\','\\\\').replace('"','\\"')+'"'
    with _open_inbox(app,account) as (client,_):
        status,data=client.uid('SEARCH',None,'HEADER','Message-ID',term)
        if status!='OK':raise RuntimeError('无法定位原邮件')
        for uid in ((data[0] or b'').split() if data else [])[-5:]:
            if not uid.isdigit():continue
            message,error=_read_message(client,int(uid))
            if message and str(message.get('Message-ID','')).strip()==message_id:return message
    raise ValueError('当前收件箱未找到这封原邮件')


def view(db,reply_id):
    row=db.execute('SELECT * FROM reply_resources WHERE reply_id=?',(reply_id,)).fetchone()
    result=json.loads(row['result_json']) if row else {}
    files=[{'id':r['id'],'filename':r['filename'],'bytes':r['bytes'],'kind':'resource'} for r in db.execute('SELECT id,filename,LENGTH(data) bytes FROM reply_resource_files WHERE reply_id=?',(reply_id,))]
    if not files:
        files=[{**dict(r),'kind':'external'} for r in db.execute('''SELECT a.id,a.filename,LENGTH(a.data) bytes FROM external_attachments a
            JOIN external_inbound i ON a.inbound_id=i.id JOIN auto_reply_messages m ON m.account_id=i.account_id AND m.message_id=i.message_id
            WHERE m.id=? AND a.direction='received' ''',(reply_id,))]
    return {**result,'status':row['status'] if row else 'not_scanned','error':row['last_error'] if row else '',
        'files':files,'source_links':json.loads(row['urls_json']) if row else [],'next_retry_at':row['next_retry_at'] if row else None}


def inspect(app,db,reply_id,*,reader=None):
    """All slow work occurs outside write locks; visible partial failures are retained."""
    from .attachment_text import attachment_sources
    from .reply_details import message_kind
    row=db.execute('SELECT * FROM auto_reply_messages WHERE id=?',(reply_id,)).fetchone()
    if not row:raise ValueError('来信不存在')
    if message_kind(row)=='退信通知':
        body=row['question']
        if not body:
            cached=db.execute('SELECT body FROM reply_detail_cache WHERE reply_id=?',(reply_id,)).fetchone()
            body=cached['body'] if cached else ''
        if not body:
            account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone();db.commit()
            message=fetch_message(app,account,row['message_id'])
            from .auto_reply import _message_body
            body=_message_body(message,limit=200000)
        result={'sources':[],'warnings':[],'has_property_content':False,'note':'退信附件不作为新房源推广资料'}
        db.execute("UPDATE reply_resources SET source_body=?,status='done',last_error='',next_retry_at=NULL,result_json=?,updated_at=CURRENT_TIMESTAMP WHERE reply_id=?",(body,json.dumps(result,ensure_ascii=False),reply_id))
        from .bounces import record_bounce
        record_bounce(db,reply_id,row['account_id'],sender=row['sender'],subject=row['subject'],body=body,received_at=row['received_at'])
        db.commit();return result
    source=db.execute('SELECT * FROM reply_resources WHERE reply_id=?',(reply_id,)).fetchone()
    body=(source['source_body'] if source else '') or row['question']
    inbound=db.execute('SELECT * FROM external_inbound WHERE account_id=? AND message_id=?',(row['account_id'],row['message_id'])).fetchone()
    if inbound:body=body or inbound['body']
    warnings=[]
    if not body:
        account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone();db.commit()
        message=fetch_message(app,account,row['message_id'])
        from .auto_reply import _message_body
        body=_message_body(message,limit=200000);capture_message(db,reply_id,message,body);db.commit()
    source=db.execute('SELECT * FROM reply_resources WHERE reply_id=?',(reply_id,)).fetchone()
    urls=urls_in(body,json.loads(source['urls_json']) if source else [])
    files=list(db.execute('SELECT id,filename,content_type,data FROM reply_resource_files WHERE reply_id=?',(reply_id,)))
    if not files and inbound:files=list(db.execute("SELECT id,filename,content_type,data FROM external_attachments WHERE inbound_id=? AND direction='received'",(inbound['id'],)))
    db.commit()
    attachments=[{'index':r['id'],'filename':r['filename'],'content_type':r['content_type'],'data':bytes(r['data'])} for r in files if r['data'] and re.search(r'\.(?:pdf|docx?|xlsx?|txt)$',r['filename'],re.I)]
    sources,errors=attachment_sources({'attachment_contents':attachments},total_timeout=45,cache_db=db)
    hints=json.loads(source['result_json']).get('hinted_urls',[]) if source else []
    warnings.extend(errors);links=[];todo=[u for u in urls if property_link(u,hinted=u in hints)][:4];seen=set()
    while todo and len(seen)<6:
        url=todo.pop(0)
        if url in seen:continue
        seen.add(url)
        try:
            final,mime,data=(reader or fetch_public)(url)
            if mime=='application/pdf' or data.startswith(b'%PDF-'):
                filename=(urlsplit(final).path.rsplit('/',1)[-1] or 'linked-brochure.pdf')[:200]
                parsed,errors=attachment_sources({'attachment_contents':[{'index':0,'filename':filename if filename.lower().endswith('.pdf') else 'linked-brochure.pdf','content_type':'application/pdf','data':data}]},total_timeout=30,cache_db=db)
                warnings.extend(errors)
                for s in parsed:s.update(id='link-'+str(len(sources)),label=final);sources.append(s)
            elif mime in {'text/html','application/xhtml+xml','text/plain'}:
                parser=ListingHTML();parser.feed(data.decode('utf-8',errors='replace'))
                text=' '.join(''.join(parser.parts).split())[:24000]
                if re.search(r'(?is)<title[^>]*>[^<]*(?:sign in|log in|login|登录)',data.decode('utf-8',errors='replace')):raise ValueError('链接需要登录，未取得实际资料内容')
                if text:sources.append({'id':'link-'+str(len(sources)),'label':final,'text':text})
                for link in parser.links:
                    target=urljoin(final,link)
                    if (re.search(r'\.pdf(?:[?#]|$)',target,re.I) or link in parser.resource_links) and property_link(target,hinted=link in parser.resource_links) and target not in seen:todo.append(target)
            else:raise ValueError('链接不是可读取的PDF或网页')
            links.append({'url':url,'final_url':final,'status':'read'})
        except (OSError,ValueError,RuntimeError,http.client.HTTPException) as exc:
            links.append({'url':url,'status':'blocked' if isinstance(exc,ValueError) else 'failed','error':type(exc).__name__+': '+str(exc)[:200]})
            warnings.append('链接暂未读取：'+url+'；'+str(exc)[:150])
    meaningful=any(re.search(r'(?i)for lease|available (?:spaces|suites)|lease rate|\bsuite\s+[\w-]+|出租|可租',s['text']) for s in sources)
    result={'sources':sources,'warnings':list(dict.fromkeys(warnings)),'links':links,'hinted_urls':hints,'has_property_content':meaningful,
        'note':'附件与链接仅作房源线索，未经对方确认，不代表当前仍可租或已满足条件。'}
    status='partial' if any(link['status']=='failed' for link in links) else 'done'
    due=(datetime.now(timezone.utc)+timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S') if status=='partial' else None
    db.execute('''INSERT INTO reply_resources(reply_id,source_body,urls_json,status,result_json,next_retry_at) VALUES(?,?,?,?,?,?)
        ON CONFLICT(reply_id) DO UPDATE SET source_body=excluded.source_body,urls_json=excluded.urls_json,status=excluded.status,
        result_json=excluded.result_json,next_retry_at=excluded.next_retry_at,last_error='',updated_at=CURRENT_TIMESTAMP''',(reply_id,body,json.dumps(urls),status,json.dumps(result,ensure_ascii=False),due))
    db.commit();return result


def process_one(app):
    from .db import get_db,begin_write
    with app.context():
        db=get_db();begin_write(db)
        cutoff=(datetime.now(timezone.utc)-timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
        if db.execute("SELECT 1 FROM reply_resources WHERE status='processing' AND updated_at>?",(cutoff,)).fetchone():db.commit();return False
        row=db.execute("SELECT reply_id FROM reply_resources WHERE status='pending' OR (status='processing' AND updated_at<?) OR (status IN ('partial','failed') AND next_retry_at<=CURRENT_TIMESTAMP) ORDER BY reply_id LIMIT 1",(cutoff,)).fetchone()
        if not row:db.commit();return False
        ident=row['reply_id'];db.execute("UPDATE reply_resources SET status='processing',updated_at=CURRENT_TIMESTAMP WHERE reply_id=?",(ident,));db.commit()
        try:inspect(app,db,ident)
        except Exception as exc:
            db.rollback();due=(datetime.now(timezone.utc)+timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
            db.execute("UPDATE reply_resources SET status='failed',last_error=?,next_retry_at=?,updated_at=CURRENT_TIMESTAMP WHERE reply_id=?",(type(exc).__name__+': '+str(exc)[:300],due,ident));db.commit()
        return True
