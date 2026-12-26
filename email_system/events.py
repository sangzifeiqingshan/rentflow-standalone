"""Durable integration events and retryable webhook delivery."""

import hashlib
import hmac
import http.client
import ipaddress
import json
import socket
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .db import begin_write, get_db


def webhook_target(url):
    """Validate the URL shape and reject non-public literal addresses."""
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or target.fragment or any(ord(c) <= 32 for c in url)):
        raise ValueError("Webhook 必须使用有效的 HTTPS 地址")
    if target.port == 0:
        raise ValueError("Webhook 端口无效")
    host = target.hostname.rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
        raise ValueError("Webhook 不能指向本机或内网地址")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return target
    _require_public_ip(address)
    return target


def _require_public_ip(address):
    if (not address.is_global or address.is_multicast or address.is_reserved
            or isinstance(address, ipaddress.IPv6Address)
            and (address.ipv4_mapped or address.sixtofour or address.teredo or address.scope_id)):
        raise ValueError("Webhook 不能指向内网或保留地址")


def post_webhook(url, body, headers):
    """Connect to a validated IP while preserving TLS hostname verification."""
    target = webhook_target(url)
    host, port = target.hostname, target.port or 443
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not addresses:
        raise OSError("Webhook 地址解析失败")
    for _, _, _, _, address in addresses:
        _require_public_ip(ipaddress.ip_address(address[0]))
    family, kind, proto, _, address = addresses[0]
    context = ssl.create_default_context()
    connection = http.client.HTTPSConnection(host, port, timeout=8, context=context)
    with socket.socket(family, kind, proto) as raw:
        raw.settimeout(8)
        raw.connect(address)
        # Assign an already verified TLS connection. No second DNS lookup, proxy or redirect.
        with context.wrap_socket(raw, server_hostname=host) as secured:
            connection.sock = secured
            path = target.path or "/"
            if target.query:
                path += "?" + target.query
            connection.request("POST", path, body=body, headers=headers)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise OSError(f"Webhook 返回 HTTP {response.status}")


def enqueue_event(database, event_type, payload):
    """Store the event and matching deliveries in the caller's transaction."""
    hooks = database.execute("SELECT id,events FROM integration_webhooks WHERE active=1").fetchall()
    hooks = [hook for hook in hooks if "*" in {part.strip() for part in hook["events"].split(",")}
             or event_type in {part.strip() for part in hook["events"].split(",")}]
    if not hooks:
        return None
    cursor = database.execute(
        "INSERT INTO integration_events(event_type,payload_json) VALUES(?,?) RETURNING id",
        (event_type, json.dumps(payload, ensure_ascii=False)),
    )
    event_id = cursor.fetchone()["id"]
    for hook in hooks:
        database.execute(
            "INSERT INTO integration_deliveries(event_id,webhook_id) VALUES(?,?)",
            (event_id, hook["id"]),
        )
    return event_id


def deliver_one(app):
    """Claim one due delivery, POST it, and persist the result with bounded retry."""
    from .operating_mode import local_only
    if local_only(app):return False
    with app.context():
        database = get_db()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        begin_write(database)
        stale = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
        database.execute(
            "UPDATE integration_deliveries SET status='queued' WHERE status='sending' AND next_attempt_at<?",
            (stale,),
        )
        row = database.execute(
            """SELECT d.id,d.attempts,e.id AS event_id,e.event_type,e.payload_json,
                      h.url,h.secret FROM integration_deliveries d
               JOIN integration_events e ON e.id=d.event_id
               JOIN integration_webhooks h ON h.id=d.webhook_id
               WHERE d.status='queued' AND d.next_attempt_at<=? AND h.active=1
               ORDER BY d.id LIMIT 1""", (now,)
        ).fetchone()
        if not row:
            database.commit()
            return False
        database.execute("UPDATE integration_deliveries SET status='sending',attempts=attempts+1,next_attempt_at=? WHERE id=?",
                         (now, row["id"]),)
        database.commit()
        body = json.dumps({"id": row["event_id"], "type": row["event_type"],
                           "data": json.loads(row["payload_json"])}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-MailPilot-Event-ID": str(row["event_id"])}
        if row["secret"]:
            headers["X-MailPilot-Signature"] = hmac.new(
                row["secret"].encode(), body, hashlib.sha256
            ).hexdigest()
        error = ""
        try:
            post_webhook(row["url"], body, headers)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            error = str(exc)[:300]
        begin_write(database)
        if error:
            attempts = row["attempts"] + 1
            status = "failed" if attempts >= 8 else "queued"
            delay = min(3600, 30 * (2 ** (attempts - 1)))
            next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")
            database.execute(
                """UPDATE integration_deliveries SET status=?,last_error=?,next_attempt_at=?
                   WHERE id=? AND status='sending' AND attempts=?""",
                (status, error, next_at, row["id"], attempts),
            )
        else:
            database.execute(
                """UPDATE integration_deliveries SET status='delivered',last_error='',delivered_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='sending' AND attempts=?""",
                (row["id"], row["attempts"] + 1),
            )
        database.commit()
        return True


def deliver_batch(app, limit=20):
    """Drain a bounded batch and stop as soon as no delivery is due."""
    for count in range(limit):
        if not deliver_one(app):
            return count
    return limit
