import json
import httpx
import pytest
from email_system.rentflow_agent.llm_client import OpenAICompatibleClient,LLMTemporaryError,LLMConfigurationError,configuration_fingerprint


def test_direct_route_retries_only_connection_setup_and_records_attempts(monkeypatch):
    calls=[];waits=[]
    def send(request):
        calls.append(request)
        if len(calls)<3:raise httpx.ConnectError('private diagnostic content')
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"ok":true}'},'finish_reason':'stop'}]})
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.time.sleep',waits.append)
    client=OpenAICompatibleClient('https://model.example.com','test-secret','test',httpx.MockTransport(send),trust_env=False,connect_retries=2)
    assert client.complete([])=={'ok':True}
    assert client.request_stats['attempts']==3 and client.request_stats['route']=='direct'
    assert waits==[1,2]
    assert 'test-secret' not in json.dumps(client.request_stats)
    assert 'private diagnostic content' not in json.dumps(client.request_stats)


def test_read_error_is_not_replayed_as_a_new_model_request(monkeypatch):
    count=[]
    def send(request):
        count.append(1);raise httpx.ReadError('stream closed')
    client=OpenAICompatibleClient('https://model.example.com','test','test',httpx.MockTransport(send),trust_env=False,connect_retries=3)
    with pytest.raises(LLMTemporaryError):client.complete([])
    assert count==[1] and client.request_stats['attempts']==1


def test_route_setting_is_runtime_scoped_and_invalidates_model_recovery(monkeypatch):
    from email_system import create_app
    monkeypatch.setenv('LLM_TRUST_ENV','true')
    app=create_app({'TESTING':True,'START_WORKER':False,'DATABASE_URL':'','QUEUE_BACKEND':'thread','LLM_TRUST_ENV':False,'LLM_CONNECT_TIMEOUT':12})
    with app.context():
        client=OpenAICompatibleClient('https://model.example.com','test','test')
        assert client.trust_env is False and client.connect_timeout==12
    assert OpenAICompatibleClient('https://model.example.com','test','test').trust_env is True
    config={'LLM_BASE_URL':'https://model.example.com','LLM_MODEL':'test','LLM_API_KEY':'test'}
    assert configuration_fingerprint(config)!=configuration_fingerprint({**config,'LLM_TRUST_ENV':False})
    assert configuration_fingerprint(config)==configuration_fingerprint({**config,'LLM_TRUST_ENV':True,'LLM_CONNECT_TIMEOUT':15})


def test_reasoning_budget_is_opt_in_and_recorded_without_changing_model():
    payloads=[]
    def send(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"ok":true}'}}]})
    transport=httpx.MockTransport(send)
    first=OpenAICompatibleClient('https://model.example.com','test','glm-5.3-flash',transport,reasoning_effort='',trust_env=False)
    second=OpenAICompatibleClient('https://model.example.com','test','glm-5.3-flash',transport,reasoning_effort='low',trust_env=False)
    first.complete([]);second.complete([])
    assert 'reasoning_effort' not in payloads[0]
    assert payloads[1]['reasoning_effort']=='low' and payloads[1]['model']=='glm-5.3-flash'
    assert second.request_stats['reasoning_effort']=='low'
    with pytest.raises(LLMConfigurationError):OpenAICompatibleClient(reasoning_effort='unsupported')


def test_opt_in_proxy_fallback_only_follows_a_connection_failure(monkeypatch):
    routes=[];calls=[];original=httpx.Client
    def factory(*args,**kwargs):
        routes.append(kwargs['trust_env']);return original(*args,**kwargs)
    def send(request):
        calls.append(1)
        if len(calls)==1:raise httpx.ConnectTimeout('first route unavailable')
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"ok":true}'}}]})
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.httpx.Client',factory)
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.time.sleep',lambda seconds:None)
    client=OpenAICompatibleClient('https://model.example.com','test','test',httpx.MockTransport(send),trust_env=False,fallback_system_proxy=True,connect_retries=1)
    assert client.complete([])=={'ok':True}
    assert routes==[False,True] and client.request_stats['routes']==['direct','system']


def test_proxy_fallback_does_not_bypass_certificate_failure():
    def send(request):raise httpx.ConnectError('CERTIFICATE_VERIFY_FAILED')
    client=OpenAICompatibleClient('https://model.example.com','test','test',httpx.MockTransport(send),trust_env=False,fallback_system_proxy=True,connect_retries=3)
    with pytest.raises(LLMConfigurationError):client.complete([])
    assert client.request_stats['attempts']==1
