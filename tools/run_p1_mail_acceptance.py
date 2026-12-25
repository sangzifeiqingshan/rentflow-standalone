"""Exercise real local SMTP/IMAP bytes with temporary data and synthetic identities."""
import hashlib
import imaplib
import json
import socket
import sys
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def protected():
    paths=[p for p in ROOT.glob('.env*') if p.name!='.env.example']
    paths += [p for p in (ROOT/'instance').rglob('*') if p.is_file()]
    return {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def main():
    from tools.mail_loopback import servers
    before=protected();allowed_ports=set();blocked=[];checks=[]
    def guard(event,args):
        if event=='socket.connect' and args[0].family in (socket.AF_INET,socket.AF_INET6):
            if args[1][0]!='127.0.0.1' or args[1][1] not in allowed_ports:
                blocked.append(event);raise RuntimeError('Only this run\'s loopback mail peers are permitted')
        if event in {'socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr'} and args[0]!='127.0.0.1':
            blocked.append(event);raise RuntimeError('External hostname resolution is forbidden')
    sys.addaudithook(guard)
    from asgi import create_app
    from email_system import auto_reply,mailer,worker
    from email_system.db import get_db
    from email_system.knowledge import replace_knowledge
    from email_system.security import encrypt_secret
    with servers() as (state,smtp_port,imap_port):
        allowed_ports.update({smtp_port,imap_port})
        app=create_app({'TESTING':True,'DATABASE_URL':'','RENTAL_WORKFLOW':'application','AUTO_REPLY_ENABLED':True,
            'LLM_API_KEY':'synthetic-model-stub','LLM_RETRIES':0,'START_WORKER':False,'QUEUE_BACKEND':'celery',
            'MAIL_TEST_MODE':True,'MAIL_TEST_ALLOWLIST':['ours@example.test','peer@example.test','assistant@example.test'],
            'SMTP_REUSE_SECONDS':0,'MAIL_WORK_HOURS_ENABLED':False,'MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS':0,
            'MAIL_RECIPIENT_INTERVAL_MIN_SECONDS':0,'MAIL_RECIPIENT_INTERVAL_MAX_SECONDS':0,'MAIL_STYLE_VARIATION':False,
            'MAIL_AI_STYLE_GUARD':False,'FEISHU_WEBHOOK_URL':'','IMAP_HOST':'127.0.0.1'})
        runtime=app.state.runtime
        with runtime.context():
            db=get_db();encrypted=encrypt_secret('local-only')
            db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('Local test','ours@example.test','127.0.0.1',?,'none','ours@example.test',?)",(smtp_port,encrypted))
            db.commit()
            replace_knowledge(db,[{'address':'Synthetic independent office','emails':['peer@example.test']}])
            db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state) VALUES(1,'<opening@example.test>','peer@example.test','<opening@example.test>','waiting_customer')")
            db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id) VALUES(1,'peer@example.test','Synthetic rental enquiry','Opening','2020-01-01','sent','<opening@example.test>')")
            db.commit();ours=dict(db.execute('SELECT * FROM mail_accounts').fetchone())
            peer={**ours,'email_address':'peer@example.test','username':'peer@example.test'}
            def job(recipient='peer@example.test'):
                return {'recipients':recipient,'cc':'','bcc':'','subject':'Synthetic integration','body':'Local test only','is_html':False}
            def incoming(ident,sender='peer@example.test',attachment=False):
                mail=EmailMessage();mail['From']=sender;mail['To']='ours@example.test';mail['Subject']='Re: Synthetic rental enquiry'
                mail['Message-ID']=ident;mail['In-Reply-To']='<opening@example.test>';mail['References']='<opening@example.test>'
                if sender=='peer@example.test':mail['Cc']='assistant@example.test'
                mail.set_content('What city are you looking in?')
                if attachment:mail.add_attachment(b'local synthetic document',maintype='application',subtype='pdf',filename='synthetic.pdf')
                return mail
            def send_peer(mail):
                account={**peer,'email_address':str(mail['From']),'username':str(mail['From'])}
                # The synthetic correspondent is a human mail client, without
                # the Auto-Submitted header intentionally used by our agent.
                client=mailer.connect(account)
                try:client.send_message(mail,from_addr=account['email_address'],to_addrs=['ours@example.test'])
                finally:client.quit()
            def extract(messages):
                text=json.loads(next(m['content'] for m in reversed(messages) if m['role']=='user'))['sources']['current']
                return {'intent':'business','updates':[],'questions':['What city are you looking in?'] if 'What city are you looking in?' in text else []}
            with patch('socket.getfqdn',side_effect=AssertionError('Mail must not depend on machine DNS')),patch.object(auto_reply,'open_imap_connection',side_effect=lambda *_args,**_kw:imaplib.IMAP4('127.0.0.1',imap_port)),patch('email_system.rental_application.OpenAICompatibleClient.complete',side_effect=extract):
                original=incoming('<first@example.test>',attachment=True);send_peer(original)
                assert auto_reply.poll_account(runtime,ours)==1
                answer=BytesParser(policy=policy.default).parsebytes(state.boxes['peer@example.test'][-1])
                assert str(answer['In-Reply-To'])=='<first@example.test>' and '<opening@example.test>' in answer['References']
                assert 'not confirmed a preferred city' in answer.get_body(preferencelist=('plain',)).get_content()
                assert bytes(db.execute('SELECT data FROM external_attachments').fetchone()[0])==b'local synthetic document'
                checks.extend(['smtp_to_imap_to_production_reply','actual_wire_thread_headers','attachment_bytes_preserved'])
                count=len(state.boxes['peer@example.test']);assert auto_reply.poll_account(runtime,ours)==0
                send_peer(original);auto_reply.poll_account(runtime,ours)
                assert len(state.boxes['peer@example.test'])==count;checks.append('duplicate_message_id_no_second_reply')
                send_peer(incoming('<assistant@example.test>','assistant@example.test'));auto_reply.poll_account(runtime,ours)
                assert len(state.boxes['assistant@example.test'])>=1,[dict(r) for r in db.execute('SELECT message_id,status,error_message FROM auto_reply_messages')]
                assert db.execute("SELECT thread_key FROM auto_reply_messages WHERE message_id='<assistant@example.test>'").fetchone()[0]=='<opening@example.test>'
                checks.append('cc_assistant_keeps_original_thread')
                outsider=incoming('<outsider@example.test>','outsider@example.test')
                state.deliver(['ours@example.test'],outsider.as_bytes());auto_reply.poll_account(runtime,ours)
                assert not db.execute("SELECT 1 FROM external_inbound WHERE message_id='<outsider@example.test>'").fetchone()
                checks.append('inbound_whitelist_blocks_outsider')
                for failure,expected in [('rcpt550',mailer.PermanentDeliveryError),('data451',RuntimeError)]:
                    state.fail_next=failure
                    try:mailer.send_job(ours,job())
                    except expected:pass
                    else:raise AssertionError('SMTP failure was not classified')
                    checks.append(failure)
                state.fail_next='';mailer.send_job(ours,job());checks.append('transient_failure_can_recover')
                created=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,external_thread_key,external_case_id) VALUES(1,'peer@example.test','Re: Synthetic rental enquiry','One-time test','2020-01-01','queued','<opening@example.test>','rentflow:local-uncertain') RETURNING id").fetchone()[0];db.commit()
                db.execute("INSERT INTO rental_tasks(task_key,root_key,kind,status,job_id,recipient,account_id,thread_key,due_at) VALUES('wire-uncertain','mail:1:<opening@example.test>','no_reply','queued',?,'peer@example.test',1,'<opening@example.test>','2020-01-01')",(created,));db.commit()
                state.fail_next='drop_after_data';before_uncertain=len(state.boxes['peer@example.test'])
                assert worker.process_one(runtime)
                persisted=db.execute('SELECT status,error_message FROM mail_jobs WHERE id=?',(created,)).fetchone()
                assert persisted['status']=='failed' and '投递结果待确认' in persisted['error_message'],dict(persisted)
                assert len(state.boxes['peer@example.test'])==before_uncertain+1
                assert not worker.process_one(runtime);assert len(state.boxes['peer@example.test'])==before_uncertain+1
                from email_system.rental_workflow import tick
                tick(runtime)
                assert db.execute("SELECT status FROM rental_tasks WHERE task_key='wire-uncertain'").fetchone()[0]=='uncertain'
                checks.append('uncertain_delivery_no_automatic_resend')
                assert state.readonly;checks.append('imap_readonly_no_seen_or_delete')
    result={'stage':'P1_local_wire_acceptance','passed':len(checks),'checks':checks,'external_connections':0,
            'blocked_external_attempts':len(blocked),'real_provider_tls_auth_deliverability':'not_evaluated_by_loopback_suite',
            'model':'synthetic_stub_not_accuracy_evaluation','existing_instances_unchanged':before==protected()}
    assert not blocked and result['existing_instances_unchanged']
    output=ROOT/'artifacts/p1-testing';output.mkdir(parents=True,exist_ok=True)
    (output/'mail-protocol.json').write_text(json.dumps(result,indent=2),encoding='utf-8');print(json.dumps(result))


if __name__=='__main__':main()
