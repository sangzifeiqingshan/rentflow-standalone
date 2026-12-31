"""Counts, literal search, message-level drilldowns and production separation."""
import pytest
from email_system import create_app
from email_system.db import get_db
from email_system.overview import cards, details, directory


@pytest.fixture
def overview_db():
    app=create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,'RENTAL_WORKFLOW':'application'})
    with app.context():
        db=get_db()
        db.execute('DELETE FROM knowledge_emails');db.execute('DELETE FROM knowledge_records')
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','sender@sender.test','smtp.invalid',587,'starttls','test','unused')")
        account=db.execute('SELECT id FROM mail_accounts').fetchone()['id']
        for email,active in [('pending@broker.test',1),('sent_one@broker.test',1),('stopped@broker.test',1),('hold@broker.test',0),('alias@broker.test',1)]:
            db.execute('INSERT INTO rental_contacts(email,active) VALUES(?,?)',(email,active))
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','stopped@broker.test','stop')")
        db.execute("INSERT INTO rental_contact_links(alias,canonical,source) VALUES('alias@broker.test','stopped@broker.test','operator')")
        for status,to in [('sent','Person <sent_one@broker.test>, SENT_ONE@broker.test'),('sent','sent_one@broker.test'),('failed','failed@broker.test'),('queued','pending@broker.test')]:
            db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status) VALUES(?,?,'subject','body','2026-12-29 00:00:00',?)",(account,to,status))
        for i in range(61):
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,status) VALUES(?,?,?,'replied')",(account,str(i),f'contact{i}@broker.test'))
        db.commit()
        yield db


def test_six_cards_match_exact_drilldowns_and_empty_values(overview_db):
    db=overview_db
    metrics={r['key']:r['count'] for r in cards(db)}
    assert metrics=={'pending':1,'contacted':1,'records':4,'sent':2,'failed':1,'replies':61}
    for metric,count in metrics.items():
        assert details(db,metric)['total']==count
    assert details(db,'contacted')['rows'][0]['sent_count']==2
    second=details(db,'replies',page=2)
    assert len(second['rows'])==11 and second['pages']==2
    assert not ({r['id'] for r in second['rows']} & {r['id'] for r in details(db,'replies')['rows']})
    assert not any('raw_message' in r for r in second['rows'])
    db.execute('DELETE FROM mail_jobs');db.execute('DELETE FROM auto_reply_messages')
    assert len(cards(db))==6
    assert next(r['count'] for r in cards(db) if r['key']=='sent')==0


def test_overview_literal_search_and_source_metadata(overview_db):
    db=overview_db
    assert details(db,'records',query='sent_one@broker.test')['total']==2
    assert details(db,'records',query='sent%')['total']==0
    assert details(db,'records',query="' OR 1=1 --")['total']==0
    db.execute("INSERT INTO broker_contact_profiles(email,intake_state,names_json,companies_json,source_hash) VALUES('pending@broker.test','source_eligible','[\"A Broker\"]','[\"Acme Realty\"]','hash')")
    assert directory(db,'Acme Realty')[0]['email']=='pending@broker.test'
    assert details(db,'pending',query='A Broker')['total']==1
    with pytest.raises(ValueError):details(db,'invalid')


def test_unknown_delivery_is_visible_but_not_counted_as_confirmed_failure(overview_db):
    db=overview_db
    db.execute("UPDATE mail_jobs SET delivery_stage='unknown' WHERE status='failed'")
    assert next(r['count'] for r in cards(db) if r['key']=='failed')==0
    assert details(db,'failed')['total']==0
    assert details(db,'records')['total']==4
    assert any(r['delivery_stage']=='unknown' for r in details(db,'records')['rows'])


def test_contact_scheduler_directory_is_bounded_queries_and_preserves_suppression(overview_db):
    from email_system.rental_contacts import list_contacts
    db=overview_db
    db.executemany('INSERT INTO rental_contacts(email) VALUES(?)',[(f'broker-{i}@broker.test',)for i in range(1000)])
    statements=[];db.set_trace_callback(statements.append)
    rows={r['email']:r for r in list_contacts(db)}
    db.set_trace_callback(None)
    assert len(rows)==1005 and len(statements)<=6
    assert rows['alias@broker.test']['suppressed']=='stop'
    assert rows['stopped@broker.test']['aliases']==['alias@broker.test']
    assert not rows['hold@broker.test']['active']
