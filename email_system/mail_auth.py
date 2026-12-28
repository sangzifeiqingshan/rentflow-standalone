"""Use only the receiving MTA's sanitized authentication result for disclosure."""
import re
from email.utils import parseaddr


class SenderAuthenticationPending(RuntimeError):
    pass


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS inbound_sender_auth (
        inbound_id INTEGER PRIMARY KEY,status TEXT NOT NULL,authserv_id TEXT NOT NULL,
        from_domain TEXT NOT NULL,reason TEXT NOT NULL)''')


def assess(config,message):
    domain=parseaddr(message.get('From',''))[1].lower().rsplit('@',1)[-1]
    trusted={v.strip().lower() for v in config.get('MAIL_TRUSTED_AUTH_SERVERS','').split(',') if v.strip()}
    if not config.get('MAIL_AUTH_HEADER_SANITIZED') or not trusted:
        return 'unknown','','收件服务器尚未声明认证头清理与可信来源',domain
    # The MTA MUST remove externally supplied Authentication-Results and add
    # its own first result. Later/duplicate headers cannot upgrade this verdict.
    headers=message.get_all('Authentication-Results',[])
    if not headers:return 'unknown','','缺少可信认证结果',domain
    header=' '.join(str(headers[0]).split());server=header.split(';',1)[0].strip().lower()
    if server not in trusted:return 'unknown',server,'首个认证结果来源不受信任',domain
    checks=re.findall(r'\bdmarc\s*=\s*(pass|fail|none|temperror|permerror)\b([^;]*)',header,re.I)
    aligned=any(status.lower()=='pass' and re.search(r'\bheader\.from\s*=\s*'+re.escape(domain)+r'(?=\s|;|$)',part,re.I) for status,part in checks)
    return ('verified' if aligned else 'unverified'),server,('可信MTA确认From域通过DMARC' if aligned else 'From域未获得可信DMARC通过结果'),domain


def record(db,inbound_id,message):
    from .runtime import current_runtime
    status,server,reason,domain=assess(current_runtime.config,message)
    db.execute('INSERT INTO inbound_sender_auth(inbound_id,status,authserv_id,from_domain,reason) VALUES(?,?,?,?,?) ON CONFLICT(inbound_id) DO NOTHING',
               (inbound_id,status,server,domain,reason))


def require_verified(app,db,account_id,thread_key,message_key):
    from .local_simulation import active
    if active(app):return
    # Demo is physically isolated from external SMTP and can only capture
    # synthetic messages. Production cannot opt out with missing configuration.
    row=db.execute('''SELECT a.status FROM external_inbound i LEFT JOIN inbound_sender_auth a ON a.inbound_id=i.id
        WHERE i.account_id=? AND i.thread_key=? AND (i.message_id=? OR i.id=?)''',(account_id,thread_key,str(message_key),int(message_key) if str(message_key).isdigit() else -1)).fetchone()
    if not row or row['status']!='verified':
        raise SenderAuthenticationPending('敏感公司资料等待可信收件认证，系统保留任务并在30分钟后复核；请配置MTA认证头清理与可信服务器')
