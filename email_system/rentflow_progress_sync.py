"""Project stored RentFlow turns and finance events into the progress tables.

``rentflow_agent.service.run_turn`` saves one cumulative snapshot per inbound
message in ``rentflow_turns``; the inbox progress board reads the three
``rentflow_case_progress*`` tables. This module closes that gap: it converts a
saved turn into the same payload accepted by the integration API and calls
``rentflow_progress.apply_turn``. Projection is idempotent, never raises into
the mail workflow, and can replay historical turns in version order.
"""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging

from .db import begin_write, get_db
from .rentflow_progress import ACTIONS, AUDIENCES, ITEMS, ITEM_STATUSES, apply_turn

_LOG = logging.getLogger(__name__)


def _utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _safe_message_key(message_key):
    text = str(message_key or "").strip()
    if len(text) <= 200:
        return text
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_json(value):
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _case_row(db, conversation_key):
    if conversation_key.startswith("case:"):
        return db.execute(
            "SELECT id,property_id,account_id,recipient,last_inbound_id FROM rentflow_cases WHERE id=?",
            (conversation_key[5:],),
        ).fetchone()
    return None


def _mail_target(conversation_key):
    if conversation_key.startswith("mail:"):
        parts = conversation_key.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) > 0:
            return int(parts[1]), parts[2]
    return None, ""


def _normalize_facts(raw):
    """Keep only the facts the progress schema accepts; drop or coerce model noise."""
    if not isinstance(raw, dict):
        return {}
    facts = {}
    quote = raw.get("quote")
    if isinstance(quote, str):
        quote = quote.replace(",", "").strip()
    if quote is not None and not isinstance(quote, bool):
        try:
            amount = Decimal(str(quote))
        except (InvalidOperation, ValueError, TypeError):
            amount = None
        if amount is not None and amount.is_finite() and amount >= 0:
            facts["quote"] = float(amount)
    currency = raw.get("quote_currency")
    if isinstance(currency, str) and currency.strip():
        facts["quote_currency"] = currency.strip()[:16]
    rental = raw.get("rental")
    if isinstance(rental, bool):
        facts["rental"] = rental
    elif isinstance(rental, str):
        text = rental.strip().lower()
        if text in ("yes", "true", "allowed", "可以", "能", "agree", "agreed"):
            facts["rental"] = True
        elif text in ("no", "false", "not allowed", "不可以", "不能"):
            facts["rental"] = False
    guarantee = raw.get("guarantee")
    if isinstance(guarantee, str) and guarantee.strip():
        facts["guarantee"] = guarantee.strip()[:50]
    for key in ("bills", "video"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            facts[key] = value.strip()[:100]
    for key in ("tip_bills", "tip_video"):
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if amount.is_finite() and amount >= 0:
            facts[key] = float(amount)
    payment = raw.get("payment")
    if isinstance(payment, str) and payment.strip():
        facts["payment"] = payment.strip()[:4000]
    receipt = raw.get("payment_receipt")
    if type(receipt) is int and receipt >= 0:
        facts["payment_receipt"] = receipt
    return facts


def _action_fields(result, state):
    result_action = result.get("action")
    state_action = state.get("last_action")
    audience = state.get("last_audience")
    if audience not in AUDIENCES:
        audience = "none"
    reason = result.get("reason")
    reason = reason if isinstance(reason, str) else ""
    if result_action == "receipt_received":
        action = state_action if state_action in ACTIONS else "none"
        completed = bool(result.get("completed")) or state_action == "done"
        return action, audience, False, reason, completed
    if result_action == "handoff" or result.get("handoff") is True:
        fallback = state.get("handoff") or state.get("last_reply") or "转人工"
        return "handoff", audience, True, (reason or str(fallback)), False
    if result_action == "finance_pending" or result.get("finance_pending"):
        return "send_payment_reminder", "finance", False, reason, False
    if result_action == "send_email":
        action = state_action if state_action in ACTIONS else "ask"
        return action, audience, False, reason, bool(result.get("completed"))
    action = state_action if state_action in ACTIONS else "none"
    return action, audience, False, reason, bool(result.get("completed")) or state_action == "done"


def _updates(state, statuses, facts, existing, message_key):
    """Turn the model's recorded updates plus status diffs into progress events."""
    if existing is not None:
        previous = {item: existing[f"{item}_status"] for item in ITEMS}
    else:
        previous = {item: "pending" for item in ITEMS}
    business = {}
    if not message_key.startswith("finance:") and isinstance(state.get("business_updates"), list):
        for update in state["business_updates"]:
            if (isinstance(update, dict) and update.get("item") in ITEMS
                    and update.get("item") not in business):
                business[update["item"]] = update
    updates = []
    for item in ITEMS:
        old_status = previous.get(item, "pending")
        new_status = statuses.get(item, "pending")
        hint = business.get(item)
        hint_status = hint.get("status") if hint else None
        if new_status != old_status:
            evidence = hint.get("evidence") if hint and isinstance(hint.get("evidence"), str) else ""
            value = hint.get("value") if hint and hint.get("value") is not None else facts.get(item)
            correction = bool(hint.get("correction")) if hint and isinstance(hint.get("correction"), bool) else False
            updates.append({"item": item, "status": new_status, "value": value,
                            "evidence": evidence[:4000], "correction": correction})
        elif hint is not None and hint_status == new_status:
            evidence = hint.get("evidence") if isinstance(hint.get("evidence"), str) else ""
            value = hint.get("value") if hint.get("value") is not None else facts.get(item)
            correction = bool(hint.get("correction")) if isinstance(hint.get("correction"), bool) else False
            if evidence or value is not None:
                updates.append({"item": item, "status": new_status, "value": value,
                                "evidence": evidence[:4000], "correction": correction})
    return updates


def _artifact_hints(updates):
    evidence_by_item = {update["item"]: update["evidence"] for update in updates if update.get("evidence")}
    hints = []
    for artifact_type, items in (
        ("utility_bill", ("bills",)), ("internet_bill", ("bills",)), ("garbage_bill", ("bills",)),
        ("video", ("video",)), ("door_sign_video", ("door_sign_video",)),
    ):
        evidence = next((evidence_by_item[item] for item in items if evidence_by_item.get(item)), "")
        if evidence:
            hints.append({"artifact_type": artifact_type, "evidence": evidence[:4000]})
    return hints


def _build_payload(db, conversation_key, turn, existing, safe_key):
    state = _load_json(turn["state_json"])
    result = _load_json(turn["result_json"])
    raw_statuses = state.get("statuses")
    if not isinstance(raw_statuses, dict):
        return None
    statuses = {item: raw_statuses[item] for item in ITEMS if raw_statuses.get(item) in ITEM_STATUSES}
    facts = _normalize_facts(state.get("facts"))
    message_key = str(turn["message_key"] or "")
    case = _case_row(db, conversation_key)
    account_id, thread_key = _mail_target(conversation_key)
    if account_id is None and case is not None:
        account_id = case["account_id"]
    if account_id is None and existing is not None:
        account_id = existing["account_id"]
    recipient = (existing["recipient"] if existing is not None else "") or ""
    if not recipient and case is not None:
        recipient = case["recipient"] or ""
    if not recipient and account_id is not None:
        if message_key and not message_key.startswith("finance:"):
            row = db.execute("SELECT sender FROM auto_reply_messages WHERE account_id=? AND message_id=?",
                             (account_id, message_key)).fetchone()
            if row and row["sender"]:
                recipient = row["sender"]
        if not recipient and thread_key:
            row = db.execute("SELECT peer FROM auto_reply_threads WHERE account_id=? AND thread_key=?",
                             (account_id, thread_key)).fetchone()
            if row and row["peer"]:
                recipient = row["peer"]
        if not recipient and message_key and not message_key.startswith("finance:"):
            row = db.execute("SELECT sender FROM external_inbound WHERE account_id=? AND message_id=?",
                             (account_id, message_key)).fetchone()
            if row and row["sender"]:
                recipient = row["sender"]
    if account_id is None or not recipient.strip():
        return None
    case_id = (existing["case_id"] if existing is not None else "") or (case["id"] if case is not None else "")
    if not case_id:
        row = db.execute("SELECT case_id FROM rentflow_finance_cases WHERE conversation_key=?",
                         (conversation_key,)).fetchone()
        if row:
            case_id = row["case_id"]
    if not case_id and isinstance(result.get("case_id"), str):
        case_id = result["case_id"]
    property_id = (case["property_id"] if case is not None else "") or str(state.get("property_id") or "")
    if not property_id and existing is not None:
        property_id = existing["property_id"] or ""
    last_inbound_id = existing["last_inbound_id"] if existing is not None else 0
    if conversation_key.startswith("case:") and message_key.isdigit():
        last_inbound_id = int(message_key)
    elif account_id is not None and not message_key.startswith("finance:"):
        row = db.execute("SELECT id FROM external_inbound WHERE account_id=? AND message_id=?",
                         (account_id, message_key)).fetchone()
        if row:
            last_inbound_id = int(row["id"])
    action, audience, handoff, reason, completed = _action_fields(result, state)
    updates = _updates(state, statuses, facts, existing, message_key)
    hints = _artifact_hints(updates)
    if message_key.startswith("finance:"):
        receipt_id = facts.get("payment_receipt")
        if isinstance(receipt_id, int):
            receipt = db.execute("SELECT filename,created_at FROM rentflow_finance_receipts WHERE id=?",
                                 (receipt_id,)).fetchone()
            if receipt:
                hints.append({
                    "artifact_type": "payment_receipt",
                    "status": "received",
                    "source": "feishu_receipt",
                    "file_name": receipt["filename"] or "",
                    "received_at": receipt["created_at"] or "",
                })
    return {
        "conversation_key": conversation_key,
        "message_key": safe_key,
        "turn_version": int(turn["version"]),
        "case_id": (case_id or "")[:200],
        "property_id": (property_id or "")[:200],
        "account_id": account_id,
        "recipient": recipient.strip()[:320],
        "speaker": "finance" if message_key.startswith("finance:") else "customer",
        "action": action,
        "audience": audience,
        "reason": (reason or "")[:4000],
        "handoff": handoff,
        "completed": completed,
        "last_inbound_id": int(last_inbound_id or 0),
        "statuses": statuses,
        "facts": facts,
        "updates": updates,
        "artifact_hints": hints,
    }


def project_turn(db, conversation_key, message_key):
    """Project one stored turn inside the caller's write transaction."""
    turn = db.execute(
        """SELECT message_key,version,state_json,result_json FROM rentflow_turns
           WHERE conversation_key=? AND message_key=?""",
        (conversation_key, message_key),
    ).fetchone()
    if turn is None:
        return False
    existing = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key=?",
                          (conversation_key,)).fetchone()
    version = int(turn["version"])
    safe_key = _safe_message_key(turn["message_key"])
    if existing is not None:
        if existing["last_message_key"] == safe_key or int(existing["state_version"]) >= version:
            return False
    payload = _build_payload(db, conversation_key, turn, existing, safe_key)
    if payload is None:
        return False
    apply_turn(db, payload)
    if str(turn["message_key"] or "").startswith("finance:"):
        receipt_id = payload["facts"].get("payment_receipt")
        if isinstance(receipt_id, int):
            receipt = db.execute("SELECT created_at FROM rentflow_finance_receipts WHERE id=?",
                                 (receipt_id,)).fetchone()
            if receipt:
                db.execute(
                    """UPDATE rentflow_case_progress SET receipt_received_at=?
                       WHERE conversation_key=? AND receipt_received_at=''""",
                    (receipt["created_at"] or _utc(), conversation_key),
                )
    return True


def project_turn_safely(db, conversation_key, message_key, logger=None):
    """Project one turn in its own transaction; failures never reach the caller."""
    log = logger or _LOG
    try:
        begin_write(db)
        applied = project_turn(db, conversation_key, message_key)
        db.commit()
        return applied
    except Exception as exc:  # Progress projection must not break replies or receipts.
        try:
            db.rollback()
        except Exception:
            pass
        log.warning("RentFlow 进度自动投影失败 %s/%s：%s", conversation_key, message_key, exc)
        return False


def project_conversation(db, conversation_key, limit=500):
    """Replay unprojected turns for one conversation in version order."""
    progress = db.execute("SELECT state_version FROM rentflow_case_progress WHERE conversation_key=?",
                          (conversation_key,)).fetchone()
    projected = int(progress["state_version"]) if progress is not None else 0
    rows = db.execute(
        """SELECT message_key FROM rentflow_turns WHERE conversation_key=? AND version>?
           ORDER BY version ASC LIMIT ?""",
        (conversation_key, projected, int(limit)),
    ).fetchall()
    return sum(1 for row in rows if project_turn_safely(db, conversation_key, row["message_key"]))


def backfill_progress(db, limit=50):
    """Project RentFlow conversations whose turns are newer than their saved progress."""
    keys = db.execute(
        """SELECT t.conversation_key AS conversation_key
           FROM rentflow_turns t
           LEFT JOIN rentflow_case_progress p ON p.conversation_key=t.conversation_key
           WHERE (t.conversation_key LIKE ? OR t.conversation_key LIKE ?)
             AND NOT EXISTS (SELECT 1 FROM rental_application_cases a WHERE a.conversation_key=t.conversation_key)
           GROUP BY t.conversation_key
           HAVING MAX(p.state_version) IS NULL OR MAX(t.version)>MAX(p.state_version)
           ORDER BY MAX(t.version) ASC, t.conversation_key ASC
           LIMIT ?""",
        ('mail:%', 'case:%', int(limit)),
    ).fetchall()
    return sum(project_conversation(db, row["conversation_key"]) for row in keys)


def sync_progress(app, limit=50):
    """Run one bounded backfill batch inside the application's database context."""
    context = getattr(app, "context", None) or app.app_context
    with context():
        return backfill_progress(get_db(), limit=limit)
