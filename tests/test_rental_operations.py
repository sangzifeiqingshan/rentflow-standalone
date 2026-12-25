"""Contact-first dispatch, participant approval and scoped stop behavior."""
from datetime import datetime,timezone
from email.message import EmailMessage
from unittest.mock import Mock

from email_system.db import get_db
from email_system.knowledge import has_registered_email,replace_knowledge
from email_system.rental_contacts import save_contact,link_actor,suppress,suppression,inspect_unknown,approve_candidate,remember_cc
from email_system.rental_dispatch import schedule_openings,registered_opening
from test_rental_application import system


def test_broker_without_address_gets_one_stable_sender(system):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();replace_knowledge(db,[])
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('second','second@example.com','smtp.invalid',587,'starttls','test','unused')")
        save_contact(db,'broker@example.com','Broker','America/New_York')
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')");db.commit()
    now=datetime(2026,12,28,15,tzinfo=timezone.utc)
    assert schedule_openings(runtime,now)==1
    assert schedule_openings(runtime,now)==0
    with runtime.context():
        db=get_db();rows=db.execute("SELECT * FROM mail_jobs WHERE recipients='broker@example.com'").fetchall()
        assert len(rows)==1 and 'have or represent any suitable spaces' in rows[0]['body']
        assert rows[0]['account_pool']==0 and registered_opening(db,rows[0]['id'])
        assert db.execute("SELECT owner_account_id FROM rental_contacts WHERE email='broker@example.com'").fetchone()[0]==rows[0]['account_id']


def test_unknown_timezone_is_visible_as_blocked_not_silently_skipped(system):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();replace_knowledge(db,[]);save_contact(db,'broker@example.com')
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')");db.commit()
    assert schedule_openings(runtime)==0
    with runtime.context():
        task=get_db().execute("SELECT * FROM rental_tasks WHERE recipient='broker@example.com'").fetchone()
        assert task['status']=='blocked' and '时区' in task['note']


def prepare_participants(db):
    save_contact(db,'agent@example.com',timezone='America/New_York')
    db.execute("UPDATE auto_reply_threads SET peer='agent@example.com' WHERE thread_key='thread-1'")
    db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id) VALUES(1,'agent@example.com','Rental','Opening','2020-01-01 00:00:00','sent','<opening@example.com>')")
    db.execute("UPDATE auto_reply_threads SET thread_key='<opening@example.com>',expected_id='<opening@example.com>' WHERE thread_key='thread-1'")


def test_unknown_referenced_reply_is_retained_but_not_authorized_by_header_alone(system):
    with system.state.runtime.context():
        db=get_db();prepare_participants(db)
        mail=EmailMessage();mail['From']='assistant@example.com';mail['Subject']='Re: Rental'
        mail['In-Reply-To']='<opening@example.com>';mail['Message-ID']='<new-helper@example.com>';mail.set_content('I handle the lease for this office.')
        assert inspect_unknown(db,1,'assistant@example.com',mail,mail.as_bytes(),str(mail['Message-ID'])) is None
        assert not has_registered_email(db,'assistant@example.com')
        candidate=db.execute('SELECT * FROM rental_contact_candidates').fetchone()
        assert candidate['status']=='pending' and candidate['raw_message']
        approve_candidate(db,candidate['id']);db.commit()
        assert has_registered_email(db,'assistant@example.com')


def test_known_correspondent_cc_can_be_associated_and_stop_applies_to_family(system):
    with system.state.runtime.context():
        db=get_db();save_contact(db,'agent@example.com')
        thread={'peer':'agent@example.com','thread_key':'thread-1'}
        mail=EmailMessage();mail['Cc']='Helper <helper@example.com>, us@example.com'
        remember_cc(db,1,thread,'agent@example.com',mail)
        assert has_registered_email(db,'helper@example.com')
        assert not db.execute("SELECT 1 FROM rental_contact_links WHERE alias='us@example.com'").fetchone()
        suppress(db,'contact','agent@example.com','Please stop all contact')
        assert suppression(db,'helper@example.com')


def test_office_stop_does_not_suppress_other_offices(system):
    with system.state.runtime.context():
        db=get_db();suppress(db,'office','office-A','This office is unavailable')
        assert suppression(db,'agent@example.com','root','office-A')
        assert not suppression(db,'agent@example.com','root','office-B')


def test_queued_mail_is_cancelled_before_smtp_after_stop(system,monkeypatch):
    from email_system import worker
    send=Mock();monkeypatch.setattr(worker,'send_job',send)
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com');suppress(db,'contact','agent@example.com','Stop contact')
        job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_required) VALUES(1,'agent@example.com','Rental','Hello','2020-01-01 00:00:00',0) RETURNING id").fetchone()[0];db.commit()
    assert worker.process_one(runtime)
    with runtime.context():assert get_db().execute('SELECT status FROM mail_jobs WHERE id=?',(job,)).fetchone()[0]=='cancelled'
    send.assert_not_called()
