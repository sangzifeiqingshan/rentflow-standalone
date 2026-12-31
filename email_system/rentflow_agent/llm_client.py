import json
import os
import re
import time
import hashlib
import threading
from contextlib import ExitStack,contextmanager
from contextvars import ContextVar
from functools import wraps

import httpx

_CONNECTION_SCOPE=ContextVar('rental_model_connection_scope',default=None)


def model_connection_scope(function):
    """Reuse TLS only within one rental turn; model requests stay independent."""
    @wraps(function)
    def wrapped(*args,**kwargs):
        if _CONNECTION_SCOPE.get() is not None:return function(*args,**kwargs)
        with ExitStack() as stack:
            token=_CONNECTION_SCOPE.set((stack,{}))
            try:return function(*args,**kwargs)
            finally:_CONNECTION_SCOPE.reset(token)
    return wrapped


@contextmanager
def _request_clients(key):
    scope=_CONNECTION_SCOPE.get()
    if scope is not None:
        stack,pools=scope
        yield stack,pools.setdefault(key,{})
    else:
        with ExitStack() as stack:yield stack,{}


def configuration_fingerprint(config):
    """Identify effective model settings without persisting credentials."""
    values = [str(config.get(k) or '').strip() for k in ('LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY')]
    values[0] = values[0].rstrip('/')
    values.extend([str(config.get('LLM_TRUST_ENV',True)).lower() in ('true','1','yes','on'),float(config.get('LLM_CONNECT_TIMEOUT',15))])
    values.append(str(config.get('LLM_REASONING_EFFORT') or '').strip().lower())
    values.append(str(config.get('LLM_FALLBACK_SYSTEM_PROXY',False)).lower() in ('true','1','yes','on'))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class LLMConfigurationError(RuntimeError):
    """The endpoint or credentials must be corrected before retrying."""


class LLMTemporaryError(RuntimeError):
    """The model request can be retried using the same inbound message."""
    def __init__(self,message,*,retry_after=None):
        super().__init__(message)
        self.retry_after=retry_after


class LLMResponseFormatError(LLMTemporaryError):
    """A completed model response needs bounded structured-output correction."""


def retry_after_seconds(value,now=None):
    """Bound server backoff without sleeping in a request worker."""
    from datetime import datetime,timezone
    from email.utils import parsedate_to_datetime
    try:
        seconds=int(value)
    except (TypeError,ValueError):
        try:
            due=parsedate_to_datetime(value)
            if due.tzinfo is None:return None
            seconds=int((due-(now or datetime.now(timezone.utc))).total_seconds())
        except (TypeError,ValueError,OverflowError):return None
    return min(86400,max(0,seconds))


class OpenAICompatibleClient:
    def __init__(self, base_url=None, api_key=None, model=None, transport=None, *, timeout=60, connect_retries=5,trust_env=None,connect_timeout=None,reasoning_effort=None,fallback_system_proxy=None):
        self.base_url = (base_url or os.getenv("LLM_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.model = model or os.getenv("LLM_MODEL", "glm-5.3")
        self.transport = transport
        self.timeout = float(timeout)
        self.connect_retries = max(0, int(connect_retries))
        from ..runtime import has_context,current_runtime
        config=current_runtime.config if has_context() else os.environ
        trust_env=config.get('LLM_TRUST_ENV',True) if trust_env is None else trust_env
        self.trust_env=str(trust_env).lower() in ('true','1','yes','on')
        value=config.get('LLM_CONNECT_TIMEOUT',15) if connect_timeout is None else connect_timeout
        self.connect_timeout=max(1,min(self.timeout,float(value)))
        self.reasoning_effort=str(config.get('LLM_REASONING_EFFORT','') if reasoning_effort is None else reasoning_effort).strip().lower()
        if self.reasoning_effort not in ('','low','high','max'):raise LLMConfigurationError('模型推理预算配置无效')
        fallback=config.get('LLM_FALLBACK_SYSTEM_PROXY',False) if fallback_system_proxy is None else fallback_system_proxy
        self.fallback_system_proxy=str(fallback).lower() in ('true','1','yes','on')
        self._request_state=threading.local()

    @property
    def request_stats(self):
        return dict(getattr(self._request_state,'stats',{}))

    def complete(self, messages):
        from ..local_simulation import model_result
        local=model_result()
        if local is not None:return local
        from ..operating_mode import require_remote
        require_remote('调用真实模型')
        if not self.base_url or not self.api_key:
            raise LLMConfigurationError(
                "请设置 LLM_BASE_URL 和 LLM_API_KEY，地址以端脑云控制台提供的值为准。"
            )
        stats={'route':'system' if self.trust_env else 'direct','routes':[],'attempts':0,'transport_failures':[],'reasoning_effort':self.reasoning_effort or 'provider_default'}
        self._request_state.stats=stats
        started=time.monotonic()
        connection_key=(self.base_url,self.api_key,self.model,id(self.transport),self.timeout,self.connect_timeout,self.trust_env,self.fallback_system_proxy)
        with _request_clients(connection_key) as (stack,clients):
            for attempt in range(self.connect_retries + 1):
                route=self.trust_env or (self.fallback_system_proxy and attempt%2==1)
                if route not in clients:
                    clients[route]=stack.enter_context(httpx.Client(transport=self.transport,trust_env=route,timeout=httpx.Timeout(self.timeout,connect=self.connect_timeout)))
                client=clients[route]
                stats['attempts']+=1
                stats['routes'].append('system' if route else 'direct')
                try:
                    payload={"model":self.model,"messages":messages,"response_format":{"type":"json_object"}}
                    if self.reasoning_effort:payload['reasoning_effort']=self.reasoning_effort
                    response = client.post(
                        f"{self.base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=payload,
                    )
                    stats.update(status=response.status_code,seconds=round(time.monotonic()-started,3))
                    break
                except httpx.TransportError as exc:
                    stats['transport_failures'].append(type(exc).__name__)
                    stats['seconds']=round(time.monotonic()-started,3)
                    # Protocol disconnects and read timeouts are temporary too.
                    # Certificate/configuration failures must not loop forever.
                    if 'CERTIFICATE_VERIFY_FAILED' in str(exc):
                        raise LLMConfigurationError('模型TLS证书验证失败，请修正连接配置') from exc
                    if not isinstance(exc,(httpx.ConnectTimeout,httpx.ConnectError)) or attempt == self.connect_retries:
                        raise LLMTemporaryError('模型连接暂时失败：'+type(exc).__name__) from exc
                    time.sleep(attempt + 1)
        status = response.status_code
        if status in (408, 425, 429) or status >= 500:
            raise LLMTemporaryError(f"模型接口暂时不可用（HTTP {status}）",retry_after=retry_after_seconds(response.headers.get('Retry-After')))
        if status in (401, 403):
            raise LLMConfigurationError(f"模型接口拒绝访问（HTTP {status}），请核对密钥和模型权限")
        if 300 <= status < 500:
            raise LLMConfigurationError(f"模型接口拒绝请求（HTTP {status}），请核对接口地址、模型名和请求格式")
        response.raise_for_status()
        return self._parse_decision(response)

    @staticmethod
    def _parse_decision(response):
        """Accept an object or fenced JSON and classify incomplete provider responses."""
        try:
            choice = response.json()["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMTemporaryError("模型接口返回了无法读取的响应") from None
        if not isinstance(choice,dict):raise LLMTemporaryError('模型返回了无效的候选结果')
        if choice.get("finish_reason") == "length":
            raise LLMTemporaryError("模型响应被截断")
        if isinstance(content, list):
            content = "".join(part["text"] for part in content if isinstance(part, dict)
                              and part.get("type") == "text" and isinstance(part.get("text"), str))
        if not isinstance(content, str) or not content.strip():
            raise LLMTemporaryError("模型返回了空正文")
        if len(content)>512000:raise LLMTemporaryError('模型返回正文超过处理上限')
        content = content.strip()
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.I | re.S)
        try:
            decision = json.loads(fenced[1] if fenced else content)
        except ValueError:
            raise LLMResponseFormatError("模型正文未返回有效 JSON") from None
        if not isinstance(decision, dict):
            raise LLMResponseFormatError("模型正文未返回 JSON 对象")
        return decision
