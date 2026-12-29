"""One authorized QQ thread through real SMTP, IMAP and the reply agent.

Independent persistent database, strict two-address envelope allowlist, one
initial mail and at most one automatic reply. Never retries an unknown send.
"""
import email
import argparse
from email.utils import make_msgid
import imaplib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import time
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recipient',required=True,help='Explicitly authorized test recipient')
    args=parser.parse_args()
    from email_system.rental_contacts import normalize
    recipient=normalize(args.recipient)
    from tools.prepare_live_instance import read_env
    values=read_env(ROOT/'instance/production/runtime.env')
    os.environ.update(values)
    os.environ['MAILPILOT_INSTANCE_PATH']=str(ROOT/'instance/production/runtime')
    os.environ['DATABASE_URL']=values['DATABASE_URL'].replace('@postgres:5432/','@127.0.0.1:15440/')
    from email_system import create_app
    from email_system.db import get_db
    from email_system.security import decrypt_secret
    from email_system.rental_contacts import save_contact
    from email_system.mailer import send_job,DeliveryUncertain
    from email_system.auto_reply import _handle_message
    from email_system.rentflow_agent.service import opening_for_mail
    source=create_app({'START_WORKER':False})
    with source.context():
        account=dict(get_db().execute('SELECT * FROM mail_accounts ORDER BY id LIMIT 1').fetchone())
        password=decrypt_secret(account['encrypted_password'])
    run=secrets.token_hex(6);directory=ROOT/'artifacts/live-mail-tests'/('launch-'+run)
    directory.mkdir(parents=True)
    os.environ['MAILPILOT_INSTANCE_PATH']=str(directory)
    config={**source.config,'DATABASE_URL':'','DATABASE':str(directory/'mailhub.sqlite3'),
            'START_WORKER':False,'QUEUE_BACKEND':'thread','RENTAL_OPERATING_MODE':'live',
            'AUTO_REPLY_ENABLED':True,'RENTAL_PROGRESSIVE_DISCOVERY':True,
            'RENTAL_FOLLOWUP_ENABLED':False,'MAIL_TEST_MODE':True,
            'MAIL_TEST_ALLOWLIST':[recipient,account['email_address']],
            'MAIL_WORK_HOURS_ENABLED':False,'MAIL_RECIPIENT_INTERVAL_MIN_SECONDS':0,
            'MAIL_RECIPIENT_INTERVAL_MAX_SECONDS':0,'MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS':0,
            'FEISHU_WEBHOOK_URL':'','LANDLORD_TEST_DATABASE':str(directory/'history.sqlite3'),
            'RENTAL_TRIAL_DATABASE':str(directory/'trial.sqlite3'),'SECRET_KEY':secrets.token_hex(32)}
    app=create_app(config)
    report={'run':run,'recipient':recipient,'sender':account['email_address'],'status':'preparing','model':app.config['LLM_MODEL'],
            'isolated_database':str(directory/'mailhub.sqlite3'),'max_outgoing':2,'emails_sent':0}
    def save():
        (directory/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({k:v for k,v in report.items()if k!='reply_body'},ensure_ascii=False),flush=True)
    save()
    try:
        with app.context():
            db=get_db()
            columns=('label','email_address','display_name','smtp_host','smtp_port','security','imap_host','imap_port','imap_security','username','encrypted_password')
            account['id']=db.execute('INSERT INTO mail_accounts('+','.join(columns)+') VALUES('+','.join('?'for _ in columns)+') RETURNING id',[account[k]for k in columns]).fetchone()['id']
            save_contact(db,recipient,'Authorized self-test',owner_account_id=account['id'],source='authorized_selftest')
            db.execute("INSERT INTO settings(key,value) VALUES('auto_reply_enabled','1')")
            snapshot=json.dumps({'email':recipient,'records':[{'address':'','agent_name':''}],'contact_only':True})
            subject,body=opening_for_mail(snapshot)
            subject='[RentFlow self-test '+run+'] '+subject
            body+='\n\nThis is an authorized live system test. Please reply to this email in English, for example: "Yes, I have an office available. Please tell me your budget."'
            mid=make_msgid(domain=account['email_address'].split('@')[1])
            now=datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            ident=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,started_at,attempts,outbound_id,knowledge_snapshot,delivery_stage) VALUES(?,?,?,?,?,'sending',?,1,?,?,'prepared') RETURNING id",(account['id'],recipient,subject,body,now,now,mid,snapshot)).fetchone()['id']
            db.commit();job=dict(db.execute('SELECT * FROM mail_jobs WHERE id=?',(ident,)).fetchone());db.commit()
            report.update(outbound_id=mid,status='submitting');save()
            send_job(account,job)
            db.execute("UPDATE mail_jobs SET status='sent',delivery_stage='accepted',sent_at=CURRENT_TIMESTAMP WHERE id=?",(ident,))
            db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(?,?,?,?,'waiting_customer')",(account['id'],mid,recipient,mid))
            db.commit()
        report.update(status='waiting_reply',emails_sent=1);save()
        deadline=time.monotonic()+3600
        while time.monotonic()<deadline:
            client=None
            try:
                client=imaplib.IMAP4_SSL(account['imap_host'],account['imap_port'],timeout=15,ssl_context=ssl.create_default_context())
                client.login(account['username'],password);client.select('INBOX',readonly=True)
                status,data=client.uid('search',None,'FROM','"'+recipient+'"')
                ids=data[0].split()[-20:] if status=='OK' and data and data[0]else[]
                found=None
                for uid in reversed(ids):
                    status,parts=client.uid('fetch',uid,'(BODY.PEEK[HEADER.FIELDS (FROM MESSAGE-ID IN-REPLY-TO REFERENCES)] RFC822.SIZE)')
                    if status!='OK':continue
                    headers=b''.join(p[1]for p in parts if isinstance(p,tuple))
                    msg=email.message_from_bytes(headers)
                    refs=str(msg.get('In-Reply-To',''))+' '+str(msg.get('References',''))
                    if mid not in refs:continue
                    size=re.search(rb'RFC822.SIZE (\d+)',b' '.join(p[0]for p in parts if isinstance(p,tuple)))
                    if not size or int(size[1])>app.config['MAIL_MAX_RAW_BYTES']:raise RuntimeError('Self-test reply exceeds size bound')
                    status,parts=client.uid('fetch',uid,'(BODY.PEEK[])')
                    if status=='OK':found=b''.join(p[1]for p in parts if isinstance(p,tuple))
                    break
                if found:
                    incoming=email.message_from_bytes(found);incoming_id=str(incoming.get('Message-ID',''))
                    (directory/'inbound.eml').write_bytes(found)
                    with app.context():
                        _handle_message(app,account,found,incoming_id)
                        db=get_db();row=db.execute('SELECT status,reply_body,outbound_id,error_message FROM auto_reply_messages WHERE message_id=?',(incoming_id,)).fetchone()
                        if row:report.update(reply_status=row['status'],reply_body=row['reply_body'],reply_outbound_id=row['outbound_id'],error=row['error_message'])
                    report.update(status='completed'if report.get('reply_status')=='replied'else'agent_reply_pending',emails_sent=2 if report.get('reply_status')=='replied'else 1)
                    save();return
            except Exception as exc:
                report['last_poll_error']=type(exc).__name__;save()
            finally:
                if client:
                    try:client.logout()
                    except Exception:pass
            time.sleep(15)
        report.update(status='reply_wait_expired');save()
    except Exception as exc:
        report.update(status='submission_unknown'if isinstance(exc,DeliveryUncertain)else'failed',error_type=type(exc).__name__);save()
        raise


if __name__=='__main__':main()
