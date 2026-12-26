"""Optional Feishu notifications for completed mail jobs."""

import json
import time
import requests


def notify_mail_sent(webhook_url, job, timeout=10, retries=3):
    """Send a plain text completion message to a Feishu bot webhook.

    Notification failures are intentionally raised to the caller so the worker
    can log them, but they must never change the already completed mail job.
    """
    if not webhook_url:
        return
    # Do not send anything when Feishu integration is not configured.
    recipients = job["recipients"]
    subject = job["subject"]
    content = (
        "邮件发送完成\n"
        f"收件人：{recipients}\n"
        f"主题：{subject}\n"
        f"任务编号：{job['id']}"
    )
    notify_text(webhook_url, content, timeout, retries)


def notify_text(webhook_url, content, timeout=10, retries=3):
    """发送飞书文本通知，复用超时和响应校验。"""
    from .operating_mode import require_remote
    require_remote('发送外部通知')
    payload = json.dumps({
        "msg_type": "text",
        "content": {"text": content},
    }).encode("utf-8")
    last_error = None
    for attempt in range(max(1, retries)):
        try:
            response = requests.post(
                webhook_url, data=payload,
                headers={"Content-Type": "application/json; charset=utf-8", "Connection": "close"},
                timeout=timeout,
            )
            response.raise_for_status()
            result = response.json()
            error_code = result.get("code", result.get("StatusCode", 0))
            if error_code not in (0, "0", None):
                message = result.get("msg", result.get("StatusMessage", "未知错误"))
                raise RuntimeError(f"飞书 Webhook 返回错误：{message}")
            return
        except (requests.RequestException, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < max(1, retries):
                time.sleep(2 ** attempt)
    raise RuntimeError(f"飞书通知重试 {max(1, retries)} 次后仍失败：{last_error}") from last_error
