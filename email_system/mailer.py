"""SMTP connection, message construction, and delivery helpers."""

import copy
import email.generator
import io
import re
import smtplib
import ssl
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, parseaddr

from .security import decrypt_secret
from .runtime import current_runtime, has_context

_pool_lock = threading.Lock()


HEADER_RE = re.compile(r"[\r\n]")


class DeliveryUncertain(RuntimeError):
    """提交邮件期间断线，无法确认服务端是否已接受，禁止盲目重发。"""


class PermanentDeliveryError(RuntimeError):
    """SMTP gave a permanent 5xx rejection; automatic retry cannot help."""


class MailValidationError(ValueError):
    pass


def _close_client(client):
    """Prevent socket cleanup from changing the recorded outcome of SMTP submission."""
    with suppress(OSError, smtplib.SMTPException):
        client.close()


def parse_addresses(raw: str) -> list[str]:
    """解析并校验逗号、分号或换行分隔的邮箱地址。"""
    normalized = raw.replace(";", ",").replace("\n", ",")
    result = []
    for _name, address in getaddresses([normalized]):
        address = address.strip()
        parsed = parseaddr(address)[1]
        if not parsed or "@" not in parsed or HEADER_RE.search(parsed):
            raise MailValidationError(f"无效的邮箱地址：{address or raw}")
        result.append(parsed)
    if raw.strip() and not result:
        raise MailValidationError("请填写有效的收件人邮箱")
    return list(dict.fromkeys(result))


def connect(account, timeout=10):
    """按账号配置建立 SSL、STARTTLS 或明文 SMTP 连接。"""
    from .operating_mode import require_remote
    require_remote('连接真实SMTP服务器')
    context = ssl.create_default_context()
    domain=str(account['email_address'] if 'email_address' in account.keys() else account['username']).rsplit('@',1)[-1]
    local_hostname=domain if re.fullmatch(r'[A-Za-z0-9.-]+',domain) else 'localhost'
    client = None
    try:
        if account["security"] == "ssl":
            client = smtplib.SMTP_SSL(
                account["smtp_host"], account["smtp_port"], timeout=timeout, context=context,local_hostname=local_hostname
            )
        else:
            client = smtplib.SMTP(account["smtp_host"], account["smtp_port"], timeout=timeout,local_hostname=local_hostname)
            client.ehlo()
            if account["security"] == "starttls":
                client.starttls(context=context)
                client.ehlo()
        client.login(account["username"], decrypt_secret(account["encrypted_password"]))
        return client
    except smtplib.SMTPAuthenticationError as exc:
        if client is not None:
            _close_client(client)
        detail = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        error_type = PermanentDeliveryError if 500 <= exc.smtp_code < 600 else RuntimeError
        raise error_type(
            f"SMTP 登录被拒绝（{exc.smtp_code} {detail}），请确认用户名、密码或授权码，以及 SMTP AUTH 已启用"
        ) from exc
    except smtplib.SMTPResponseException as exc:
        if client is not None:
            _close_client(client)
        detail = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        if exc.smtp_code == 550:
            raise PermanentDeliveryError(
                "SMTP 服务器拒绝发送（550 User has no permission）。请确认发件人地址与登录账号一致，"
                "并在邮箱设置中开启 SMTP/授权码；企业邮箱还需开通外发权限。"
                f" 原始响应：{detail}"
            ) from exc
        raise
    except (ssl.SSLError, OSError, smtplib.SMTPServerDisconnected) as exc:
        if client is not None:
            _close_client(client)
        # 仅在尚未发送邮件的建连阶段回退；保留证书校验和强制 TLS。
        if account["smtp_host"] == "smtp.163.com" and account["security"] == "ssl":
            fallback = dict(account)
            fallback.update(smtp_port=25, security="starttls")
            try:
                return connect(fallback, timeout=timeout)
            except PermanentDeliveryError:
                raise
            except Exception as fallback_error:
                raise RuntimeError(
                    f"SMTP 建连失败：SSL/{account['smtp_port']}={exc}；STARTTLS/25={fallback_error}"
                ) from fallback_error
        raise
    except Exception:
        if client is not None:
            _close_client(client)
        raise


def test_account(account, timeout=10):
    """Validate TLS and SMTP AUTH without issuing a provider-specific NOOP."""
    client = connect(account, timeout=timeout)
    try:
        return True
    finally:
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            _close_client(client)


def build_message(account, job):
    """把数据库任务转换为 EmailMessage 和 SMTP envelope 收件人。"""
    to_addresses = parse_addresses(job["recipients"])
    cc_addresses = parse_addresses(job["cc"]) if job["cc"].strip() else []
    bcc_addresses = parse_addresses(job["bcc"]) if job["bcc"].strip() else []
    if not to_addresses:
        raise MailValidationError("至少需要一个收件人")
    if HEADER_RE.search(job["subject"]):
        raise MailValidationError("邮件主题不能包含换行符")

    message = EmailMessage()
    message["From"] = formataddr((account["display_name"], account["email_address"]))
    message["To"] = ", ".join(to_addresses)
    if cc_addresses:
        message["Cc"] = ", ".join(cc_addresses)
    message["Subject"] = job["subject"]
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    if "outbound_id" in job.keys() and job["outbound_id"]:
        message["Message-ID"] = job["outbound_id"]
    if ("auto_submitted" in job.keys() and job["auto_submitted"]) or (
            "reply_to_id" in job.keys() and job["reply_to_id"]):
        message["Auto-Submitted"] = "auto-replied"
        if job["reply_to_id"]:
            message["In-Reply-To"] = job["reply_to_id"]
            message["References"] = (job["references_header"] if "references_header" in job.keys() else "") or job["reply_to_id"]
    if job["is_html"]:
        message.set_content("这是一封 HTML 邮件，请使用支持 HTML 的邮件客户端查看。")
        message.add_alternative(job["body"], subtype="html")
    else:
        message.set_content(job["body"])
    if "attachments" in job.keys():
        for attachment in job["attachments"]:
            maintype, subtype = attachment["content_type"].split("/", 1)
            message.add_attachment(bytes(attachment["data"]), maintype=maintype, subtype=subtype,
                                   filename=attachment["filename"])
    return message, to_addresses + cc_addresses + bcc_addresses


def _staged_send_message(client, message, from_addr, to_addrs, before_data=None):
    """Send like smtplib.SMTP.send_message while recording the DATA boundary.

    Failures before the message body is transmitted happen before the server
    could accept anything, so they are safe to retry. Failures after the
    server answered 354 and the body started flowing may mean the message was
    accepted, so they are DeliveryUncertain and must not be resent blindly.
    """
    client.ehlo_or_helo_if_needed()
    msg_copy = copy.copy(message)
    with suppress(KeyError):
        del msg_copy["Bcc"]
    with suppress(KeyError):
        del msg_copy["Resent-Bcc"]
    mail_options = ()
    international = False
    try:
        "".join([from_addr, *to_addrs]).encode("ascii")
    except UnicodeEncodeError:
        if not client.has_extn("smtputf8"):
            raise smtplib.SMTPNotSupportedError(
                "One or more source or delivery addresses require internationalized email "
                "support, but the server does not advertise the required SMTPUTF8 capability"
            )
        international = True
    with io.BytesIO() as bytesmsg:
        if international:
            generator = email.generator.BytesGenerator(
                bytesmsg, policy=message.policy.clone(utf8=True)
            )
            mail_options = (*mail_options, "SMTPUTF8", "BODY=8BITMIME")
        else:
            generator = email.generator.BytesGenerator(bytesmsg)
        generator.flatten(msg_copy, linesep="\r\n")
        flatmsg = bytesmsg.getvalue()
    esmtp_opts = []
    if getattr(client, "does_esmtp", False):
        if client.has_extn("size"):
            esmtp_opts.append("size=%d" % len(flatmsg))
        esmtp_opts.extend(mail_options)
    code, resp = client.mail(from_addr, esmtp_opts)
    if code != 250:
        if code == 421:
            client.close()
        else:
            client._rset()
        raise smtplib.SMTPSenderRefused(code, resp, from_addr)
    senderrs = {}
    for each in to_addrs:
        code, resp = client.rcpt(each, ())
        if code not in (250, 251):
            senderrs[each] = (code, resp)
        if code == 421:
            client.close()
            raise smtplib.SMTPRecipientsRefused(senderrs)
    if len(senderrs) == len(to_addrs):
        client._rset()
        raise smtplib.SMTPRecipientsRefused(senderrs)
    client.putcmd("data")
    code, resp = client.getreply()
    if code != 354:
        if code == 421:
            client.close()
        else:
            client._rset()
        raise smtplib.SMTPDataError(code, resp)
    if before_data is not None:
        before_data()
    payload = smtplib._quote_periods(flatmsg)
    if payload[-2:] != smtplib.bCRLF:
        payload += smtplib.bCRLF
    payload += b"." + smtplib.bCRLF
    try:
        client.send(payload)
        code, resp = client.getreply()
    except (OSError, smtplib.SMTPServerDisconnected) as exc:
        raise DeliveryUncertain(
            f"SMTP 提交邮件时连接中断，投递结果待确认，已停止自动重发：{exc}"
        ) from exc
    if code != 250:
        if code == 421:
            client.close()
        else:
            client._rset()
        raise smtplib.SMTPDataError(code, resp)
    return senderrs


def send_job(account, job):
    from .reply_pipeline import wire_guard
    guard=wire_guard(account,dict(job))
    from .local_simulation import capture
    if capture(account,job):return
    """连接 SMTP 并发送一封邮件任务。"""
    message, envelope_recipients = build_message(account, job)
    if has_context():
        from .mail_test_policy import permits
        if not permits(current_runtime.config,account['email_address'],envelope_recipients):
            raise PermanentDeliveryError('测试邮箱模式只允许白名单内的发件人与全部收件人（包括抄送、密送）')
    delivery_account = dict(account)
    lifetime = current_runtime.config.get("SMTP_REUSE_SECONDS", 0) if has_context() else 0
    key = tuple(delivery_account[field] for field in (
        "email_address", "smtp_host", "smtp_port", "security", "username", "encrypted_password",
    )) if lifetime else None
    pool = None
    client = None
    if key is not None:
        with _pool_lock:
            pool = current_runtime.extensions.setdefault("smtp_connections", {})
            now = time.monotonic()
            for expired in [item for item, (_, used_at) in pool.items() if now - used_at >= lifetime]:
                _close_client(pool.pop(expired)[0])
            cached = pool.pop(key, None)
        if cached:
            client = cached[0]
            try:
                if client.noop()[0] != 250:
                    raise OSError("SMTP session no longer active")
            except OSError:
                _close_client(client)
                client = None
    if client is None:
        client = connect(delivery_account)
    reusable = False
    stage = "准备提交"
    staged = isinstance(client, smtplib.SMTP)
    before_data = job["_before_data"] if hasattr(job, "keys") and "_before_data" in job.keys() else None
    if guard:
        original_before_data=before_data
        def checked_before_data():
            guard()
            if original_before_data:original_before_data()
        before_data=checked_before_data
    try:
        stage = "提交邮件"
        if staged:
            refusals = _staged_send_message(
                client, message, account["email_address"], envelope_recipients, before_data
            )
        else:
            if guard and before_data:before_data()
            refusals = client.send_message(
                message,
                from_addr=account["email_address"],
                to_addrs=envelope_recipients,
            )
        if refusals:
            details = ", ".join(f"{address} ({result[0]})" for address, result in refusals.items())
            raise DeliveryUncertain(f"邮件已部分提交，以下收件人被 SMTP 拒收：{details}。请勿直接重发整封。")
        reusable = True
    except smtplib.SMTPRecipientsRefused as exc:
        codes = [value[0] for value in exc.recipients.values()]
        if codes and all(500 <= code < 600 for code in codes):
            raise PermanentDeliveryError(f"SMTP 永久拒收：{exc}") from exc
        raise RuntimeError(f"SMTP 暂时拒收，将重试：{exc}") from exc
    except smtplib.SMTPResponseException as exc:
        if 500 <= exc.smtp_code < 600:
            raise PermanentDeliveryError(f"SMTP 永久拒收（{exc.smtp_code}）：{exc}") from exc
        raise RuntimeError(f"SMTP 临时拒收（{exc.smtp_code}），将重试：{exc}") from exc
    except DeliveryUncertain:
        raise
    except (OSError, smtplib.SMTPServerDisconnected) as exc:
        if staged:
            # The staged sender only raises DeliveryUncertain after DATA; any
            # connection error reaching here happened before the body was sent.
            raise RuntimeError(f"SMTP 提交前连接失败，将自动重试：{exc}") from exc
        raise DeliveryUncertain(
            f"SMTP {stage}时连接中断，投递结果待确认，已停止自动重发：{exc}"
        ) from exc
    finally:
        if reusable and pool is not None:
            with _pool_lock:
                replaced = pool.pop(key, None)
                if replaced:
                    _close_client(replaced[0])
                if len(pool) >= 16:
                    _close_client(pool.pop(next(iter(pool)))[0])
                pool[key] = (client, time.monotonic())
        else:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):
                _close_client(client)
