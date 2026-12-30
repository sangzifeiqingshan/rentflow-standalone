"""Build a contact follow-up board from recorded outbound and synchronized inbound mail."""

import json
from email.utils import getaddresses, parseaddr

from .rentflow_progress import get_progress, list_events


def contact_rental_progress(database, account_id, peer, conversation_key=None):
    """Read projected cases for this exact mailbox and correspondent only."""
    from .rental_application import contact_cases
    applications = contact_cases(database, account_id, peer)
    rows = database.execute(
        """SELECT conversation_key, case_id, property_id
           FROM rentflow_case_progress
           WHERE account_id=? AND LOWER(TRIM(recipient))=?
           ORDER BY updated_at DESC, conversation_key ASC""",
        (account_id, peer.casefold()),
    ).fetchall()
    cases = [dict(row) for row in rows]
    allowed = {case['conversation_key'] for case in cases} | {case['conversation_key'] for case in applications}
    if conversation_key is not None and conversation_key not in allowed:
        return None
    if conversation_key is None and len(cases) == 1:
        conversation_key = cases[0]['conversation_key']
    legacy_keys = {case['conversation_key'] for case in cases}
    progress = get_progress(database, conversation_key=conversation_key) if conversation_key in legacy_keys else None
    if conversation_key:
        if not progress and conversation_key not in {case['conversation_key'] for case in applications}:
            return None
        if progress:
            owner = progress['progress']
            if owner['account_id'] != account_id or owner['recipient'].strip().casefold() != peer.casefold():
                return None
    from .rental_board import application_board
    selected=next((c for c in applications if c['conversation_key']==conversation_key),None)
    if selected is None and conversation_key is None and applications:selected=applications[0]
    board=application_board(database,selected) if selected else None
    board_cases=[{'conversation_key':c['conversation_key'],'case_id':str(c['id']),'property_id':c['office_reference'] or c['property_id']} for c in applications]
    board_keys={c['conversation_key'] for c in board_cases}
    board_cases.extend(c for c in cases if c['conversation_key'] not in board_keys)
    return {
        'rental_board_cases':board_cases,
        'rental_application_progress':board,
        'rental_progress_cases': cases,
        'rental_progress': progress,
        'rental_progress_events': list_events(database, conversation_key) if progress else [],
        'rental_application_cases': applications,
    }


def follow_up_contacts(database, received_only=False):
    """Group messages by the bound account and registered correspondent."""
    registered = {r["email"].strip().casefold() for r in database.execute(
        "SELECT DISTINCT email FROM knowledge_emails"
    ).fetchall()}
    from .rental_requirements import enabled
    normalize_peer = lambda email: email
    if enabled():
        from .rental_contacts import list_contacts
        from .rental_autonomy import enabled as autonomous_enabled
        from functools import lru_cache
        autonomous=autonomous_enabled()
        links={r['alias']:dict(r) for r in database.execute('SELECT * FROM rental_contact_links')}
        @lru_cache(maxsize=16384)
        def normalize_peer(email):
            email=str(email or '').strip().lower();seen=set()
            while email in links and email not in seen:
                seen.add(email);row=links[email]
                if autonomous and row['source']!='operator' and row['account_id'] and row['thread_key']:break
                email=row['canonical']
            return email
        registered = {normalize_peer(email) for email in registered}
        registered |= {row['email'] for row in list_contacts(database) if row['active']}
    accounts = {r["id"]: dict(r) for r in database.execute(
        "SELECT id,label,email_address FROM mail_accounts"
    ).fetchall()}
    groups = {}

    def group_for(account_id, peer):
        account = accounts[account_id]
        return groups.setdefault((account_id, peer), {
            "account_id": account_id, "account": account["email_address"], "peer": peer,
            "sent": [], "replies": [], "questions": [], "materials": [], "information": [],
            "latest_sent": "", "latest_reply": "", "unprocessed": False, "warnings": [],
        })

    # Later synchronization replaces earlier extraction for the same IMAP message.
    latest = {}
    for row in database.execute(
        """SELECT i.account_id,i.uid_validity,i.message_uid,i.result_json
           FROM inbox_export_items i JOIN inbox_exports e ON e.id=i.export_id
           ORDER BY e.created_at DESC,e.id DESC"""
    ):
        key = (row["account_id"], row["uid_validity"], row["message_uid"])
        latest.setdefault(key, dict(row))
    # Show newly synchronized replies immediately, before model extraction finishes.
    for row in database.execute("SELECT account_id,uid_validity,message_uid,result_json FROM inbox_sync_messages"):
        key = (row["account_id"], row["uid_validity"], row["message_uid"])
        latest.setdefault(key, dict(row))
    # On-screen extractions may be newer than a completed bulk export.
    summaries = {
        (r["account_id"], r["uid_validity"], r["message_uid"]): json.loads(r["result_json"])
        for r in database.execute("SELECT * FROM inbox_summaries WHERE result_json<>''").fetchall()
    }
    for key, result in summaries.items():
        if result.get("sender") and key not in latest:
            latest[key] = {"account_id": key[0], "result_json": json.dumps(result)}
    for key, row in latest.items():
        if row["account_id"] not in accounts:
            continue
        item = {**json.loads(row["result_json"]), "uid": key[2], "validity": key[1]}
        peer = normalize_peer(parseaddr(item.get("sender", ""))[1].casefold())
        if peer not in registered:
            continue
        if key in summaries:
            item.update(summaries[key], status="ready")
        item.update(uid=key[2], validity=key[1])
        group = group_for(row["account_id"], peer)
        group["replies"].append(item)
        group["latest_reply"] = max(group["latest_reply"], item.get("date") or "")
        if item.get("status") != "ready" or "information" not in item:
            group["unprocessed"] = True
        for field in ("questions", "materials", "information"):
            for fact in item.get(field, []):
                enriched = {**fact, "date": item.get("date") or ""}
                if not any(f["text"] == fact["text"] for f in group[field]):
                    group[field].append(enriched)
        group["warnings"].extend(item.get("attachment_warnings", []))
    received_pairs=set(groups)
    if received_only and not received_pairs:return []
    account_ids=sorted({key[0]for key in received_pairs}) if received_only else []
    sent_filter=('WHERE account_id IN ('+','.join('?'for _ in account_ids)+')') if received_only else ''
    sent_args=tuple(account_ids)
    for row in database.execute(
        f"""SELECT id,account_id,recipients,subject,body,status,created_at,sent_at,scheduled_at,account_pool
           FROM mail_jobs {sent_filter} ORDER BY id DESC""",sent_args
    ):
        if row["account_id"] not in accounts:
            continue
        peers = {normalize_peer(email.casefold()) for _, email in getaddresses([row["recipients"]])}
        for peer in peers & registered:
            if received_only and (row["account_id"],peer) not in received_pairs:continue
            group = group_for(row["account_id"], peer)
            group["sent"].append(dict(row))
            group["latest_sent"] = max(group["latest_sent"], row["sent_at"] or "")

    for group in groups.values():
        group["reply_count"] = len(group["replies"])
        group["state"] = "replied" if group["replies"] else "waiting" if group["latest_sent"] else "unsent"
        group["information_state"] = "yes" if group["information"] else (
            "unknown" if group["unprocessed"] or group["warnings"] or not group["replies"] else "no"
        )
        group["replies"].sort(key=lambda r: (r.get("date") or "", r["uid"]), reverse=True)
    return sorted(groups.values(), key=lambda g: max(g["latest_sent"], g["latest_reply"]), reverse=True)
