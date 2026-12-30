"""Read-only access to the bound mailbox's IMAP inbox."""

import imaplib
import re
from contextlib import contextmanager, suppress
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
import threading
import time

from .auto_reply import open_imap_connection
from .security import decrypt_secret

PAGE_SIZE = 30
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
MAX_BODY_CHARS = 200_000
_UID = re.compile(rb"\bUID (\d+)\b")


class _PlainHTML(HTMLParser):
    """Extract readable text from HTML without retaining links or active content."""

    _hidden = {"head", "script", "style", "template", "svg"}
    _blocks = {"br", "p", "div", "li", "tr", "blockquote", "h1", "h2", "h3", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._hidden:
            self.hidden.append(tag)
        elif tag in self._blocks and not self.hidden:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag not in self._hidden:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif tag in self._blocks and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _metadata(raw):
    """Decode display headers and normalize the mail's date to UTC."""
    message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    try:
        date = parsedate_to_datetime(str(message.get("Date", "")))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        date = date.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError):
        date = ""
    return {
        "sender": str(message.get("From", ""))[:500],
        "subject": str(message.get("Subject", ""))[:500],
        "date": date,
    }


def _literal_messages(client, sequence, items):
    """Return FETCH literals keyed by UID, ignoring unsolicited responses."""
    status, data = client.uid("FETCH", sequence, items)
    if status != "OK":
        raise RuntimeError("IMAP FETCH failed")
    messages = {}
    for index, item in enumerate(data):
        if not isinstance(item, tuple):
            continue
        prefix, raw = item
        tail = data[index + 1] if index + 1 < len(data) else None
        # A server may send the UID after the literal instead of before it.
        uid = _UID.search(prefix) or (_UID.search(tail) if isinstance(tail, bytes) else None)
        if uid and isinstance(raw, bytes):
            messages[int(uid.group(1))] = raw
    return messages


def _read_message(client, uid):
    """Fetch a bounded MIME message using read-only IMAP access."""
    raw = _literal_messages(client, str(uid), f"(UID BODY.PEEK[]<0.{MAX_MESSAGE_BYTES + 1}>)").get(uid)
    if raw is None:
        return None, "这封邮件已不在当前收件箱中。"
    if len(raw) > MAX_MESSAGE_BYTES:
        return None, "这封邮件超过 64 MB，请在邮箱客户端查看。"
    return BytesParser(policy=policy.default).parsebytes(raw), ""


def _attachments(message):
    """List MIME attachments without descending into attached email messages."""
    for index, part in enumerate(message.iter_attachments()):
        filename = str(part.get_filename() or f"attachment-{index + 1}")
        filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).replace("\\", "/").rsplit("/", 1)[-1]
        if part.get_content_type() == "message/rfc822":
            filename = filename if filename.lower().endswith(".eml") else filename + ".eml"
            content = b"\r\n".join(item.as_bytes(policy=policy.SMTP) for item in part.get_payload())
        elif part.is_multipart():
            content = part.as_bytes(policy=policy.SMTP)
        else:
            content = part.get_payload(decode=True) or b""
        yield {"index": index, "filename": filename[:200] or "attachment",
               "size": len(content), "data": content, 'content_type': part.get_content_type()}


def _read_detail(client, uid, include_attachment_data=False):
    """Extract the preferred body and attachment metadata from one message."""
    message, error = _read_message(client, uid)
    if message is None:
        return None, error
    part = message.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        content = part.get_payload(decode=True) or b""
        try:
            body = content.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            body = content.decode("utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            parser = _PlainHTML()
            parser.feed(body)
            parser.close()
            body = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
    attachments = list(_attachments(message))
    return {
        **_metadata(message.as_bytes()), "uid": uid, "body": body[:MAX_BODY_CHARS],
        "in_reply_to": str(message.get("In-Reply-To", "")),
        "message_id": str(message.get('Message-ID', '')),
        "references": str(message.get("References", "")),
        "truncated": len(body) > MAX_BODY_CHARS,
        "attachments": [{key: value for key, value in item.items() if key != "data"}
                        for item in attachments],
        **({"attachment_contents": attachments} if include_attachment_data else {}),
    }, ""


@contextmanager
def _open_inbox(app, account):
    """Authenticate and open INBOX in read-only mode, closing on every exit."""
    client = open_imap_connection(app, account, timeout=8, allow_fallback=False)
    try:
        client.login(account["username"], decrypt_secret(account["encrypted_password"]))
        if client.select("INBOX", readonly=True)[0] != "OK":
            raise RuntimeError("IMAP INBOX is unavailable")
        _, values = client.response("UIDVALIDITY")
        if not values or not values[-1] or not values[-1].isdigit():
            raise RuntimeError("IMAP UIDVALIDITY is unavailable")
        current_validity = int(values[-1])
        yield client, current_validity
    finally:
        with suppress(imaplib.IMAP4.error, OSError):
            client.logout()


def read_attachment(app, account, uid, validity, index):
    """Read one attachment after verifying the account and mailbox generation."""
    with _open_inbox(app, account) as (client, current_validity):
        if validity != current_validity:
            raise ValueError("邮箱索引已更新，请重新打开邮件。")
        message, error = _read_message(client, uid)
        if message is None:
            raise ValueError(error)
        for attachment in _attachments(message):
            if attachment["index"] == index:
                return attachment
        return None


def read_message_detail(app, account, uid, validity):
    """Read one message for analysis after checking the mailbox generation."""
    with _open_inbox(app, account) as (client, current_validity):
        if validity != current_validity:
            raise ValueError("邮箱索引已更新，请重新打开邮件。")
        detail, error = _read_detail(client, uid, include_attachment_data=True)
        if detail is None:
            raise ValueError(error)
        return detail


def read_new_headers(app, account, after=0, validity=0):
    """Read ascending UID pages so a busy inbox never skips new messages."""
    with _open_inbox(app, account) as (client, current_validity):
        after = after if validity == current_validity else 0
        status, data = client.uid("SEARCH", None, "UID", f"{after + 1}:*")
        if status != "OK":
            raise RuntimeError("IMAP SEARCH failed")
        # IMAP n:* can include n-1 when n exceeds the largest existing UID.
        uids = sorted({int(value) for value in (data[0] or b"").split() if int(value) > after})
        page = uids[:PAGE_SIZE]
        headers = _literal_messages(client, ",".join(map(str, page)),
                                    "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])") if page else {}
        rows = [{"uid": key, **_metadata(headers[key])} for key in page if key in headers]
        if len(rows) != len(page):
            raise RuntimeError("IMAP returned incomplete headers; cursor retained")
        return rows, current_validity, page[-1] if page else after, len(uids) > PAGE_SIZE


def read_inbox(app, account, before=None, uid=None, validity=None):
    """Brief, bounded UI cache; concurrent opens share one read-only request."""
    registry=app.extensions.setdefault('inbox_read_cache',{'lock':threading.Lock(),'items':OrderedDict()})
    key=tuple(str(account[k]) if k in account.keys() else ''for k in
        ('id','email_address','imap_host','imap_port','imap_security','username','encrypted_password'))+(before,uid,validity)
    now=time.monotonic()
    with registry['lock']:
        entry=registry['items'].get(key)
        owner=not entry or (entry[1].done() and now-entry[0]>=20)
        if owner:
            future=Future();registry['items'][key]=(now,future)
            while len(registry['items'])>64:registry['items'].popitem(last=False)
        else:future=entry[1]
    if owner:
        try:future.set_result(_read_inbox_uncached(app,account,before,uid,validity))
        except Exception as exc:
            future.set_exception(exc)
            with registry['lock']:
                if registry['items'].get(key,(None,None))[1] is future:registry['items'].pop(key,None)
            raise
    return deepcopy(future.result(timeout=30))


def _read_inbox_uncached(app, account, before=None, uid=None, validity=None):
    """Read a page of INBOX and, when requested, one UID from the same mailbox."""
    with _open_inbox(app, account) as (client, current_validity):
        criteria = ("UID", f"1:{before - 1}") if before and before > 1 else ("ALL",)
        status, data = client.uid("SEARCH", None, *criteria)
        if status != "OK":
            raise RuntimeError("IMAP SEARCH failed")
        uids = sorted(
            {int(value) for value in (data[0] or b"").split() if before is None or int(value) < before},
            reverse=True,
        )
        page = uids[:PAGE_SIZE]
        headers = _literal_messages(
            client, ",".join(map(str, page)), "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
        ) if page else {}
        rows = [{"uid": key, **_metadata(headers[key])} for key in page if key in headers]
        detail, detail_error = None, ""
        if uid is not None:
            if validity != current_validity:
                detail_error = "邮箱索引已更新，请从列表重新打开邮件。"
            else:
                detail, detail_error = _read_detail(client, uid)
        return rows, detail, detail_error, current_validity, page[-1] if len(uids) > PAGE_SIZE else None
