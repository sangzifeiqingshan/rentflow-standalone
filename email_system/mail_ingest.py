"""Bounded recovery of replies belonging to existing outbound conversations."""
import re


def linked_recovery(db,account_id,message):
    from .external_mail import MESSAGE_ID_PATTERN
    from email.utils import parseaddr
    peer=parseaddr(message.get('From',''))[1].lower()
    refs=MESSAGE_ID_PATTERN.findall(str(message.get('In-Reply-To',''))+' '+str(message.get('References','')))[-20:]
    for ref in refs:
        if db.execute("SELECT 1 FROM auto_reply_threads WHERE account_id=? AND peer=? AND (thread_key=? OR expected_id=?)",(account_id,peer,ref,ref)).fetchone():return True
        if db.execute("SELECT 1 FROM auto_reply_messages WHERE account_id=? AND sender=? AND outbound_id=? AND status='replied'",(account_id,peer,ref)).fetchone():return True
        if db.execute("SELECT 1 FROM mail_jobs WHERE account_id=? AND LOWER(recipients)=? AND outbound_id=? AND status='sent'",(account_id,peer,ref)).fetchone():return True
    return False


def check_shape(message,max_parts=200,max_depth=20):
    """Reject excessive MIME depth/count before business decoding and archiving."""
    pending=[(message,0)];count=0
    while pending:
        part,depth=pending.pop();count+=1
        if count>max_parts or depth>max_depth:raise ValueError('邮件MIME结构超过解析上限')
        if part.is_multipart():pending.extend((child,depth+1) for child in part.get_payload())
