"""Opt-in, seven-message closed self-mailbox acceptance. Never runs a scheduler.

Passwords are read in memory from the authorized workbook and only encrypted in
the isolated test instance. Reports and synthetic mail stay under artifacts/.
"""
import argparse
import hashlib
import imaplib
import json
import re
import ssl
import sys
import time
import uuid
from datetime import datetime,timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--workbook',type=Path,required=True)
    parser.add_argument('--host',required=True,help='Verified SMTP/IMAP server hostname; TLS certificate checks stay enabled')
    parser.add_argument('--smtp-port',type=int,choices=(25,465,587),default=587)
    parser.add_argument('--send',action='store_true',help='Explicitly send up to seven messages within the three selected accounts')
    args=parser.parse_args()
    from openpyxl import load_workbook
    book=load_workbook(args.workbook,read_only=True,data_only=True,keep_links=False)
    try:
        iterator=book.worksheets[0].iter_rows(values_only=True);header=next(iterator)
        email_column=header.index('邮箱地址');password_column=header.index('密码')
        selected=[next(iterator) for _ in range(3)]
        identities=[(str(row[email_column]).strip().lower(),str(row[password_column] or '')) for row in selected]
    finally:book.close()
    if len({email for email,_ in identities})!=3 or any(not password or not re.fullmatch(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+',email) for email,password in identities):
        raise ValueError('Select three distinct valid mailbox accounts with nonempty passwords')
    source_digest=hashlib.sha256(args.workbook.read_bytes()).hexdigest()
    historical=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3'
    historical_digest=hashlib.sha256(historical.read_bytes()).hexdigest() if historical.exists() else None
    run_id=uuid.uuid4().hex[:16];directory=ROOT/'artifacts/p1-testing'/('live-'+run_id);directory.mkdir(parents=True)
    report={'run_id':run_id,'stage':'P1_self_mailbox_live_transport','created_at':datetime.now(timezone.utc).isoformat(),
        'selected_workbook_rows':[2,3,4],'host':args.host,'smtp_port':args.smtp_port,'source_sha256':source_digest,'checks':[],
        'submissions':[],'maximum_messages':7,'model':'deterministic_test_stub; no model accuracy claim',
        'historical_archive_unchanged':True,'source_unchanged':True,'status':'preparing'}
    def checkpoint():
        (directory/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    def passed(name):
        report['checks'].append(name);checkpoint();print(json.dumps({'passed':name}),flush=True)
    def reserve(role,purpose):
        if not args.send:raise RuntimeError('Sending requires --send and user-authorized self-owned accounts')
        if len(report['submissions'])>=7:raise RuntimeError('Seven-message limit reached')
        entry={'role':role,'purpose':purpose,'state':'submission_started'}
        report['submissions'].append(entry);checkpoint();return entry
    checkpoint()
    from asgi import create_app
    from email_system import auto_reply,mailer
    from email_system.db import get_db
    from email_system.knowledge import replace_knowledge
    from email_system.security import encrypt_secret,decrypt_secret
    whitelist=[email for email,_ in identities]
    app=create_app({'TESTING':True,'DATABASE':str(directory/'isolated.sqlite3'),'DATABASE_URL':'','DATABASE_REMOTE_ENABLED':False,
        'RENTAL_WORKFLOW':'application','AUTO_REPLY_ENABLED':True,'AUTO_REPLY_ALL_REGISTERED':True,'LLM_API_KEY':'test-stub-only',
        'LLM_RETRIES':0,'FEISHU_WEBHOOK_URL':'','RENTAL_FOLLOWUP_ENABLED':False,'SMTP_REUSE_SECONDS':0,
        'MAIL_TEST_MODE':True,'MAIL_TEST_ALLOWLIST':whitelist,'IMAP_HOST':args.host,'IMAP_SECURITY':'ssl','IMAP_PORT':993,
        'MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS':0,'MAIL_RECIPIENT_INTERVAL_MIN_SECONDS':0,'MAIL_RECIPIENT_INTERVAL_MAX_SECONDS':0,
        'MAIL_WORK_HOURS_ENABLED':False,'MAIL_STYLE_VARIATION':False,'MAIL_AI_STYLE_GUARD':False})
    runtime=app.state.runtime
    try:
        with runtime.context():
            db=get_db();accounts=[]
            for email,password in identities:
                accounts.append({'email_address':email,'display_name':'RentFlow P1 self-test','smtp_host':args.host,'smtp_port':args.smtp_port,
                    'security':'ssl' if args.smtp_port==465 else 'starttls','username':email,'encrypted_password':encrypt_secret(password)})
            ours,peer,assistant=accounts
            for index,account in enumerate(accounts):
                client=imaplib.IMAP4_SSL(args.host,993,ssl_context=ssl.create_default_context(),timeout=25)
                try:
                    client.login(account['username'],decrypt_secret(account['encrypted_password']));assert client.select('INBOX',readonly=True)[0]=='OK'
                    assert client.sock.version() in {'TLSv1.2','TLSv1.3'}
                finally:client.logout()
                smtp=mailer.connect(account,timeout=25)
                try:assert smtp.sock.version() in {'TLSv1.2','TLSv1.3'}
                finally:smtp.quit()
                passed('account_'+str(index+1)+'_tls_imap_smtp_auth')
            if not args.send:
                report['status']='auth_checked_no_sends';return
            domain=ours['email_address'].split('@')[1];topic='[RentFlow P1 TEST '+run_id+'] Closed mailbox test'
            root='<rf-p1-'+run_id+'-opening@'+domain+'>'
            db.execute('INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,?,?,?,?,?)',
                ('P1 isolated self-test',ours['email_address'],args.host,args.smtp_port,ours['security'],ours['username'],ours['encrypted_password']))
            db.commit();ours=dict(db.execute('SELECT * FROM mail_accounts').fetchone())
            replace_knowledge(db,[{'address':'','emails':[peer['email_address']]}])
            original_send=mailer.send_job
            def guarded_send(account,job):
                entry=reserve('agent','opening' if not job.get('reply_to_id') else 'automatic_reply')
                try:original_send(account,job)
                except mailer.DeliveryUncertain:
                    entry['state']='uncertain_do_not_resend';checkpoint();raise
                else:entry['state']='smtp_accepted';checkpoint()
            def receive(account,expected_id,timeout=90):
                until=time.monotonic()+timeout
                while time.monotonic()<until:
                    client=imaplib.IMAP4_SSL(args.host,993,ssl_context=ssl.create_default_context(),timeout=20)
                    try:
                        client.login(account['username'],decrypt_secret(account['encrypted_password']));assert client.select('INBOX',readonly=True)[0]=='OK'
                        status,found=client.uid('SEARCH',None,'HEADER','Message-ID','"'+expected_id+'"')
                        if status=='OK' and found[0]:
                            uid=found[0].split()[-1];status,data=client.uid('FETCH',uid,'(BODY.PEEK[])')
                            raw=next(item[1] for item in data if isinstance(item,tuple))
                            return BytesParser(policy=policy.default).parsebytes(raw)
                    finally:client.logout()
                    time.sleep(2)
                raise TimeoutError('Expected test message not found; no message will be resent automatically')
            def peer_send(account,key,body,cc=False,attachment=False):
                message=EmailMessage();message['From']=account['email_address'];message['To']=ours['email_address']
                message['Subject']='Re: '+topic;message['Message-ID']='<rf-p1-'+run_id+'-'+key+'@'+domain+'>'
                message['In-Reply-To']=root;message['References']=root
                if cc:message['Cc']=assistant['email_address']
                message.set_content('Closed self-mailbox integration test. No real rental enquiry, booking or payment.\n\n'+body)
                if attachment:message.add_attachment(b'RentFlow P1 synthetic attachment. No real company data.',maintype='text',subtype='plain',filename='rentflow-p1-test.txt')
                targets=[ours['email_address'],*([assistant['email_address']] if cc else [])]
                from email_system.mail_test_policy import permits
                assert permits(runtime.config,account['email_address'],targets)
                smtp=mailer.connect(account,timeout=25);entry=reserve('peer',key)
                try:
                    refused=smtp.send_message(message,from_addr=account['email_address'],to_addrs=targets)
                    if refused:raise RuntimeError('Partial recipient refusal; do not resend')
                    entry['state']='smtp_accepted';checkpoint()
                except Exception:
                    entry['state']='uncertain_do_not_resend';checkpoint();raise
                finally:
                    try:smtp.quit()
                    except Exception:smtp.close()
                return str(message['Message-ID'])
            def extract(messages):
                data=json.loads(next(m['content'] for m in reversed(messages) if m['role']=='user'))
                question='Which city are you looking in?'
                return {'intent':'business','updates':[],'questions':[question] if question in data['sources']['current'] else []}
            original_handle=auto_reply._handle_message
            def handle_only_this_run(app,account,raw,message_id):
                message=BytesParser(policy=policy.default).parsebytes(raw)
                if run_id not in str(message.get('Subject','')):return 0
                return original_handle(app,account,raw,message_id)
            with patch.object(auto_reply,'send_job',side_effect=guarded_send),patch.object(auto_reply,'_handle_message',side_effect=handle_only_this_run),patch('email_system.rental_application.OpenAICompatibleClient.complete',side_effect=extract):
                guarded_send(ours,{'recipients':peer['email_address'],'cc':'','bcc':'','subject':topic,'body':'Closed self-mailbox integration test only. No real rental enquiry or company data.','is_html':False,'outbound_id':root})
                receive(peer,root);passed('opening_received_in_peer_inbox')
                db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(1,?,?,?,'waiting_customer')",(root,peer['email_address'],root))
                db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,status,scheduled_at,sent_at,outbound_id) VALUES(1,?,?,?,'sent',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,?)",(peer['email_address'],topic,'Synthetic test opening',root));db.commit()
                first=peer_send(peer,'reply-1','Which city are you looking in?',cc=True,attachment=True)
                receive(ours,first);auto_reply.poll_account(runtime,ours)
                result=db.execute('SELECT * FROM auto_reply_messages WHERE message_id=?',(first,)).fetchone()
                if result['status']!='replied':raise RuntimeError('Agent did not submit the first reply; see isolated records')
                reply=receive(peer,result['outbound_id'])
                assert str(reply['In-Reply-To'])==first and root in reply['References']
                assert 'not confirmed a preferred city' in reply.get_body(preferencelist=('plain',)).get_content()
                stored=db.execute('SELECT a.data FROM external_attachments a JOIN external_inbound i ON i.id=a.inbound_id WHERE i.message_id=?',(first,)).fetchone()
                assert bytes(stored[0])==b'RentFlow P1 synthetic attachment. No real company data.'
                passed('real_reply_thread_and_attachment_bytes')
                # Reuse the exact Message-ID to exercise the server/UID dedup path.
                peer_send(peer,'reply-1','Which city are you looking in?',cc=True,attachment=True)
                time.sleep(2);before_replies=sum(i['purpose']=='automatic_reply' for i in report['submissions'])
                auto_reply.poll_account(runtime,ours)
                assert sum(i['purpose']=='automatic_reply' for i in report['submissions'])==before_replies
                assert db.execute('SELECT COUNT(*) FROM auto_reply_messages WHERE message_id=?',(first,)).fetchone()[0]==1
                passed('real_duplicate_no_second_reply')
                next_id=peer_send(assistant,'assistant','Which city are you looking in?')
                receive(ours,next_id);auto_reply.poll_account(runtime,ours)
                next_reply=db.execute('SELECT * FROM auto_reply_messages WHERE message_id=?',(next_id,)).fetchone()
                if not next_reply or next_reply['status']!='replied':raise RuntimeError('Associated test participant did not receive a reply')
                assert next_reply['thread_key']==root;receive(assistant,next_reply['outbound_id']);passed('real_cc_participant_same_conversation')
                call_id=peer_send(peer,'phone-handoff','Please call me to discuss this synthetic test. No real call is requested.')
                receive(ours,call_id);auto_reply.poll_account(runtime,ours)
                assert db.execute('SELECT status FROM auto_reply_messages WHERE message_id=?',(call_id,)).fetchone()[0]=='handoff'
                assert db.execute("SELECT 1 FROM rental_tasks WHERE kind='contact_review'").fetchone()
                assert sum(i['purpose']=='automatic_reply' for i in report['submissions'])==2
                passed('real_phone_request_handoff_no_reply_or_call')
            report['status']='passed'
    except Exception as exc:
        report['status']='failed_or_incomplete';report['error_type']=type(exc).__name__
        print(json.dumps({'status':report['status'],'error_type':type(exc).__name__}),flush=True)
        raise
    finally:
        report['source_unchanged']=hashlib.sha256(args.workbook.read_bytes()).hexdigest()==source_digest
        report['historical_archive_unchanged']=(hashlib.sha256(historical.read_bytes()).hexdigest()==historical_digest) if historical_digest else True
        checkpoint()
        print(json.dumps({'status':report['status'],'checks':len(report['checks']),'smtp_submissions':len(report['submissions']),
            'source_unchanged':report['source_unchanged'],'historical_archive_unchanged':report['historical_archive_unchanged']}),flush=True)


if __name__=='__main__':main()
