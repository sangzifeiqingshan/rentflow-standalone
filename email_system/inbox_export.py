"""Resumable all-mailbox question exports processed by the background worker."""

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from email.utils import parseaddr

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from .db import begin_write, get_db
from .display_time import california_time
from .inbox import read_inbox, read_message_detail
from .inbox_summary import summarize_message
from .knowledge import has_registered_email


def start_export(database):
    """Reuse the active export so repeated clicks do not create duplicate work."""
    begin_write(database)
    active = database.execute(
        "SELECT id FROM inbox_exports WHERE status IN ('queued','running') ORDER BY created_at LIMIT 1"
    ).fetchone()
    if active:
        database.commit()
        return active["id"]
    accounts = [dict(row) for row in database.execute(
        "SELECT id,email_address FROM mail_accounts ORDER BY id"
    ).fetchall()]
    if not accounts:
        database.rollback()
        raise ValueError("请先绑定邮箱。")
    export_id = secrets.token_hex(16)
    database.execute("INSERT INTO inbox_exports(id,accounts_json) VALUES(?,?)",
                     (export_id, json.dumps(accounts)))
    database.commit()
    return export_id


def _summarize(app, account, row, validity):
    """Prepare one export row with its original message and analysis status."""
    with app.context():
        data = {"account": account["email_address"], "sender": row["sender"],
                "subject": row["subject"], "date": row["date"], "uid": row["uid"],
                "validity": validity, "questions": [], "materials": []}
        try:
            if not has_registered_email(get_db(), parseaddr(row["sender"])[1]):
                return None
            get_db().commit()
            detail = read_message_detail(app, account, row["uid"], validity)
            result = summarize_message(app, account["id"], validity, row["uid"], detail)
            # A concurrent on-screen analysis may hold the claim. Preserve the incomplete status.
            data.update(result)
        except Exception as exc:
            app.logger.warning("批量来信整理失败，账号 ID=%s，错误类型=%s", account["id"], type(exc).__name__)
            data.update(status="unavailable", message="邮件读取或整理失败")
        return data


def process_export(app):
    """Claim a page, process it outside the transaction, then advance the durable cursor."""
    from .operating_mode import local_only
    if local_only(app):return False
    with app.context():
        database = get_db()
        now = datetime.now(timezone.utc)
        begin_write(database)
        job = database.execute(
            """SELECT * FROM inbox_exports WHERE status IN ('queued','running')
               AND (claim_token='' OR claimed_at<?) ORDER BY created_at LIMIT 1""",
            ((now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"),),
        ).fetchone()
        if not job:
            database.commit()
            return False
        token = secrets.token_hex(16)
        database.execute("UPDATE inbox_exports SET status='running',claim_token=?,claimed_at=? WHERE id=?",
                         (token, now.strftime("%Y-%m-%d %H:%M:%S"), job["id"]))
        database.commit()
        accounts = json.loads(job["accounts_json"])
        selected = accounts[job["account_index"]]
        account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (selected["id"],)).fetchone()
        database.commit()
        items, older, validity = [], None, 0
        try:
            if account is None:
                raise ValueError("绑定邮箱已删除")
            rows, _, _, validity, older = read_inbox(app, account, before=job["before_uid"])
            if job["uid_validity"] is not None and job["uid_validity"] != validity:
                raise ValueError("收件箱索引在导出期间已改变")
            rows = [row for row in rows if has_registered_email(database, parseaddr(row["sender"])[1])]
            database.commit()
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="inbox-export") as executor:
                items = list(executor.map(lambda row: _summarize(app, account, row, validity), rows))
        except Exception as exc:
            app.logger.warning("批量收件导出失败，账号 ID=%s，错误类型=%s", selected["id"], type(exc).__name__)
            older = None
            items = [{"account": selected["email_address"], "sender": "", "subject": "",
                      "date": "", "uid": 0, "validity": 0, "status": "unavailable",
                      "message": "邮箱无法读取或索引已变化，请核对后重新导出", "questions": [], "materials": []}]

        begin_write(database)
        active = database.execute("SELECT claim_token FROM inbox_exports WHERE id=?", (job["id"],)).fetchone()
        if active["claim_token"] != token:
            database.rollback()
            return False
        for data in items:
            if data is None:
                continue
            database.execute(
                """INSERT INTO inbox_export_items(export_id,account_id,uid_validity,message_uid,result_json)
                   VALUES(?,?,?,?,?) ON CONFLICT(export_id,account_id,uid_validity,message_uid)
                   DO UPDATE SET result_json=excluded.result_json""",
                (job["id"], selected["id"], data["validity"], data["uid"], json.dumps(data, ensure_ascii=False)),
            )
        next_index = job["account_index"] if older is not None else job["account_index"] + 1
        database.execute(
            """UPDATE inbox_exports SET status=?,account_index=?,before_uid=?,uid_validity=?,
               claim_token='' WHERE id=?""",
            ("done" if next_index == len(accounts) else "running", next_index, older,
             validity if older is not None else None, job["id"]),
        )
        database.commit()
        return True


def export_progress(database, export_id):
    """Return counts and a download-ready flag without exposing credentials."""
    row = database.execute("SELECT * FROM inbox_exports WHERE id=?", (export_id,)).fetchone()
    if not row:
        return None
    total = database.execute("SELECT COUNT(*) AS n FROM inbox_export_items WHERE export_id=?", (export_id,)).fetchone()["n"]
    return {"id": export_id, "status": row["status"], "accounts_done": row["account_index"],
            "accounts_total": len(json.loads(row["accounts_json"])), "messages_processed": total}


def workbook_export(database, export_id):
    """Export one Chinese summary per receiving account and customer address."""
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    summary = book.create_sheet("客户问题与资料汇总")
    detail = book.create_sheet("来信明细")
    errors = book.create_sheet("未完成记录")

    def append(sheet, values, header=False):
        cells = []
        for value in values:
            text = "".join(c for c in str(value if value is not None else "") if ord(c) >= 32 or c in "\t\n\r")
            cell = WriteOnlyCell(sheet, value=text[:32767])
            cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if header:
                cell.font = Font(bold=True)
            cells.append(cell)
        sheet.append(cells)

    headings = [
        ["收件邮箱", "客户邮箱", "客户名称", "对方提出的问题", "需要我们提供的资料", "已整理来信数", "未完成来信数", "已获得的可用信息"],
        ["收件邮箱", "客户邮箱", "邮件主题（中文）", "邮件时间（加州时间）", "对方的问题", "所需资料", "依据（中文）", "邮件UID", "来源附件", "附件解析说明", "已获得的可用信息"],
        ["收件邮箱", "客户邮箱", "失败原因", "邮件UID"],
    ]
    for sheet, titles in zip((summary, detail, errors), headings):
        sheet.freeze_panes = "C2"
        for index in range(1, len(titles) + 1):
            sheet.column_dimensions[get_column_letter(index)].width = 34 if index <= 3 else 60
        append(sheet, titles, header=True)

    registered = {row["email"].strip().casefold() for row in database.execute(
        "SELECT DISTINCT email FROM knowledge_emails"
    ).fetchall()}
    groups = {}
    for row in database.execute(
        "SELECT result_json FROM inbox_export_items WHERE export_id=? ORDER BY account_id,message_uid", (export_id,),
    ):
        item = json.loads(row["result_json"])
        name, sender = parseaddr(item["sender"])
        sender = sender.strip().casefold()
        if sender not in registered:
            continue
        key = (item["account"], sender)
        group = groups.setdefault(key, {"name": name, "questions": [], "materials": [], "information": [],
                                       "ready": 0, "failed": 0})
        if item.get("status") != "ready":
            group["failed"] += 1
            append(errors, [*key, item.get("message") or "需重新整理", item["uid"]])
            continue
        attachment_warnings = item.get("attachment_warnings", [])
        if attachment_warnings:
            group["failed"] += 1
        for warning in attachment_warnings:
            append(errors, [*key, warning, item["uid"]])
        group["ready"] += 1
        questions = [q["text"] for q in item.get("questions", [])]
        materials = [q["text"] for q in item.get("materials", [])]
        for field, values in (("questions", questions), ("materials", materials),
                              ("information", [i["text"] for i in item.get("information", [])])):
            for value in values:
                if value not in group[field]:
                    group[field].append(value)
        evidence = [q.get("source", "邮件正文") + "：" + q.get("evidence_zh", "")
                    for field in ("questions", "materials", "information") for q in item.get(field, [])]
        source_labels = [q.get("source", "邮件正文") for field in ("questions", "materials", "information")
                         for q in item.get(field, [])]
        append(detail, [*key, item.get("subject_zh", "客户来信"), california_time(item["date"]),
                        "\n".join(questions) or ("已解析部分未提取到问题，请核对未完成记录" if attachment_warnings else "未提出明确问题"),
                        "\n".join(materials) or ("已解析部分未提取到资料要求，请核对未完成记录" if attachment_warnings else "未明确要求提供资料"),
                        "\n".join(dict.fromkeys(evidence)), item["uid"],
                        "\n".join(dict.fromkeys(source_labels)), "\n".join(attachment_warnings),
                        "\n".join(i["text"] for i in item.get("information", []))])
    for key, group in groups.items():
        if not group["ready"]:
            continue
        append(summary, [*key, group["name"],
                         "\n".join(group["questions"]) or ("已解析部分未提取到问题，请核对未完成记录" if group["failed"] else "未提出明确问题"),
                         "\n".join(group["materials"]) or ("已解析部分未提取到资料要求，请核对未完成记录" if group["failed"] else "未明确要求提供资料"),
                         group["ready"], group["failed"],
                         "\n".join(group["information"]) or "尚未提取到明确业务信息"])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return output
