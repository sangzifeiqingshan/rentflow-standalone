"""One turn shares a connection, never credentials or a later turn's lifecycle."""
import httpx
import pytest
from email_system.rentflow_agent.llm_client import OpenAICompatibleClient,model_connection_scope


def client(transport,key='fixture-one'):
    return OpenAICompatibleClient('https://model.example.test/v1',key,'fixture-model',transport=transport,trust_env=False,connect_retries=0)


def track(monkeypatch):
    from email_system.rentflow_agent import llm_client
    original=httpx.Client;created=[]
    def factory(*args,**kwargs):
        value=original(*args,**kwargs);created.append(value);return value
    monkeypatch.setattr(llm_client.httpx,'Client',factory)
    return created


def transport(seen=None):
    def send(request):
        if seen is not None:seen.append(request.headers['Authorization'])
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"ok":true}'},'finish_reason':'stop'}]})
    return httpx.MockTransport(send)


def test_three_stages_share_connection_and_close_after_turn(monkeypatch):
    created=track(monkeypatch);model=client(transport())
    @model_connection_scope
    def turn():
        before=len(created)
        for stage in ('understanding','generation','review'):
            assert model.complete([{'role':'user','content':stage}])=={'ok':True}
        assert len(created)==before+1 and not created[-1].is_closed
    turn();assert created[0].is_closed
    turn();assert len(created)==2 and all(c.is_closed for c in created)


def test_different_credentials_never_share_request_client(monkeypatch):
    created=track(monkeypatch);seen=[];wire=transport(seen)
    @model_connection_scope
    def turn():
        client(wire,'fixture-one').complete([{'role':'user','content':'one'}])
        client(wire,'fixture-two').complete([{'role':'user','content':'two'}])
    turn()
    assert len(created)==2 and seen==['Bearer fixture-one','Bearer fixture-two']


def test_exception_closes_connection_and_does_not_leak_scope(monkeypatch):
    created=track(monkeypatch);model=client(transport())
    @model_connection_scope
    def failed():
        model.complete([{'role':'user','content':'check'}]);raise ValueError('fixture stop')
    with pytest.raises(ValueError):failed()
    assert created[0].is_closed
    model.complete([{'role':'user','content':'independent next request'}])
    assert len(created)==2 and all(c.is_closed for c in created)
