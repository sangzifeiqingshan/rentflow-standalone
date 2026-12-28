from datetime import datetime,timezone
import httpx
import pytest
from email_system.db import get_db
from email_system.model_recovery import recover_failed_replies
from email_system.rental_contacts import save_contact,suppress,link_actor
from email_system.rentflow_agent.llm_client import retry_after_seconds,OpenAICompatibleClient,LLMTemporaryError
from test_rental_autonomy import auto_app


@pytest.mark.parametrize('value,expected',[('120',120),('invalid',None),('-10',0),('999999999',86400),
    ('Mon, 28 Dec 2026 12:10:00 GMT',600)])
def test_server_backoff_is_parsed_and_bounded(value,expected):
    assert retry_after_seconds(value,datetime(2026,12,28,12,tzinfo=timezone.utc))==expected


def test_rate_limit_exposes_delay_without_an_inline_sleep():
    transport=httpx.MockTransport(lambda request:httpx.Response(429,headers={'Retry-After':'900'}))
    client=OpenAICompatibleClient('https://model.example.com','test','test',transport,connect_retries=0)
    with pytest.raises(LLMTemporaryError) as error:client.complete([])
    assert error.value.retry_after==900


@pytest.mark.parametrize('blocked',[False,True])
def test_contact_only_model_failure_recovers_after_configuration_change(auto_app,blocked):
    runtime=auto_app.state.runtime
    runtime.config.update(AUTO_REPLY_ENABLED=True,LLM_API_KEY='test-only',LLM_BASE_URL='https://model.example.com')
    with runtime.context():
        db=get_db();save_contact(db,'broker@example.com',owner_account_id=1)
        assert not db.execute("SELECT 1 FROM knowledge_emails WHERE email='broker@example.com'").fetchone()
        key='<recovery@example.com>'
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,state) VALUES(1,?,'broker@example.com','waiting_customer')",(key,))
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,error_message) VALUES(1,'<failed@example.com>',?,'broker@example.com','failed','模型连接暂时失败')",(key,))
        if blocked:suppress(db,'contact','broker@example.com','stop')
        before=db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']
        assert recover_failed_replies(runtime,db,1,'configuration corrected')==int(not blocked)
        assert recover_failed_replies(runtime,db,1,'again')==0
        assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==before


def test_provider_retry_after_is_persisted_and_survives_quick_retry_exhaustion(auto_app,monkeypatch):
    from email_system import auto_reply,local_simulation as simulation
    from unittest.mock import Mock
    runtime=auto_app.state.runtime
    monkeypatch.setattr(auto_reply,'_rentflow_reply',Mock(side_effect=LLMTemporaryError('Synthetic rate limit',retry_after=7200)))
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Provider backoff')
        simulation.deliver(db,runtime,ident,'qualification','first')
        for index in range(3):
            simulation.deliver(db,runtime,ident,'','retry-'+str(index),False,True)
        message=simulation.snapshot(db,runtime,ident)['messages'][0]
        delay=(datetime.fromisoformat(message['next_retry_at']).replace(tzinfo=timezone.utc)-datetime.now(timezone.utc)).total_seconds()
        assert 7190<=delay<=7200 and message['status']=='retrying'
        assert not simulation.snapshot(db,runtime,ident)['outbox']


@pytest.mark.parametrize('same_thread',[True,False])
def test_recovery_of_confirmed_participant_stays_within_its_thread(auto_app,same_thread):
    runtime=auto_app.state.runtime
    runtime.config.update(AUTO_REPLY_ENABLED=True,LLM_API_KEY='test-only',LLM_BASE_URL='https://model.example.com')
    with runtime.context():
        db=get_db();save_contact(db,'broker@example.com',owner_account_id=1)
        link_actor(db,'assistant@example.com','broker@example.com',1,'authorized-thread','peer_confirmed')
        key='authorized-thread' if same_thread else 'unrelated-thread'
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,state) VALUES(1,?,'broker@example.com','waiting_customer')",(key,))
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,error_message) VALUES(1,'<failed-alias@example.com>',?,'assistant@example.com','failed','模型连接暂时失败')",(key,))
        assert recover_failed_replies(runtime,db,1,'corrected')==int(same_thread)
