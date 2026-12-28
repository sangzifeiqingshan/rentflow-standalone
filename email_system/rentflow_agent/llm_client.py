import json
import os
import re
import time
import hashlib

import httpx


def configuration_fingerprint(config):
    """Identify effective model settings without persisting credentials."""
    values = [str(config.get(k) or '').strip() for k in ('LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY')]
    values[0] = values[0].rstrip('/')
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class LLMConfigurationError(RuntimeError):
    """The endpoint or credentials must be corrected before retrying."""


class LLMTemporaryError(RuntimeError):
    """The model request can be retried using the same inbound message."""
    def __init__(self,message,*,retry_after=None):
        super().__init__(message)
        self.retry_after=retry_after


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
    def __init__(self, base_url=None, api_key=None, model=None, transport=None, *, timeout=60, connect_retries=5):
        self.base_url = (base_url or os.getenv("LLM_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.model = model or os.getenv("LLM_MODEL", "glm-5.3")
        self.transport = transport
        self.timeout = float(timeout)
        self.connect_retries = max(0, int(connect_retries))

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
        with httpx.Client(transport=self.transport, timeout=httpx.Timeout(self.timeout, connect=min(8, self.timeout))) as client:
            for attempt in range(self.connect_retries + 1):
                try:
                    response = client.post(
                        f"{self.base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json={
                            "model": self.model,
                            "messages": messages,
                            "response_format": {"type": "json_object"},
                        },
                    )
                    break
                except httpx.TransportError as exc:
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
            raise LLMTemporaryError("模型正文未返回有效 JSON") from None
        if not isinstance(decision, dict):
            raise LLMTemporaryError("模型正文未返回 JSON 对象")
        return decision
