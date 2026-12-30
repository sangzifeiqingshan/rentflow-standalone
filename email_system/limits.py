"""共享账号额度与互斥，自动回复跳过主动发送的收件人切换间隔。"""

import hashlib
from datetime import datetime, timezone
from email.utils import getaddresses
from random import randint
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .runtime import current_runtime


def recipient_key(*groups):
    """Identify the same SMTP recipient set regardless of letter case or address ordering."""
    addresses = {
        address.casefold()
        for group in groups if group and group.strip()
        for _, address in getaddresses([group.replace(";", ",").replace("\n", ",")]) if address
    }
    return hashlib.sha256("\n".join(sorted(addresses)).encode()).hexdigest()


def _recipient_window():
    low = max(0, current_runtime.config["MAIL_RECIPIENT_INTERVAL_MIN_SECONDS"])
    return low, max(low, current_runtime.config["MAIL_RECIPIENT_INTERVAL_MAX_SECONDS"])


def _last_recipient(row, timestamp):
    if not row:
        return "", 0
    if row["owner"] and row["pending_recipient_key"] and row["available_at"] <= timestamp:
        # A process may have died after SMTP accepted the message. Keep the cooldown conservatively.
        return row["pending_recipient_key"], row["available_at"] + row["pending_recipient_delay"]
    return row["last_recipient_key"], row["recipient_available_at"]


def recipient_deadline(row, destination, timestamp):
    """Return the earliest time a different recipient set can be served."""
    last_key, deadline = _last_recipient(row, timestamp)
    return deadline if _recipient_window()[1] and last_key and last_key != destination else 0


def account_blocked(db, account_id):
    """Fast pre-check using the same clock/limits as reserve() to avoid scanning rows."""
    now = datetime.now(timezone.utc).timestamp()
    row = db.execute(
        "SELECT available_at,recipient_available_at,last_recipient_key FROM send_limits WHERE account_id=?",
        (account_id,),
    ).fetchone()
    if not row:
        return False, False
    if row["available_at"] > now:
        return True, False
    recipient_window = max(0, current_runtime.config.get("MAIL_RECIPIENT_INTERVAL_MAX_SECONDS", 1200)) > 0
    reply_only = bool(recipient_window and row["recipient_available_at"] > now and row["last_recipient_key"])
    return False, reply_only


def reserve(db, account_id, owner, destination, serialize_recipient=False, is_reply=False):
    """在领取事务内预留一个名额，进程崩溃后保守计费。"""
    now = datetime.now(timezone.utc)
    try:
        zone = ZoneInfo(current_runtime.config.get("APP_TIMEZONE", "Asia/Shanghai"))
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    midnight = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    day = midnight.date().isoformat()
    row = db.execute("SELECT * FROM send_limits WHERE account_id=?", (account_id,)).fetchone()
    if serialize_recipient and not is_reply:
        target = db.execute("SELECT available_at FROM recipient_delivery_limits WHERE destination=?",
                            (destination,)).fetchone()
        if target and target["available_at"] > now.timestamp():
            return False
    if ((row and row["available_at"] > now.timestamp())
            or (not is_reply and recipient_deadline(row, destination, now.timestamp()) > now.timestamp())):
        return False
    if row and row["day"] == day:
        used = row["used"]
    else:
        start = midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        used = db.execute(
            """SELECT
            (SELECT COUNT(*) FROM mail_jobs WHERE account_id=? AND status='sent' AND sent_at>=?) +
            (SELECT COUNT(*) FROM auto_reply_messages WHERE account_id=? AND status='replied' AND replied_at>=?) AS n""",
            (account_id, start, account_id, start),
        ).fetchone()["n"]
    limit = current_runtime.config.get("MAIL_DAILY_LIMIT", 500)
    if limit > 0 and used >= limit:
        return False
    last_key, deadline = _last_recipient(row, now.timestamp())
    low, high = _recipient_window()
    delay = randint(low, high) if high and not is_reply else 0
    if serialize_recipient and not is_reply:
        # Keep a positive gap even when account switching delays are disabled.
        cooldown = max(2, delay)
        db.execute(
            """INSERT INTO recipient_delivery_limits(destination,account_id,owner,available_at,cooldown_seconds)
               VALUES(?,?,?,?,?) ON CONFLICT(destination) DO UPDATE SET account_id=excluded.account_id,
               owner=excluded.owner,available_at=excluded.available_at,cooldown_seconds=excluded.cooldown_seconds""",
            (destination, account_id, owner, now.timestamp() + 600 + cooldown, cooldown),
        )
    db.execute(
        """INSERT INTO send_limits(account_id,day,used,owner,available_at,last_recipient_key,
                                     recipient_available_at,pending_recipient_key,pending_recipient_delay)
           VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET day=excluded.day,
           used=excluded.used,owner=excluded.owner,available_at=excluded.available_at,
           last_recipient_key=excluded.last_recipient_key,recipient_available_at=excluded.recipient_available_at,
           pending_recipient_key=excluded.pending_recipient_key,pending_recipient_delay=excluded.pending_recipient_delay""",
        (account_id, day, used + 1, owner, now.timestamp() + 600, last_key, deadline,
         "" if is_reply else destination, delay),
    )
    return True


def finish(db, account_id, owner, consumed):
    """明确失败时归还名额，提交结果未知时保留计数。"""
    interval = max(0, current_runtime.config.get("MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS", 2))
    now = datetime.now(timezone.utc).timestamp()
    db.execute(
        """UPDATE recipient_delivery_limits SET owner='',
           available_at=?+CASE WHEN ? THEN cooldown_seconds ELSE ? END
           WHERE account_id=? AND owner=?""",
        (now, bool(consumed), max(2, interval), account_id, owner),
    )
    db.execute(
        """UPDATE send_limits SET owner='', used=used-?, available_at=?,
           last_recipient_key=CASE WHEN ? AND pending_recipient_key<>'' THEN pending_recipient_key ELSE last_recipient_key END,
           recipient_available_at=CASE WHEN ? AND pending_recipient_key<>'' THEN ?+pending_recipient_delay ELSE recipient_available_at END,
           pending_recipient_key='', pending_recipient_delay=0 WHERE account_id=? AND owner=?""",
        (0 if consumed else 1, now + interval, bool(consumed), bool(consumed), now, account_id, owner),
    )
