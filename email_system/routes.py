"""Web pages and authenticated integration endpoints."""

import imaplib
import json
import hashlib
import re
import secrets
import sqlite3
import psycopg
from .events import webhook_target
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from werkzeug.exceptions import RequestEntityTooLarge

from fastapi import APIRouter
from .runtime import current_runtime
from .http_api import (abort, flash, redirect, request, jsonify, send_file, session, url_for, http_endpoint)


from .account_import import MAX_IMPORT_ACCOUNTS, check_account, parse_account_file
from .account_audit import LOCK_MESSAGE, additions_locked, record_source
from .contact_timezone import (estimate_contact_timezone, next_working_window, timezone_preview, working_hours_config)
from .worker import job_timezone, merge_work_clock
from .db import begin_write, get_db
from .external_mail import MAX_ATTACHMENTS, MAX_OUTBOUND_ATTACHMENTS_BYTES, store_attachment
from .inbox import read_attachment, read_inbox, read_message_detail
from .inbox_summary import summarize_message
from .inbox_export import start_export, export_progress, workbook_export
from .follow_up import contact_rental_progress, follow_up_contacts
from .limits import recipient_deadline, recipient_key
from .mailer import MailValidationError, parse_addresses
from .knowledge import lookup as lookup_knowledge
from .knowledge import backup_knowledge, generate_email_body, import_knowledge, parse_knowledge_file, render_personalized
from .security import csrf_token, encrypt_secret, hash_password, validate_csrf, verify_password
from .rentflow import configured as rentflow_configured, get_case as get_rentflow_case
from .rentflow_progress import (
    ProgressConflict, ProgressError, ProgressNotFound,
    apply_turn as apply_progress_turn, get_progress, list_events as list_progress_events,
    update_artifact,
)
from .rentflow_agent.prompt_guard import guard_note
from .rentflow_agent.service import opening_for_mail, opening_message
from .scheduled_inquiry import inquiry_settings
from .mail_history import inbound_context, customer_history, sent_history
from .web_page import render_page as render_template

router = APIRouter()
PREVIEW_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 900


@router.api_route('/reply-knowledge', methods=['GET', 'POST'])
@http_endpoint
def reply_knowledge():
    """Manage independent reply references using the existing login and CSRF checks."""
    if not session.get('authenticated'):
        return redirect(url_for('main.login'))
    from .reply_knowledge import validate_entry, parse_import
    database = get_db()
    if request.method == 'POST':
        try:
            action = request.form.get('action', 'save')
            if action == 'import':
                upload = request.files.get('file')
                if upload is None or not upload.filename:
                    raise ValueError('请选择导入文件')
                entries = parse_import(upload)
            elif action == 'save':
                entries = [validate_entry({**request.form, 'enabled': request.form.get('enabled', '0')})]
            elif action != 'delete':
                raise ValueError('无效操作')
            record_id = request.form.get('id', '')
            if record_id and not record_id.isdecimal():
                raise ValueError('无效记录编号')
            begin_write(database)
            if action == 'delete':
                database.execute('DELETE FROM reply_knowledge WHERE id=?', (record_id,))
            else:
                for entry in entries:
                    values = tuple(entry[k] for k in ('title', 'question', 'answer', 'category', 'enabled'))
                    if action == 'save' and record_id:
                        database.execute('UPDATE reply_knowledge SET title=?,question=?,answer=?,category=?,enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?', (*values, record_id))
                    else:
                        duplicate = database.execute('SELECT id FROM reply_knowledge WHERE title=? AND question=? AND answer=? AND category=? AND enabled=?', values).fetchone()
                        if not duplicate:
                            database.execute('INSERT INTO reply_knowledge(title,question,answer,category,enabled) VALUES(?,?,?,?,?)', values)
            database.commit()
            flash('内部知识库已更新；新回复将使用最新启用内容，已有回复不重发。', 'success')
            return redirect(url_for('main.reply_knowledge'), code=303)
        except ValueError as exc:
            database.rollback()
            flash(str(exc), 'error')
    total = database.execute('SELECT COUNT(*) AS n FROM reply_knowledge').fetchone()['n']
    pages = max(1, (total + 49) // 50)
    page = max(1, min(request.args.get('page', 1, type=int), pages))
    rows = database.execute('SELECT * FROM reply_knowledge ORDER BY id DESC LIMIT 50 OFFSET ?', ((page-1)*50,)).fetchall()
    return render_template('reply_knowledge.html', rows=rows, page=page, pages=pages, total=total)


def login_required(view):
    """限制页面只能由已登录管理员访问。"""
    @wraps(view)
    def wrapped(**kwargs):
        """检查会话后调用被装饰的页面函数。"""
        if not session.get("authenticated"):
            return redirect(url_for("main.login"))
        return view(**kwargs)

    return wrapped


def template_helpers():
    """向模板注入时间转换和状态名称辅助函数。"""
    def local_time(value):
        """把 UTC 数据库时间转换为配置的本地时区。"""
        if not value:
            return "—"
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        try:
            zone = ZoneInfo(current_runtime.config["APP_TIMEZONE"])
        except ZoneInfoNotFoundError:
            zone = timezone.utc
        return parsed.astimezone(zone).strftime("%Y-%m-%d %H:%M")

    return {"csrf_token": csrf_token, "local_time": local_time, "knowledge_upload_limit": _knowledge_upload_limit(),
            "app_timezone": current_runtime.config["APP_TIMEZONE"], "status_names": {
        "queued": "等待发送", "sending": "发送中", "sent": "SMTP 已接收",
        "failed": "发送失败", "cancelled": "已取消",
    }}


def protect_forms():
    """为浏览器 POST 表单执行 CSRF 校验。"""
    if request.method == "POST" and request.endpoint == "main.knowledge" and session.get("authenticated"):
        # The CSRF check reads the multipart body before the view runs.
        request.max_content_length = current_runtime.config["KNOWLEDGE_MAX_CONTENT_LENGTH"]
    from .http_api import machine_endpoint
    if request.method == "POST" and not machine_endpoint(request.path):
        validate_csrf()


def upload_too_large(error):
    """Explain over-limit knowledge requests in the browser or integration API."""
    if request.endpoint not in ("main.knowledge", "main.integration_knowledge_import"):
        return error
    if request.endpoint == "main.knowledge" and not session.get("authenticated"):
        return redirect(url_for("main.login"), code=303)
    limit = current_runtime.config["KNOWLEDGE_MAX_CONTENT_LENGTH"]
    message = f"本次房源导入超过 {_knowledge_upload_limit()} 或文件数过多。请拆成多批，后续批次选择追加导入。"
    if request.endpoint == "main.integration_knowledge_import":
        return jsonify({"error": message, "max_request_bytes": limit}), 413
    flash(message, "error")
    return redirect(url_for("main.knowledge"), code=303)


def _knowledge_upload_limit():
    """Format the configured upload cap for browser messages."""
    limit = current_runtime.config["KNOWLEDGE_MAX_CONTENT_LENGTH"]
    if limit >= 1024 ** 3:
        return f"{limit / 1024 ** 3:g} GB"
    return f"{limit / 1024 ** 2:g} MB"


def security_headers(response):
    """添加通用浏览器安全响应头，降低点击劫持和 MIME 嗅探风险。"""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if current_runtime.config.get("SESSION_COOKIE_SECURE"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def integration_required(view):
    """使用 X-API-Key 校验机器间接口请求。"""
    """Authenticate machine-to-machine integration requests with an API key."""
    @wraps(view)
    def wrapped(**kwargs):
        """验证 API Key 后调用被装饰的接口函数。"""
        configured = current_runtime.config.get("INTEGRATION_API_KEY", "")
        supplied = request.headers.get("X-API-Key", "")
        if not configured or not supplied or not secrets.compare_digest(supplied, configured):
            return jsonify({"error": "integration authentication required"}), 401
        return view(**kwargs)
    return wrapped


def _integration_idempotency(database, endpoint, key, payload_hash):
    """Return a cached integration response or reject key reuse with new content."""
    if not key:
        return None
    row = database.execute(
        "SELECT payload_hash,response_json FROM integration_requests WHERE idempotency_key=? AND endpoint=?",
        (key, endpoint),
    ).fetchone()
    if not row:
        return None
    if row["payload_hash"] != payload_hash:
        return jsonify({"error": "Idempotency-Key 已用于其他内容"}), 409
    return jsonify(json.loads(row["response_json"])), 202


def _store_integration_response(database, endpoint, key, payload_hash, result):
    """Persist a successful integration response for safe request replay."""
    if key:
        database.execute(
            "INSERT INTO integration_requests(idempotency_key,endpoint,payload_hash,response_json) VALUES(?,?,?,?)",
            (key, endpoint, payload_hash, json.dumps(result, ensure_ascii=False)),
        )


def _integration_send_rate_limited(database):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent = database.execute(
        "SELECT COUNT(*) AS n FROM integration_send_audit WHERE created_at>?", (cutoff,),
    ).fetchone()["n"]
    return recent >= current_runtime.config["INTEGRATION_SEND_REQUESTS_PER_MINUTE"]


def setting(key):
    """读取 settings 表中的单个配置值。"""
    row = get_db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


@router.api_route("/setup", methods=("GET", "POST"))
@http_endpoint
def setup():
    """完成首次管理员密码初始化。"""
    if setting("admin_password"):
        return redirect(url_for("main.login"))
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if len(password) < 8:
            flash("管理员密码至少需要 8 位", "error")
        elif password != confirm:
            flash("两次输入的密码不一致", "error")
        else:
            database = get_db()
            database.execute(
                "INSERT INTO settings(key, value) VALUES('admin_password', ?)",
                (hash_password(password),),
            )
            database.commit()
            flash("初始化完成，请登录", "success")
            return redirect(url_for("main.login"))
    return render_template("setup.html")


@router.api_route("/login", methods=("GET", "POST"))
@http_endpoint
def login():
    """处理管理员登录并创建认证会话。"""
    password_hash = setting("admin_password")
    if not password_hash:
        return redirect(url_for("main.setup"))
    if session.get("authenticated"):
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        database = get_db()
        client_key = request.remote_addr or "unknown"
        now = datetime.now(timezone.utc)
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        lock_until = now + timedelta(seconds=LOGIN_LOCK_SECONDS)
        database.execute("BEGIN IMMEDIATE")
        attempt = database.execute("SELECT * FROM login_attempts WHERE client_key=?", (client_key,)).fetchone()
        if attempt and attempt["locked_until"] and attempt["locked_until"] > now_text:
            database.commit()
            flash("登录失败次数过多，请 15 分钟后重试", "error")
            return render_template("login.html"), 429
        valid = verify_password(password_hash, request.form.get("password", ""))
        if valid:
            database.execute("DELETE FROM login_attempts WHERE client_key=?", (client_key,))
            database.commit()
            session.clear()
            session["authenticated"] = True
            flash("登录成功", "success")
            return redirect(url_for("main.dashboard"))
        failures = (attempt["failures"] if attempt else 0) + 1
        locked = lock_until.strftime("%Y-%m-%d %H:%M:%S") if failures >= LOGIN_MAX_FAILURES else None
        database.execute(
            "INSERT OR REPLACE INTO login_attempts(client_key,failures,locked_until) VALUES(?,?,?)",
            (client_key, failures, locked),
        )
        database.commit()
        flash("密码错误", "error")
    return render_template("login.html")


@router.post("/logout")
@http_endpoint
def logout():
    """清除当前管理员会话。"""
    session.clear()
    return redirect(url_for("main.login"))


@router.api_route("/")
@http_endpoint
@login_required
def dashboard():
    """显示发送统计、发件邮箱和最近任务。"""
    database = get_db()
    from .overview import cards
    from .launch_campaign import summary as campaign_summary
    from .daily_outreach import summary as daily_summary
    from .overview_dashboard import dashboard as dashboard_summary
    counts = {
        row["status"]: row["count"]
        for row in database.execute(
            "SELECT status, COUNT(*) AS count FROM mail_jobs GROUP BY status"
        ).fetchall()
    }
    accounts = database.execute("SELECT * FROM mail_accounts ORDER BY id DESC").fetchall()
    jobs = database.execute(
        """SELECT j.*, a.label AS account_label FROM mail_jobs j
           JOIN mail_accounts a ON a.id=j.account_id WHERE j.status<>'cancelled' ORDER BY j.id DESC LIMIT 12"""
    ).fetchall()
    knowledge_count = database.execute("SELECT COUNT(*) AS count FROM knowledge_records").fetchone()["count"]
    auto_reply_count = database.execute("SELECT COUNT(*) AS count FROM auto_reply_messages WHERE status='replied'").fetchone()["count"]
    auto_reply_setting = database.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
    auto_reply_enabled = (auto_reply_setting["value"] == "1") if auto_reply_setting else current_runtime.config.get("AUTO_REPLY_ENABLED", False)
    work_hours_setting = database.execute("SELECT value FROM settings WHERE key='work_hours_send_enabled'").fetchone()
    work_hours_enabled = (work_hours_setting["value"] == "1") if work_hours_setting else current_runtime.config.get("MAIL_WORK_HOURS_ENABLED", True)
    scheduled_enabled, scheduled_account = inquiry_settings(database)
    scheduled_sender = next((account["email_address"] for account in accounts if account["id"] == scheduled_account), "")
    work_start, work_end = working_hours_config(current_runtime.config)
    campaign = campaign_summary(database)
    overview = dashboard_summary(database, scheduled_enabled=scheduled_enabled,
                                 auto_reply_enabled=auto_reply_enabled, campaign=campaign)
    return render_template("dashboard.html", counts=counts, accounts=accounts, jobs=jobs,
                           overview_cards=cards(database), overview=overview,
                           launch_campaign=campaign,daily_outreach=daily_summary(database),send_timezone=current_runtime.config.get('RENTAL_SEND_TIMEZONE',''),
                           knowledge_count=knowledge_count, auto_reply_enabled=auto_reply_enabled,
                           auto_reply_count=auto_reply_count,
                           work_hours_enabled=work_hours_enabled,
                           work_hours_start=work_start, work_hours_end=work_end,
                           scheduled_enabled=scheduled_enabled, scheduled_account=scheduled_account,
                           scheduled_sender=scheduled_sender)


@router.get('/operation-logs')
@http_endpoint
@login_required
def operation_logs_page():
    from .operation_logs import page
    from .daily_outreach import summary
    from .launch_campaign import current
    db=get_db()
    return render_template('operation_logs.html',**page(db,request.args.get('page',1,type=int),request.args.get('category','all')),daily=summary(db),campaign=current(db))


@router.get('/overview/replies/{reply_id:int}/detail')
@http_endpoint
@login_required
def overview_reply_detail(reply_id):
    from .reply_details import read_detail
    try:result=read_detail(current_runtime._get_current_object(),reply_id)
    except LookupError:abort(404)
    return jsonify(result),200,{'Cache-Control':'no-store'}


@router.get('/overview/{metric}')
@http_endpoint
@login_required
def overview_detail(metric):
    from .overview import details
    from .overview_dashboard import METRICS as dashboard_metrics, details as dashboard_details
    try:
        if metric in dashboard_metrics:
            data=dashboard_details(get_db(),metric,request.args.get('q',''),request.args.get('page',1,type=int),day=request.args.get('date') or None)
        else:
            data=details(get_db(),metric,request.args.get('q',''),request.args.get('page',1,type=int),reply_view=request.args.get('view','useful'))
    except ValueError:
        abort(404)
    return render_template('overview_detail.html',**data)


@router.post("/scheduled-inquiries/toggle")
@http_endpoint
@login_required
def scheduled_inquiries_toggle():
    """Enable or pause automatic outreach without changing other sending modes."""
    database = get_db()
    enabled = request.form.get("enabled") == "1"
    chosen = 0  # Automatic outreach always uses every bound sender.
    start, end = working_hours_config(current_runtime.config)
    begin_write(database)
    old=database.execute("SELECT value FROM settings WHERE key='scheduled_inquiry_enabled'").fetchone()
    if enabled:
        from .launch_campaign import current as launch_current,assert_clean_queue
        campaign=launch_current(database)
        if current_runtime.config.get('RENTAL_LAUNCH_REQUIRED'):
            try:
                if not campaign or campaign['status'] in ('paused','expired'):raise ValueError('首轮活动尚未准备好或已暂停')
                assert_clean_queue(database,campaign)
            except ValueError as exc:
                database.rollback();flash(str(exc),'error');return redirect(url_for('main.dashboard'))
        account = None if not 0 <= chosen < 2**63 else database.execute(
            "SELECT id FROM mail_accounts WHERE ?=0 OR id=? ORDER BY id LIMIT 1", (chosen, chosen),
        ).fetchone()
        if not account or start >= end:
            database.rollback()
            flash("请确认有可用的发件邮箱，并且工作时段的结束时间晚于开始时间。", "error")
            return redirect(url_for("main.dashboard"))
        database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scheduled_inquiry_account',?)",
                         (str(chosen),))
    database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scheduled_inquiry_enabled',?)",
                     ("1" if enabled else "0",))
    database.execute("INSERT INTO rental_events(kind,actor,payload_json) VALUES('scheduled_inquiry_toggle','browser',?)",
                     (json.dumps({'before':old['value'] if old else None,'after':'1' if enabled else '0'}),))
    database.commit()
    flash("定时自动发送已开启" if enabled else "定时自动发送已暂停", "success")
    return redirect(url_for("main.dashboard"))


@router.post("/work-hours/toggle")
@http_endpoint
@login_required
def work_hours_toggle():
    """保存前端"按收件人工作时间发送"开关状态。"""
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(current_runtime.config):
        flash('发送时间固定为加州工作日08:00–18:00，不支持关闭。','info')
        return redirect(url_for('main.dashboard'))
    enabled = "1" if request.form.get("enabled") == "1" else "0"
    database = get_db()
    database.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('work_hours_send_enabled', ?)", (enabled,))
    database.commit()
    flash("工作时间限制已开启：仅在工作时间发送" if enabled == "1" else "工作时间限制已关闭：随时发送", "success")
    return redirect(url_for("main.dashboard"))


@router.post("/auto-reply/toggle")
@http_endpoint
@login_required
def auto_reply_toggle():
    """保存前端自动回复开关状态。"""
    enabled = "1" if request.form.get("enabled") == "1" else "0"
    database = get_db()
    database.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('auto_reply_enabled', ?)", (enabled,))
    database.commit()
    flash("自动回复已开启" if enabled == "1" else "自动回复已暂停", "success")
    return redirect(url_for("main.dashboard"))


@router.post("/auto-reply/logs/{message_id:int}/state")
@http_endpoint
@login_required
def reply_state(message_id):
    """对原发件账号和会话生效，恢复未投递的待重试邮件。"""
    state = request.form.get("state")
    if state not in ("paused","handoff","waiting_customer"):
        return "无效状态",400
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT account_id,thread_key FROM auto_reply_messages WHERE id=?", (message_id,)).fetchone()
    if row:
        args = (row["account_id"],row["thread_key"])
        if state == "waiting_customer" and db.execute("""SELECT 1 FROM auto_reply_messages WHERE
                account_id=? AND thread_key=? AND status='processing'""",args).fetchone():
            flash("当前邮件仍在处理，完成后再恢复","error")
        else:
            db.execute("""UPDATE auto_reply_threads SET state=?,manual_handoff=?,pending_id='',updated_at=CURRENT_TIMESTAMP
                WHERE account_id=? AND thread_key=? AND peer<>''""", (state, int(state == "handoff"), *args))
            if state == "waiting_customer":
                from .auto_reply import resume_pending_replies
                resume_pending_replies(db, *args)
            else:
                db.execute("""UPDATE auto_reply_messages SET status='ignored',next_retry_at=NULL,
                    error_message='会话状态已人工调整' WHERE account_id=? AND thread_key=? AND status='retrying'""",args)
            flash("已更新会话状态，已提交给 SMTP 的邮件无法撤回","success")
    db.commit()
    return redirect(url_for("main.auto_reply_logs"))


def _guard_notes(rows):
    """Map each auto-reply log row id to the stored de-AI guard note of that reply.

    The full run_turn decision, including the guard report, is kept in
    evidence_json; rows without one simply get no note.
    """
    notes = {}
    for row in rows:
        try:
            decision = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            decision = {}
        note = guard_note(decision.get("ai_style")) if isinstance(decision, dict) else ""
        if note:
            notes[row["id"]] = note
    return notes


@router.get("/auto-reply/logs")
@http_endpoint
@login_required
def auto_reply_logs():
    """Show one current row per registered customer, retaining per-message audit records."""
    database = get_db()
    query = """WITH latest AS (
               SELECT LOWER(TRIM(sender)) AS sender, MAX(id) AS latest_id
               FROM auto_reply_messages GROUP BY LOWER(TRIM(sender))
           ), rounds AS (
               SELECT LOWER(TRIM(peer)) AS sender, SUM(reply_count) AS reply_count
               FROM auto_reply_threads GROUP BY LOWER(TRIM(peer))
           )
           SELECT m.*, a.email_address AS receiving_account,
                  t.peer AS thread_peer, COALESCE(t.state, 'new') AS thread_state,
                  COALESCE(rounds.reply_count, 0) AS thread_reply_count
           FROM auto_reply_messages m
           JOIN latest ON latest.latest_id=m.id
           JOIN mail_accounts a ON a.id=m.account_id
           LEFT JOIN rounds ON rounds.sender=latest.sender
           LEFT JOIN auto_reply_log_visibility v ON v.sender=latest.sender
           LEFT JOIN auto_reply_threads t ON t.account_id=m.account_id AND t.thread_key=m.thread_key
           WHERE EXISTS (SELECT 1 FROM knowledge_emails e
                         WHERE LOWER(TRIM(e.email))=LOWER(TRIM(m.sender)))
             AND m.id>COALESCE(v.hidden_through_id, 0)
           """
    from .rental_requirements import enabled as rental_enabled
    if rental_enabled(current_runtime.config):
        query=query.replace("WHERE EXISTS (SELECT 1 FROM knowledge_emails e\n                         WHERE LOWER(TRIM(e.email))=LOWER(TRIM(m.sender)))", "WHERE (EXISTS (SELECT 1 FROM knowledge_emails e WHERE LOWER(e.email)=LOWER(m.sender)) OR EXISTS (SELECT 1 FROM rental_contacts c WHERE c.email=LOWER(m.sender) AND c.active=1) OR EXISTS (SELECT 1 FROM rental_contact_links l WHERE l.alias=LOWER(m.sender)))")
    total = database.execute('SELECT COUNT(*) AS n FROM (' + query + ') visible').fetchone()['n']
    pages = max(1, (total + 49) // 50)
    page = max(1, min(request.args.get('page', 1, type=int), pages))
    rows = database.execute(query + ' ORDER BY m.id DESC LIMIT 50 OFFSET ?', ((page - 1) * 50,)).fetchall()
    return render_template("auto_reply_logs.html", logs=rows, page=page, pages=pages, total=total, guard_notes=_guard_notes(rows)), 200, {'Cache-Control': 'no-store'}


@router.post('/auto-reply/logs/{message_id:int}/retry')
@http_endpoint
@login_required
def auto_reply_retry(message_id):
    """Explicitly grant one new bounded retry round without sending in the request."""
    from .auto_reply import RESUMED_REPLY
    from .model_recovery import recover_failed_replies
    database = get_db()
    begin_write(database)
    row = database.execute('SELECT account_id FROM auto_reply_messages WHERE id=?', (message_id,)).fetchone()
    if row is None:
        database.rollback()
        abort(404)
    count = recover_failed_replies(current_runtime, database, row['account_id'], RESUMED_REPLY, message_id=message_id)
    database.commit()
    if count:
        flash('已加入新一轮重试，后台按自动回复开关、账号额度及原重试上限处理。', 'success')
    else:
        flash('未重复建任务。请确认邮件尚未成功投递、当前没有处理任务，并先恢复已暂停的会话。投递结果待确认的邮件需先核对。', 'error')
    return redirect(url_for('main.auto_reply_logs', page=max(1, request.form.get('page', 1, type=int))))


@router.get("/inbox")
@http_endpoint
@login_required
def inbox():
    """Browse a selected account's inbox without running the reply workflow."""
    database = get_db()
    accounts = database.execute("SELECT id,label,email_address FROM mail_accounts ORDER BY id").fetchall()
    account_id = request.args.get("account_id", type=int)
    if "account_id" in request.args and (account_id is None or not 1 <= account_id < 2**63):
        abort(404)
    account = None
    if account_id is not None:
        account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
        if not account:
            abort(404)
    before, uid, validity = (request.args.get(key, type=int) for key in ("before", "uid", "validity"))
    if any(value is not None and not 1 <= value < 2**32 for value in (before, uid, validity)):
        abort(400)
    rows, detail, detail_error, current_validity, older = [], None, "", None, None
    load_error = ""
    if account:
        database.commit()
        try:
            reader=(current_runtime.config.get('DEMO_INBOX_READER') if current_runtime.config.get('DEMO_MODE') else None) or read_inbox
            rows, detail, detail_error, current_validity, older = reader(
                current_runtime, account, before=before, uid=uid, validity=validity,
            )
        except (imaplib.IMAP4.error, OSError, ValueError, RuntimeError) as exc:
            current_runtime.logger.warning("收件箱读取失败，账号 ID=%s，错误类型=%s", account_id, type(exc).__name__)
            load_error = "无法读取此邮箱，请检查该邮箱的 IMAP 地址、端口、授权和网络后重试。"
    linked_mail = inbound_context(database, account_id, detail) if detail else None
    return render_template(
        "inbox.html", accounts=accounts, account_id=account_id, rows=rows, detail=detail,
        linked_mail=linked_mail,
        detail_error=detail_error, load_error=load_error, before=before, older=older, validity=current_validity,
        latest_export=database.execute("SELECT id FROM inbox_exports ORDER BY created_at DESC,id DESC LIMIT 1").fetchone(),
    ), 200, {"Cache-Control": "no-store"}


@router.get('/auto-reply/logs/{message_id:int}/history')
@http_endpoint
@login_required
def auto_reply_history(message_id):
    """Display actual incoming and outgoing content for a registered customer only."""
    from .knowledge import has_registered_email
    db = get_db()
    record = db.execute('SELECT sender FROM auto_reply_messages WHERE id=?', (message_id,)).fetchone()
    if not record or not has_registered_email(db, record['sender']):
        abort(404)
    sender = record['sender'].strip().lower()
    rows, page, pages = customer_history(db, sender, request.args.get('page', 1, type=int))
    return render_template('reply_history.html', sender=sender, rows=rows, page=page,
                           pages=pages, message_id=message_id, guard_notes=_guard_notes(rows)), 200, {'Cache-Control': 'no-store'}


@router.get('/inbox/sent')
@http_endpoint
@login_required
def inbox_sent():
    """Browse database-recorded sent messages without accessing or changing the mailbox."""
    db = get_db()
    accounts = db.execute('SELECT id,email_address FROM mail_accounts ORDER BY id').fetchall()
    account_id = request.args.get('account_id', type=int)
    if 'account_id' in request.args and (account_id is None or account_id <= 0 or account_id >= 2**63):
        abort(400)
    if account_id is None and accounts:
        account_id = accounts[0]['id']
    account = next((row for row in accounts if row['id'] == account_id), None)
    if account_id is not None and not account:
        abort(404)
    rows, page, pages = sent_history(db, account_id, request.args.get('page', 1, type=int)) if account else ([], 1, 1)
    return render_template('inbox_sent.html', accounts=accounts, account=account, rows=rows,
                           page=page, pages=pages), 200, {'Cache-Control': 'no-store'}


@router.post("/inbox/exports")
@http_endpoint
@login_required
def inbox_export_start():
    """Create one all-mailbox export for background execution."""
    if not current_runtime.config.get("LLM_API_KEY"):
        flash("请先配置大模型接口。", "error")
        return redirect(url_for("main.inbox"), code=303)
    try:
        start_export(get_db())
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.inbox"), code=303)


@router.get("/inbox/follow-up")
@http_endpoint
@login_required
def inbox_follow_up():
    """Show extraction results only for account/contact pairs with received replies."""
    database = get_db()
    from .inbox_review import page as mail_review
    review=mail_review(database,request.args.get('view','useful'),request.args.get('q',''),request.args.get('page',1,type=int),request.args.get('account_id',type=int))
    contacts = [contact for contact in follow_up_contacts(database, received_only=True) if contact["state"] == "replied"]
    counts = {state: sum(c["state"] == state for c in contacts) for state in ("replied", "waiting", "unsent")}
    counts["useful"] = sum(c["information_state"] == "yes" for c in contacts)
    chosen = request.args.get("account_id", type=int)
    state = "replied"
    useful = request.args.get("information", "")
    search = request.args.get("q", "").strip().casefold()[:200]
    filtered = [c for c in contacts if (not chosen or c["account_id"] == chosen)
                and (not state or c["state"] == state)
                and (not useful or c["information_state"] == useful)
                and (not search or search in c["peer"].casefold() or search in c["account"].casefold())]
    pages = max(1, (len(filtered) + 49) // 50)
    page = max(1, min(request.args.get("page", 1, type=int), pages))
    return render_template(
        "follow_up.html",mail_review=review, contacts=filtered[(page - 1) * 50:page * 50], counts=counts, page=page, pages=pages,
        account_id=chosen, state=state, information=useful, search=request.args.get("q", "")[:200],
        result_count=len(filtered),
        sync_pending=database.execute("SELECT COUNT(*) AS n FROM inbox_sync_messages WHERE status IN ('queued','processing','retrying')").fetchone()["n"],
        sync_failed=database.execute("SELECT COUNT(*) AS n FROM inbox_sync_messages WHERE status='failed'").fetchone()["n"],
        sync_errors=database.execute("SELECT COUNT(*) AS n FROM inbox_sync_state WHERE error_message<>''").fetchone()["n"],
        accounts=database.execute("SELECT id,email_address FROM mail_accounts ORDER BY id").fetchall(),
        latest_export=database.execute("SELECT id,status,created_at FROM inbox_exports ORDER BY created_at DESC,id DESC LIMIT 1").fetchone(),
    ), 200, {"Cache-Control": "no-store"}


@router.get('/rental-applications')
@http_endpoint
@login_required
def rental_applications():
    from .rental_autonomy import enabled
    if enabled():return redirect('/rental-work?view=applications')
    from .rental_application import application_queue
    return render_template('rental_applications.html', applications=application_queue(get_db())), 200


@router.post('/rental-applications/{case_id:int}/claim')
@http_endpoint
@login_required
def rental_application_claim(case_id):
    from .rental_autonomy import enabled
    if enabled():return jsonify(error='当前为全自动流程，不需要人工认领申请'),400
    from .rental_application import claim
    from .rental_requirements import RequirementsError
    database = get_db()
    begin_write(database)
    try:
        claim(database, case_id, request.form.get('owner'), request.form.get('note', ''))
        database.commit()
    except LookupError:
        database.rollback()
        abort(404)
    except RequirementsError as exc:
        database.rollback()
        return jsonify(error=str(exc)), 400
    except Exception:
        database.rollback()
        raise
    return redirect(url_for('main.rental_applications'))


@router.get('/inbox/follow-up/{account_id:int}/{peer}')
@http_endpoint
@login_required
def inbox_follow_up_detail(account_id, peer):
    """Read the stored contact dashboard without polling or model calls."""
    database = get_db()
    contact = next((c for c in follow_up_contacts(database, received_only=True)
                    if c['account_id'] == account_id and c['peer'] == peer.casefold()
                    and c['state'] == 'replied'), None)
    if contact is None:
        abort(404)
    progress = contact_rental_progress(database, account_id, contact['peer'], request.args.get('conversation_key'))
    if progress is None:
        abort(404)
    return render_template('follow_up_detail.html', contact=contact, **progress), 200, {'Cache-Control': 'no-store'}


@router.get("/inbox/exports/{export_id}")
@http_endpoint
@login_required
def inbox_export_status(export_id):
    """Expose progress for the authenticated inbox screen."""
    status = export_progress(get_db(), export_id)
    if status is None:
        abort(404)
    return jsonify(status), 200, {"Cache-Control": "no-store"}


@router.get("/inbox/exports/{export_id}/download")
@http_endpoint
@login_required
def inbox_export_download(export_id):
    """Download a completed all-mailbox Excel report."""
    database = get_db()
    status = export_progress(database, export_id)
    if status is None:
        abort(404)
    if status["status"] != "done":
        return jsonify({"error": "正在整理，请完成后下载。"}), 409
    response = send_file(
        workbook_export(database, export_id), as_attachment=True,
        download_name="所有邮箱问题及所需资料.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/inbox/{account_id:int}/messages/{uid:int}/summary")
@http_endpoint
@login_required
def inbox_message_summary(account_id, uid):
    """Summarize the message addressed by an authenticated mailbox selection."""
    validity = request.form.get("validity", type=int)
    if not 0 < account_id < 2**63 or not 0 < uid < 2**32 or validity is None or not 0 < validity < 2**32:
        abort(400)
    database = get_db()
    account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        abort(404)
    database.commit()
    try:
        detail = read_message_detail(current_runtime, account, uid, validity)
    except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError):
        return jsonify({"status": "unavailable", "message": "暂时无法读取原邮件，请刷新后重试。"}), 200, {
            "Cache-Control": "no-store",
        }
    retry_failed = request.form.get('retry_failed') == '1'
    summarizer=(current_runtime.config.get('DEMO_SUMMARIZER') if current_runtime.config.get('DEMO_MODE') else None) or summarize_message
    result = summarizer(current_runtime, account_id, validity, uid, detail, retry_failed=retry_failed)
    if retry_failed and result.get('status') == 'ready':
        # Update the existing board summary only; no reply/send task is created.
        database.execute('UPDATE inbox_sync_messages SET result_json=? WHERE account_id=? AND uid_validity=? AND message_uid=?',
                         (json.dumps(result, ensure_ascii=False), account_id, validity, uid))
        database.commit()
    return jsonify(result), 200, {"Cache-Control": "no-store"}


@router.get("/inbox/{account_id:int}/messages/{uid:int}/attachments/{index:int}")
@http_endpoint
@login_required
def inbox_attachment(account_id, uid, index):
    """Download an attachment from the selected mailbox and UID generation."""
    validity = request.args.get("validity", type=int)
    if not 0 < account_id < 2**63 or not 0 < uid < 2**32 or validity is None or not 0 < validity < 2**32:
        abort(400)
    database = get_db()
    account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        abort(404)
    database.commit()
    try:
        attachment = read_attachment(current_runtime, account, uid, validity, index)
    except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError):
        flash("附件暂时无法下载，请刷新邮件后重试。超过 64 MB 的整封邮件请在邮箱客户端查看。", "error")
        return redirect(url_for("main.inbox", account_id=account_id, uid=uid, validity=validity))
    if attachment is None:
        abort(404)
    response = send_file(BytesIO(attachment["data"]), as_attachment=True,
                         download_name=attachment["filename"], mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.api_route("/knowledge", methods=("GET", "POST"))
@http_endpoint
@login_required
def knowledge():
    """展示知识库并处理多文件预览、追加或覆盖导入。"""
    database = get_db()
    if request.method == "POST":
        uploads = [upload for upload in request.files.getlist("workbook") if upload and upload.filename]
        preview_token = request.form.get("preview_token", "")
        preview_path = None
        if preview_token and PREVIEW_TOKEN_RE.fullmatch(preview_token):
            preview_path = Path(current_runtime.instance_path) / "import_previews" / f"{preview_token}.json"
        if preview_path and preview_path.exists() and not uploads:
            records = json.loads(preview_path.read_text(encoding="utf-8"))
            skipped = 0
        elif not uploads:
            flash("请选择至少一个知识库文件", "error")
        else:
            try:
                records, skipped = [], 0
                for upload in uploads:
                    parsed, file_skipped = parse_knowledge_file(upload.stream, Path(upload.filename).name)
                    records.extend(parsed)
                    skipped += file_skipped
                if request.form.get("preview"):
                    preview_token = secrets.token_urlsafe(24)
                    preview_dir = Path(current_runtime.instance_path) / "import_previews"
                    preview_dir.mkdir(parents=True, exist_ok=True)
                    with (preview_dir / f"{preview_token}.json").open("w", encoding="utf-8") as preview_file:
                        json.dump(records, preview_file, ensure_ascii=False)
                    return _knowledge_page(
                        database,
                        preview_records=records, preview_mode=request.form.get("mode", "replace"), preview_token=preview_token,
                    )
                mode = request.form.get("mode", "replace")
                record_count, email_count, _backup_path = import_knowledge(database, records, mode)
                if preview_path and preview_path.exists():
                    preview_path.unlink()
            except ValueError as exc:
                flash(str(exc), "error")
            else:
                message = f"本次写入 {record_count} 条记录，新增 {email_count} 个邮箱索引"
                duplicates = len(records) - record_count
                if duplicates:
                    message += f"，跳过 {duplicates} 条重复记录"
                if _backup_path:
                    message += "；导入前备份已保存"
                if skipped:
                    message += f"，跳过 {skipped} 行无房源资料且无邮箱的数据"
                flash(message, "success")
                return redirect(url_for("main.knowledge"))
    return _knowledge_page(database)


def _knowledge_page(database, **preview):
    """Render a page of saved listings alongside an optional import preview."""
    page_size = 50
    record_count = database.execute("SELECT COUNT(*) AS count FROM knowledge_records").fetchone()["count"]
    page_count = max(1, (record_count + page_size - 1) // page_size)
    page = max(1, min(request.args.get("page", 1, type=int), page_count))
    records = database.execute(
        """SELECT r.*, GROUP_CONCAT(e.email, ', ') AS emails
           FROM knowledge_records r LEFT JOIN knowledge_emails e ON e.record_id=r.id
           GROUP BY r.id ORDER BY r.id DESC LIMIT ? OFFSET ?""", (page_size, (page - 1) * page_size),
    ).fetchall()
    email_count = database.execute("SELECT COUNT(*) AS count FROM knowledge_emails").fetchone()["count"]
    version_row = database.execute("SELECT value FROM settings WHERE key='knowledge_version'").fetchone()
    knowledge_version = version_row["value"] if version_row else "0"
    return render_template("knowledge.html", records=records, record_count=record_count, page=page,
                           page_count=page_count, email_count=email_count, knowledge_version=knowledge_version,
                           **preview)


@router.get("/api/knowledge/lookup")
@http_endpoint
@login_required
def knowledge_lookup():
    """按邮箱返回前端预览所需的知识库字段。"""
    raw = request.args.get("emails", "")[:5000]
    try:
        emails = parse_addresses(raw)[:50] if raw.strip() else []
    except MailValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    matches = lookup_knowledge(get_db(), emails)
    safe_fields = ("id", "address", "price", "area", "agent_name", "phone", "property_url", "source_name")
    return jsonify({
        "matches": [
            {"email": email, "records": [
                {field: record.get(field, "") for field in safe_fields}
                for record in matches.get(email.lower(), [])
            ]}
            for email in emails
        ]
    })


@router.get("/api/knowledge/status")
@http_endpoint
@login_required
def knowledge_status():
    """返回知识库版本和数量供前端轮询。"""
    database = get_db()
    version = database.execute("SELECT value FROM settings WHERE key='knowledge_version'").fetchone()
    records = database.execute("SELECT COUNT(*) AS count FROM knowledge_records").fetchone()["count"]
    emails = database.execute("SELECT COUNT(*) AS count FROM knowledge_emails").fetchone()["count"]
    return jsonify({
        "version": int(version["value"]) if version and str(version["value"]).isdigit() else 0,
        "record_count": records,
        "email_count": emails,
    })


@router.post("/knowledge/{record_id:int}/delete")
@http_endpoint
@login_required
def knowledge_delete(record_id):
    """备份并删除一条知识库记录及其邮箱索引。"""
    database = get_db()
    if not database.execute("SELECT 1 FROM knowledge_records WHERE id=?", (record_id,)).fetchone():
        flash("知识库记录不存在", "error")
        return redirect(url_for("main.knowledge"))
    backup_path = backup_knowledge(database)
    database.execute("DELETE FROM knowledge_records WHERE id=?", (record_id,))
    current = database.execute("SELECT value FROM settings WHERE key='knowledge_version'").fetchone()
    version = int(current["value"]) + 1 if current and str(current["value"]).isdigit() else 1
    database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('knowledge_version',?)", (str(version),))
    database.commit()
    flash("知识库记录已删除" + ("，删除前数据已备份" if backup_path else ""), "success")
    return redirect(url_for("main.knowledge"))


def _backup_dir():
    """返回知识库备份目录并确保目录存在。"""
    directory = Path(current_runtime.instance_path) / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@router.get("/backups")
@http_endpoint
@login_required
def backups():
    """显示知识库备份文件列表。"""
    paths = sorted(
        (path for path in _backup_dir().glob("knowledge-*.json") if path.is_file()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    backups = []
    for path in paths:
        try:
            record_count = len(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            record_count = None
        backups.append({
            "name": path.name,
            "size": path.stat().st_size,
            "record_count": record_count,
            "created_at": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return render_template("backups.html", backups=backups)


@router.get("/backups/{filename:path}/download")
@http_endpoint
@login_required
def backup_download(filename):
    """下载指定知识库备份文件。"""
    directory = _backup_dir().resolve()
    path = (directory / filename).resolve()
    if path.parent != directory or path.suffix.lower() != ".json" or not path.name.startswith("knowledge-"):
        return "备份文件不存在", 404
    return send_file(path, as_attachment=True, download_name=path.name, mimetype="application/json")


@router.post("/backups/{filename:path}/delete")
@http_endpoint
@login_required
def backup_delete(filename):
    """删除指定知识库备份文件。"""
    directory = _backup_dir().resolve()
    path = (directory / filename).resolve()
    if path.parent != directory or path.suffix.lower() != ".json" or not path.name.startswith("knowledge-"):
        flash("备份文件不存在", "error")
    else:
        path.unlink(missing_ok=True)
        flash("备份文件已删除", "success")
    return redirect(url_for("main.backups"))


@router.post("/api/integrations/knowledge/import")
@http_endpoint
@integration_required
def integration_knowledge_import():
    """接收上游文件或 JSON 记录并导入知识库。"""
    """Replace the knowledge base from an uploaded XLSX or JSON record list."""
    request.max_content_length = current_runtime.config["KNOWLEDGE_MAX_CONTENT_LENGTH"]
    upload = request.files.get("workbook")
    database = get_db()
    payload = {}
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if len(idempotency_key) > 200:
        return jsonify({"error": "Idempotency-Key 长度不能超过 200"}), 400
    try:
        if upload and upload.filename:
            records, skipped = parse_knowledge_file(upload.stream, Path(upload.filename).name)
        else:
            payload = request.get_json(silent=True) or {}
            records = payload.get("records")
            if not isinstance(records, list) or not records:
                raise ValueError("请上传 workbook 文件或提供 records 数组")
            for record in records:
                if (not isinstance(record, dict) or
                        not isinstance(record.get("emails"), list) or
                        not record.get("emails")):
                    raise ValueError("每条记录必须包含 emails 数组")
            skipped = 0
        mode = request.form.get("mode") or payload.get("mode", "replace")
        if idempotency_key:
            begin_write(database)
            cached = database.execute(
                "SELECT response_json FROM knowledge_import_requests WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if cached:
                database.commit()
                return jsonify(json.loads(cached["response_json"]))
        record_count, email_count, _backup_path = import_knowledge(
            database, records, mode, transaction_owned=bool(idempotency_key)
        )
        result = {"record_count": record_count, "email_count": email_count, "skipped": skipped}
        if idempotency_key:
            database.execute(
                "INSERT INTO knowledge_import_requests(idempotency_key,response_json) VALUES(?,?)",
                (idempotency_key, json.dumps(result, ensure_ascii=False)),
            )
            database.commit()
    except ValueError as exc:
        database.rollback()
        return jsonify({"error": str(exc)}), 400
    except (sqlite3.OperationalError, psycopg.OperationalError) as exc:
        database.rollback()
        current_runtime.logger.warning("知识库导入暂时不可用：%s", exc)
        response = jsonify({"error": "数据库繁忙，请稍后使用同一 Idempotency-Key 重试"})
        response.headers["Retry-After"] = "2"
        return response, 503
    return jsonify(result)


@router.get("/api/integrations/knowledge/export")
@http_endpoint
@integration_required
def integration_knowledge_export():
    """向下游导出当前知识库及邮箱索引。"""
    try:
        limit = min(max(int(request.args.get("limit", "1000")), 1), 1000)
        offset = max(int(request.args.get("offset", "0")), 0)
    except ValueError:
        return jsonify({"error": "limit 和 offset 必须是数字"}), 400
    rows = get_db().execute(
        """SELECT r.*, GROUP_CONCAT(e.email) AS emails
           FROM knowledge_records r LEFT JOIN knowledge_emails e ON e.record_id=r.id
           GROUP BY r.id ORDER BY r.id LIMIT ? OFFSET ?""", (limit, offset)
    ).fetchall()
    return jsonify({"records": [dict(row) for row in rows]})


@router.api_route("/api/integrations/internal-qa", methods=("GET", "POST"))
@http_endpoint
@integration_required
def integration_internal_qa():
    """Read or replace internal Q&A through an authenticated upstream interface."""
    database = get_db()
    if request.method == "GET":
        rows = database.execute(
            "SELECT id,external_id,question,answer,scope_email,source_name FROM internal_qa ORDER BY id"
        ).fetchall()
        return jsonify({"records": [dict(row) for row in rows]})
    payload = request.get_json(silent=True) or {}
    records = payload.get("records")
    if not isinstance(records, list) or len(records) > 1000:
        return jsonify({"error": "records 必须是最多 1000 条的数组"}), 400
    from .knowledge import normalize_email
    validated = []
    for item in records:
        if not isinstance(item, dict) or not str(item.get("question", "")).strip() or not str(item.get("answer", "")).strip():
            return jsonify({"error": "每条记录都需要 question 和 answer"}), 400
        scope = str(item.get("scope_email", "")).strip()
        if scope and not normalize_email(scope):
            return jsonify({"error": "scope_email 无效"}), 400
        external_id = str(item.get("external_id", "")).strip()
        if len(external_id) > 200:
            return jsonify({"error": "external_id 不能超过 200 个字符"}), 400
        validated.append((external_id, str(item["question"]).strip()[:2000],
                          str(item["answer"]).strip()[:8000], normalize_email(scope) if scope else "",
                          str(item.get("source_name", ""))[:200]))
    mode = payload.get("mode", "replace")
    if mode not in ("replace", "append"):
        return jsonify({"error": "mode 必须是 replace 或 append"}), 400
    key = request.headers.get("Idempotency-Key", "").strip()
    if len(key) > 200:
        return jsonify({"error": "Idempotency-Key 不能超过 200 个字符"}), 400
    fingerprint = hashlib.sha256(json.dumps([mode, validated], ensure_ascii=False,
                                          separators=(",", ":")).encode("utf-8")).hexdigest()
    begin_write(database)
    try:
        if key:
            cached = database.execute(
                "SELECT payload_hash,response_json FROM internal_qa_import_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
            if cached:
                database.commit()
                if cached["payload_hash"] != fingerprint:
                    return jsonify({"error": "Idempotency-Key 已用于其他内容"}), 409
                return jsonify(json.loads(cached["response_json"]))
        previous = database.execute(
            "SELECT external_id,question,answer,scope_email,source_name FROM internal_qa ORDER BY id"
        ).fetchall()
        old_values = [tuple(row[field] for field in
                            ("external_id", "question", "answer", "scope_email", "source_name"))
                      for row in previous]
        if mode == "replace":
            unchanged = sorted(old_values) == sorted(validated)
        else:
            old_by_id = {item[0]: item for item in old_values if item[0]}
            old_by_question = {(item[1], item[3]): item for item in old_values}
            unchanged = all((old_by_id.get(item[0]) if item[0] else
                             old_by_question.get((item[1], item[3]))) == item for item in validated)
        if unchanged:
            version = database.execute("SELECT value FROM settings WHERE key='internal_qa_version'").fetchone()
            result = {"imported": 0, "mode": mode, "version": int(version["value"]) if version else 0}
            if key:
                database.execute(
                    "INSERT INTO internal_qa_import_requests(idempotency_key,payload_hash,response_json) VALUES(?,?,?)",
                    (key, fingerprint, json.dumps(result)),
                )
            database.commit()
            return jsonify(result)
        if previous:
            database.execute("INSERT INTO internal_qa_backups(snapshot_json) VALUES(?)",
                             (json.dumps([dict(row) for row in previous], ensure_ascii=False),))
        if mode == "replace":
            database.execute("DELETE FROM internal_qa")
        for item in validated:
            existing = database.execute(
                "SELECT id FROM internal_qa WHERE external_id=? AND external_id<>''" if item[0] else
                "SELECT id FROM internal_qa WHERE question=? AND scope_email=?",
                (item[0],) if item[0] else (item[1], item[3]),
            ).fetchone()
            if existing:
                database.execute(
                    "UPDATE internal_qa SET external_id=?,question=?,answer=?,scope_email=?,source_name=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (*item, existing["id"]),
                )
            else:
                database.execute(
                    "INSERT INTO internal_qa(external_id,question,answer,scope_email,source_name) VALUES(?,?,?,?,?)", item
                )
        version = database.execute("SELECT value FROM settings WHERE key='internal_qa_version'").fetchone()
        next_version = int(version["value"]) + 1 if version else 1
        database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('internal_qa_version',?)",
                         (str(next_version),))
        result = {"imported": len(validated), "mode": mode, "version": next_version}
        if key:
            database.execute("INSERT INTO internal_qa_import_requests(idempotency_key,payload_hash,response_json) VALUES(?,?,?)",
                             (key, fingerprint, json.dumps(result)))
        database.commit()
    except Exception:
        database.rollback()
        raise
    return jsonify(result)


@router.get("/api/integrations/internal-qa/backups")
@http_endpoint
@integration_required
def integration_internal_qa_backups():
    """List snapshots available for restoring internal answers."""
    rows = get_db().execute(
        "SELECT id,created_at FROM internal_qa_backups ORDER BY id DESC LIMIT 100"
    ).fetchall()
    return jsonify({"backups": [dict(row) for row in rows]})


@router.post("/api/integrations/internal-qa/backups/{backup_id:int}/restore")
@http_endpoint
@integration_required
def integration_internal_qa_restore(backup_id):
    """Atomically restore a prior answer snapshot and retain the current version."""
    database = get_db()
    begin_write(database)
    try:
        backup = database.execute(
            "SELECT snapshot_json FROM internal_qa_backups WHERE id=?", (backup_id,)
        ).fetchone()
        if not backup:
            database.commit()
            return jsonify({"error": "备份不存在"}), 404
        current = database.execute(
            "SELECT external_id,question,answer,scope_email,source_name FROM internal_qa ORDER BY id"
        ).fetchall()
        if current:
            database.execute("INSERT INTO internal_qa_backups(snapshot_json) VALUES(?)",
                             (json.dumps([dict(row) for row in current], ensure_ascii=False),))
        database.execute("DELETE FROM internal_qa")
        records = json.loads(backup["snapshot_json"])
        for item in records:
            database.execute(
                "INSERT INTO internal_qa(external_id,question,answer,scope_email,source_name) VALUES(?,?,?,?,?)",
                (item["external_id"], item["question"], item["answer"], item["scope_email"], item["source_name"]),
            )
        version = database.execute("SELECT value FROM settings WHERE key='internal_qa_version'").fetchone()
        next_version = int(version["value"]) + 1 if version else 1
        database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('internal_qa_version',?)",
                         (str(next_version),))
        database.commit()
    except Exception:
        database.rollback()
        raise
    return jsonify({"restored": len(records), "version": next_version})


@router.get("/api/integrations/jobs/export")
@http_endpoint
@integration_required
def integration_jobs_export():
    """向下游导出邮件任务和发送结果。"""
    try:
        limit = min(max(int(request.args.get("limit", "1000")), 1), 1000)
        offset = max(int(request.args.get("offset", "0")), 0)
    except ValueError:
        return jsonify({"error": "limit 和 offset 必须是数字"}), 400
    rows = get_db().execute(
        """SELECT j.*, a.label AS account_label, a.email_address AS sender_address
           FROM mail_jobs j JOIN mail_accounts a ON a.id=j.account_id
           ORDER BY j.id LIMIT ? OFFSET ?""", (limit, offset)
    ).fetchall()
    return jsonify({"jobs": [dict(row) for row in rows]})


@router.post("/api/v1/integrations/send-jobs")
@http_endpoint
@integration_required
def integration_send_jobs_create():
    """Create queued mail jobs for an external project."""
    payload = request.get_json(silent=True) or {}
    endpoint = "send-jobs.create"
    key = request.headers.get("Idempotency-Key", "").strip()
    managed = current_runtime.config["RENTFLOW_MANAGES_MAIL"]
    if len(key) > 200:
        return jsonify({"error": "Idempotency-Key 长度不能超过 200"}), 400
    try:
        account_id = int(payload.get("account_id", 0))
        raw_recipients = payload.get("recipients", "")
        if not isinstance(raw_recipients, str):
            raise ValueError("recipients 必须是邮箱字符串")
        if "\r" in raw_recipients or "\n" in raw_recipients:
            raise ValueError("recipients 不能包含换行符")
        recipients = parse_addresses(raw_recipients)
        subject = str(payload.get("subject", "")).strip()
        body = str(payload.get("body", ""))
        cc = payload.get("cc", "")
        bcc = payload.get("bcc", "")
        if not isinstance(cc, str) or not isinstance(bcc, str):
            raise ValueError("cc 和 bcc 必须是邮箱字符串")
        if any(char in value for char in ("\r", "\n") for value in (cc, bcc)):
            raise ValueError("cc 和 bcc 不能包含换行符")
        if cc.strip():
            parse_addresses(cc)
        if bcc.strip():
            parse_addresses(bcc)
        if "\r" in subject or "\n" in subject:
            raise ValueError("主题不能包含换行符")
        if not account_id or not recipients:
            raise ValueError("account_id、recipients 均为必填")
        if not managed and (not subject or not body):
            raise ValueError("subject、body 均为必填")
        if len(recipients) > current_runtime.config["MAX_CAMPAIGN_RECIPIENTS"]:
            raise ValueError("收件人数超过单批上限")
        scheduled_at = str(payload.get("scheduled_at", "")).strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        datetime.strptime(scheduled_at, "%Y-%m-%d %H:%M:%S")
        is_html = 1 if payload.get("is_html", False) else 0
        orchestration = payload.get("orchestration", "native")
        external_case_id = payload.get("external_case_id", "")
        if orchestration not in ("native", "external") or not isinstance(external_case_id, str):
            raise ValueError("orchestration 必须为 native 或 external，external_case_id 必须为字符串")
        external_case_id = external_case_id.strip()
        if orchestration == "external" and (
                not 1 <= len(external_case_id) <= 200 or external_case_id.startswith("rentflow:")):
            raise ValueError("外部编排需要 1 至 200 字符的 external_case_id")
        if orchestration == "native" and external_case_id:
            raise ValueError("external_case_id 仅用于外部编排")
    except (ValueError, TypeError, AttributeError) as exc:
        return jsonify({"error": str(exc)}), 400
    data_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    database = get_db()
    begin_write(database)
    try:
        cached = _integration_idempotency(database, endpoint, key, data_hash)
        if cached is not None:
            database.commit()
            return cached
        if not database.execute("SELECT 1 FROM mail_accounts WHERE id=?", (account_id,)).fetchone():
            database.rollback()
            return jsonify({"error": "发件账号不存在"}), 404
        if _integration_send_rate_limited(database):
            database.rollback()
            return jsonify({"error": "发送接口请求过于频繁"}), 429, {"Retry-After": "60"}
        batch_id = str(payload.get("batch_id", "")).strip() or secrets.token_urlsafe(16)
        job_ids = []
        snapshot = payload.get("knowledge_snapshot", "")
        snapshot = json.dumps(snapshot, ensure_ascii=False) if isinstance(snapshot, dict) else str(snapshot)
        if managed:
            subject, body = opening_for_mail(snapshot)
            is_html = 0
        for recipient in recipients:
            cursor = database.execute(
                """INSERT INTO mail_jobs(account_id,recipients,cc,bcc,subject,body,is_html,scheduled_at,
                   knowledge_snapshot,template_subject,template_body,knowledge_required,batch_id,external_case_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (account_id, recipient, cc, bcc,
                 subject, body, is_html, scheduled_at, snapshot,
                 "" if managed else str(payload.get("template_subject", "")),
                 "" if managed else str(payload.get("template_body", "")),
                 int(not managed and bool(payload.get("knowledge_required", False))), batch_id, external_case_id),
            )
            job_ids.append(cursor.fetchone()["id"])
        result = {"batch_id": batch_id, "job_ids": job_ids, "count": len(job_ids), "status": "queued"}
        database.execute(
            "INSERT INTO integration_send_audit(account_id,batch_id,client_address,job_count) VALUES(?,?,?,?)",
            (account_id, batch_id, request.remote_addr or "", len(job_ids)),
        )
        _store_integration_response(database, endpoint, key, data_hash, result)
        database.commit()
    except Exception:
        database.rollback()
        raise
    return jsonify(result), 202


@router.get("/api/v1/integrations/inbound-messages")
@http_endpoint
@integration_required
def integration_inbound_list():
    try:
        after_id = int(request.args.get("after_id", "0"))
        limit = int(request.args.get("limit", "100"))
        if not 0 <= after_id < 2**63 or not 1 <= limit <= 100:
            raise ValueError
    except ValueError:
        return jsonify({"error": "after_id 或 limit 超出范围"}), 400
    rows = get_db().execute(
        """SELECT m.id,m.account_id,m.thread_key,m.message_id,m.sender,m.subject,m.created_at,t.external_case_id
           FROM external_inbound m JOIN auto_reply_threads t ON t.account_id=m.account_id AND t.thread_key=m.thread_key
           WHERE m.id>? ORDER BY m.id LIMIT ?""", (after_id, limit),
    ).fetchall()
    return jsonify({"messages": [dict(row) for row in rows],
                    "next_after_id": rows[-1]["id"] if rows else after_id}), 200, {"Cache-Control": "no-store"}


@router.get("/api/v1/integrations/inbound-messages/{inbound_id:int}")
@http_endpoint
@integration_required
def integration_inbound_detail(inbound_id):
    db = get_db()
    row = db.execute(
        """SELECT m.id,m.account_id,m.thread_key,m.message_id,m.sender,m.subject,m.body,
                  m.created_at,m.omitted_attachments,t.external_case_id
           FROM external_inbound m JOIN auto_reply_threads t
           ON t.account_id=m.account_id AND t.thread_key=m.thread_key WHERE m.id=?""", (inbound_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "回信不存在"}), 404
    attachments = db.execute(
        """SELECT id,filename,content_type,size_bytes,data IS NOT NULL AS available
           FROM external_attachments WHERE inbound_id=? AND direction='received' ORDER BY id""", (inbound_id,),
    ).fetchall()
    return jsonify({"message": dict(row, attachments=[dict(a, available=bool(a["available"])) for a in attachments])}), 200, {
        "Cache-Control": "no-store",
    }


@router.get("/api/v1/integrations/inbound-messages/{inbound_id:int}/attachments/{attachment_id:int}")
@http_endpoint
@integration_required
def integration_attachment_download(inbound_id, attachment_id):
    row = get_db().execute(
        """SELECT filename,data FROM external_attachments
           WHERE id=? AND inbound_id=? AND direction='received'""", (attachment_id, inbound_id),
    ).fetchone()
    if not row or row["data"] is None:
        return jsonify({"error": "附件不存在或未保存"}), 404
    response = send_file(BytesIO(row["data"]), as_attachment=True, download_name=row["filename"],
                         mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/v1/integrations/inbound-messages/{inbound_id:int}/attachments")
@http_endpoint
@integration_required
def integration_attachment_upload(inbound_id):
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "请通过 multipart 的 file 字段上传附件"}), 400
    data = upload.read()
    if not data:
        return jsonify({"error": "附件不能为空"}), 400
    db = get_db()
    begin_write(db)
    try:
        if not db.execute("SELECT 1 FROM external_inbound WHERE id=?", (inbound_id,)).fetchone():
            db.rollback()
            return jsonify({"error": "回信不存在"}), 404
        usage = db.execute(
            """SELECT COUNT(*) AS n,COALESCE(SUM(size_bytes),0) AS size FROM external_attachments
               WHERE inbound_id=? AND direction='outbound'""", (inbound_id,),
        ).fetchone()
        if usage["n"] >= MAX_ATTACHMENTS or usage["size"] + len(data) > MAX_OUTBOUND_ATTACHMENTS_BYTES:
            db.rollback()
            return jsonify({"error": "超出该回信的待发附件数量或容量上限"}), 413
        aid = store_attachment(db, inbound_id, upload.filename, upload.mimetype, len(data), data, "outbound")
        db.commit()
        return jsonify({"attachment_id": aid, "size_bytes": len(data)}), 201
    except Exception:
        db.rollback()
        raise


@router.post("/api/v1/integrations/conversations/reply")
@http_endpoint
@integration_required
def integration_conversation_reply():
    return jsonify({"error": "RentFlow 统一处理回信，此接口不接受指定正文的发送请求"}), 409


@router.post("/api/v1/integrations/rentflow/cases")
@http_endpoint
@integration_required
def integration_rentflow_start():
    if not rentflow_configured(current_runtime):
        return jsonify({"error": "RentFlow 尚未配置"}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "需要 JSON 对象"}), 400
    case_id, property_id = payload.get("case_id"), payload.get("property_id")
    account_id, recipient = payload.get("account_id"), payload.get("recipient")
    subject = payload.get("subject", "Rental inquiry")
    if (not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", case_id)
            or not isinstance(property_id, str) or not 1 <= len(property_id.strip()) <= 200
            or type(account_id) is not int or not 0 < account_id < 2**63
            or not isinstance(recipient, str) or "\r" in recipient or "\n" in recipient
            or not isinstance(subject, str) or not subject.strip() or len(subject) > 240
            or "\r" in subject or "\n" in subject):
        return jsonify({"error": "case_id、property_id、account_id、recipient 或 subject 无效"}), 400
    try:
        addresses = parse_addresses(recipient)
        if len(addresses) != 1:
            raise ValueError("每个 RentFlow 案件只能绑定一个收件人")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    params = (property_id.strip(), account_id, addresses[0].lower(), subject.strip())
    db = get_db()
    begin_write(db)
    try:
        previous = get_rentflow_case(db, case_id)
        if previous:
            old = tuple(previous[field] for field in ("property_id", "account_id", "recipient", "subject"))
            db.commit()
            if old != params:
                return jsonify({"error": "该 case_id 已关联其他配置"}), 409
            return jsonify({"case": _rentflow_case_response(previous)}), 202
        if not db.execute("SELECT 1 FROM mail_accounts WHERE id=?", (account_id,)).fetchone():
            db.rollback()
            return jsonify({"error": "发件账号不存在"}), 404
        db.execute("INSERT INTO rentflow_cases(id,property_id,account_id,recipient,subject) VALUES(?,?,?,?,?)",
                   (case_id, *params))
        result = _rentflow_case_response(get_rentflow_case(db, case_id))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return jsonify({"case": result}), 202


@router.get("/api/v1/integrations/rentflow/cases/{case_id}")
@http_endpoint
@integration_required
def integration_rentflow_status(case_id):
    row = get_rentflow_case(get_db(), case_id)
    if not row:
        return jsonify({"error": "案件不存在"}), 404
    return jsonify({"case": _rentflow_case_response(row)})


@router.get("/api/v1/integrations/rentflow/finance")
@http_endpoint
@integration_required
def integration_rentflow_finance():
    """Read payment reminder status and the IDs of stored receipts."""
    db = get_db()
    case_id = request.args.get("case_id", "").strip().upper()
    cases = db.execute(
        """SELECT c.case_id,c.conversation_key,o.status,o.attempts,o.last_error
           FROM rentflow_finance_cases c JOIN rentflow_finance_outbox o ON o.id='payment:' || c.case_id
           WHERE (?='' OR c.case_id=?) ORDER BY c.case_id LIMIT 100""", (case_id, case_id),
    ).fetchall()
    receipts = db.execute(
        """SELECT id,case_id,filename,created_at FROM rentflow_finance_receipts
           WHERE (?='' OR case_id=?) ORDER BY id DESC LIMIT 100""", (case_id, case_id),
    ).fetchall()
    return jsonify({"cases": [dict(row) for row in cases], "receipts": [dict(row) for row in receipts]}), 200, {
        "Cache-Control": "no-store",
    }


@router.get("/api/v1/integrations/rentflow/finance/receipts/{receipt_id:int}")
@http_endpoint
@integration_required
def integration_rentflow_finance_receipt(receipt_id):
    """Download a stored screenshot for manual verification."""
    if not 0 < receipt_id < 2**63:
        return jsonify({"error": "付款截图不存在"}), 404
    receipt = get_db().execute("SELECT filename,data FROM rentflow_finance_receipts WHERE id=?", (receipt_id,)).fetchone()
    if not receipt:
        return jsonify({"error": "付款截图不存在"}), 404
    response = send_file(BytesIO(receipt["data"]), as_attachment=True, download_name=receipt["filename"],
                         mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "no-store"
    return response


def _rentflow_case_response(row):
    case = dict(row)
    case["last_result"] = json.loads(case["last_result"]) if case["last_result"] else None
    return case


def _progress_payload_hash(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


@router.post("/api/v1/integrations/rentflow/progress/turns")
@http_endpoint
@integration_required
def integration_rentflow_progress_turn():
    """Accept one intent-recognition snapshot and project it into progress tables."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "需要 JSON 对象"}), 400
    endpoint = "rentflow.progress.turns"
    key = request.headers.get("Idempotency-Key", "").strip()
    payload_hash = _progress_payload_hash(payload)
    db = get_db()
    begin_write(db)
    try:
        cached = _integration_idempotency(db, endpoint, key, payload_hash)
        if cached is not None:
            db.commit()
            return cached
        view = apply_progress_turn(db, payload)
        body = {"ok": True, "progress": view["progress"], "artifacts": view["artifacts"]}
        _store_integration_response(db, endpoint, key, payload_hash, body)
        db.commit()
    except ProgressConflict as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 409
    except ProgressError as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.rollback()
        raise
    return jsonify(body), 200


@router.get("/api/v1/integrations/rentflow/progress")
@http_endpoint
@integration_required
def integration_rentflow_progress():
    """Return progress, display stages and artifact details for one case."""
    conversation_key = request.args.get("conversation_key", "").strip()
    case_id = request.args.get("case_id", "").strip()
    if not conversation_key and not case_id:
        return jsonify({"error": "需要 conversation_key 或 case_id"}), 400
    try:
        view = get_progress(get_db(), conversation_key=conversation_key or None, case_id=case_id or None)
    except ProgressError as exc:
        return jsonify({"error": str(exc)}), 400
    if not view:
        return jsonify({"error": "进度记录不存在"}), 404
    return jsonify(view), 200, {"Cache-Control": "no-store"}


@router.get("/api/v1/integrations/rentflow/progress/events")
@http_endpoint
@integration_required
def integration_rentflow_progress_events():
    """Return the progress change log for one conversation."""
    conversation_key = request.args.get("conversation_key", "").strip()
    if not conversation_key:
        return jsonify({"error": "需要 conversation_key"}), 400
    try:
        events = list_progress_events(get_db(), conversation_key, request.args.get("limit", 100, type=int) or 100)
    except ProgressError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"events": events}), 200, {"Cache-Control": "no-store"}


@router.post("/api/v1/integrations/rentflow/progress/artifacts")
@http_endpoint
@integration_required
def integration_rentflow_progress_artifact():
    """Manually or externally update one artifact (e.g. county backup, received file)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "需要 JSON 对象"}), 400
    endpoint = "rentflow.progress.artifacts"
    key = request.headers.get("Idempotency-Key", "").strip()
    payload_hash = _progress_payload_hash(payload)
    db = get_db()
    begin_write(db)
    try:
        cached = _integration_idempotency(db, endpoint, key, payload_hash)
        if cached is not None:
            db.commit()
            return cached
        artifact = update_artifact(db, payload)
        body = {"ok": True, "artifact": artifact}
        _store_integration_response(db, endpoint, key, payload_hash, body)
        db.commit()
    except ProgressNotFound as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 404
    except ProgressError as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.rollback()
        raise
    return jsonify(body), 200


@router.get("/api/v1/integrations/send-jobs/{job_id:int}")
@http_endpoint
@integration_required
def integration_send_job_detail(job_id):
    """Return one external mail job and its delivery status."""
    row = get_db().execute(
        """SELECT j.*, a.email_address AS sender_address FROM mail_jobs j
           JOIN mail_accounts a ON a.id=j.account_id WHERE j.id=?""", (job_id,)
    ).fetchone()
    if not row:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"job": dict(row)})


@router.get("/api/v1/integrations/conversations")
@http_endpoint
@integration_required
def integration_conversations():
    """List automatic-reply conversations for an external control panel."""
    database = get_db()
    account_id = request.args.get("account_id", "").strip()
    query = """SELECT t.*, a.email_address AS sender_address FROM auto_reply_threads t
               JOIN mail_accounts a ON a.id=t.account_id"""
    params = []
    if account_id:
        try:
            params.append(int(account_id))
        except ValueError:
            return jsonify({"error": "account_id 必须是数字"}), 400
        query += " WHERE t.account_id=?"
    query += " ORDER BY t.updated_at DESC LIMIT 500"
    rows = database.execute(query, params).fetchall()
    return jsonify({"conversations": [dict(row) for row in rows]})


@router.post("/api/v1/integrations/conversations/control")
@http_endpoint
@integration_required
def integration_conversation_control():
    """Pause, resume, or hand off one automatic-reply conversation."""
    payload = request.get_json(silent=True) or {}
    account_id = payload.get("account_id")
    try:
        account_id = int(account_id) if account_id is not None else None
    except (ValueError, TypeError):
        return jsonify({"error": "account_id 必须是数字"}), 400
    thread_key = str(payload.get("thread_key", "")).strip()
    action = str(payload.get("action", "")).strip().lower()
    if not thread_key or action not in ("pause", "resume", "handoff"):
        return jsonify({"error": "thread_key 和 action 必填，action 为 pause、resume 或 handoff"}), 400
    state = {"pause": "paused", "resume": "waiting_customer", "handoff": "handoff"}[action]
    database = get_db()
    begin_write(database)
    try:
        if account_id is None:
            row = database.execute("SELECT account_id FROM auto_reply_threads WHERE thread_key=?", (thread_key,)).fetchone()
        else:
            row = database.execute("SELECT account_id FROM auto_reply_threads WHERE account_id=? AND thread_key=?",
                                   (account_id, thread_key)).fetchone()
        if not row:
            database.rollback()
            return jsonify({"error": "会话不存在"}), 404
        database.execute("UPDATE auto_reply_threads SET state=?,manual_handoff=?,pending_id='',updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?",
                         (state, int(state == "handoff"), row["account_id"], thread_key))
        database.commit()
    except Exception:
        database.rollback()
        raise
    return jsonify({"thread_key": thread_key, "state": state})


@router.api_route("/api/v1/integrations/webhooks", methods=("GET", "POST"))
@http_endpoint
@integration_required
def integration_webhooks():
    """Register callback endpoints for mail and conversation events."""
    database = get_db()
    if request.method == "GET":
        rows = database.execute("SELECT id,url,events,active,created_at FROM integration_webhooks ORDER BY id").fetchall()
        return jsonify({"webhooks": [dict(row) for row in rows]})
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url", "")).strip()
    try:
        webhook_target(url)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    events = payload.get("events", "*")
    if isinstance(events, list):
        events = ",".join(str(item).strip() for item in events if str(item).strip()) or "*"
    database.execute("INSERT INTO integration_webhooks(url,events,secret) VALUES(?,?,?)",
                     (url, str(events), str(payload.get("secret", ""))[:200]))
    database.commit()
    row = database.execute("SELECT id,url,events,active,created_at FROM integration_webhooks ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify({"webhook": dict(row)}), 201


@router.post("/api/v1/integrations/webhooks/inbound")
@http_endpoint
@integration_required
def integration_inbound_webhook():
    """Accept an external event without a browser session or form CSRF token."""
    request.max_content_length = 256 * 1024
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "需要 JSON 对象"}), 400
    event_id = payload.get("id")
    event_type = payload.get("type")
    source = payload.get("source", "default")
    data = payload.get("data")
    if type(event_id) is int:
        event_id = str(event_id)
    if (not isinstance(event_id, str) or not 1 <= len(event_id) <= 200 or not event_id.isprintable()
            or event_id != event_id.strip()
            or not isinstance(event_type, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", event_type)
            or not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", source)
            or not isinstance(data, dict)):
        return jsonify({"error": "请提供有效的 id、type、data，source 可选"}), 400
    try:
        content = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError):
        return jsonify({"error": "data 必须为有效 JSON"}), 400
    db = get_db()
    begin_write(db)
    try:
        created = db.execute(
            """INSERT INTO inbound_webhook_events(source,event_id,event_type,payload_json)
               VALUES(?,?,?,?) ON CONFLICT(source,event_id) DO NOTHING""",
            (source, event_id, event_type, content),
        ).rowcount
        if not created:
            row = db.execute(
                "SELECT event_type,payload_json FROM inbound_webhook_events WHERE source=? AND event_id=?",
                (source, event_id),
            ).fetchone()
            if row["event_type"] != event_type or row["payload_json"] != content:
                db.rollback()
                return jsonify({"error": "相同来源和事件 ID 已用于不同内容"}), 409
        db.commit()
    except Exception:
        db.rollback()
        raise
    return jsonify({"accepted": True, "source": source, "id": event_id, "duplicate": not created}), (202 if created else 200)


@router.get("/api/v1/integrations/webhooks/deliveries")
@http_endpoint
@integration_required
def integration_webhook_deliveries():
    """Expose callback success and retry state to the downstream project."""
    rows = get_db().execute(
        """SELECT d.id,d.event_id,d.webhook_id,d.status,d.attempts,d.next_attempt_at,
                  d.last_error,d.delivered_at,e.event_type
           FROM integration_deliveries d JOIN integration_events e ON e.id=d.event_id
           ORDER BY d.id DESC LIMIT 200"""
    ).fetchall()
    return jsonify({"deliveries": [dict(row) for row in rows]})


def _select_properties(matches):
    """Require a specific matching property when the address is ambiguous."""
    for email, records in matches.items():
        selected = request.form.get(f"property_{email}", "")
        if selected:
            chosen = [record for record in records if str(record["id"]) == selected]
            if len(chosen) != 1:
                raise ValueError(f"{email} 所选房源已变动，请重新选择")
            matches[email] = chosen
        elif len(records) > 1:
            raise ValueError(f"{email} 匹配多套房源，请选择本次咨询的房源")


def _scheduled_utc(raw, zone_name):
    """Resolve an explicit local timezone and reject ambiguous or nonexistent times."""
    local = datetime.fromisoformat(raw)
    if local.tzinfo is not None:
        raise ValueError("计划时间请使用表单中的本地时间和时区")
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("请选择有效的时区") from exc
    candidates = set()
    for fold in (0, 1):
        utc = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == local:
            candidates.add(utc)
    if len(candidates) != 1:
        raise ValueError("该时区在此时间切换夏令时，请选择另一个时间")
    return candidates.pop()


@router.api_route("/quick-send", methods=("GET", "POST"))
@http_endpoint
@login_required
def quick_send():
    """按选定邮箱范围创建一键个性化群发任务。"""
    database = get_db()
    managed = current_runtime.config["RENTFLOW_MANAGES_MAIL"]
    accounts_list = database.execute("SELECT * FROM mail_accounts ORDER BY label").fetchall()
    if not accounts_list:
        flash("请先绑定一个发件邮箱", "error")
        return redirect(url_for("main.account_new"))

    all_emails = [row["email"] for row in database.execute(
        "SELECT MIN(email) AS email FROM knowledge_emails GROUP BY LOWER(email) ORDER BY email"
    ).fetchall()]
    from .rental_requirements import enabled as rental_enabled
    rental_mode=rental_enabled(current_runtime.config)
    if rental_mode:
        from .rental_contacts import list_contacts,outreach_block_reason,owner_for
        all_emails=[c['email'] for c in list_contacts(database) if c['active'] and not c['suppressed'] and not outreach_block_reason(database,c['email'])]
    emails = list(all_emails)
    start_email = all_emails[0] if all_emails else ""
    end_email = all_emails[-1] if all_emails else ""
    selected_emails = list(emails)
    property_count = database.execute("SELECT COUNT(*) AS count FROM knowledge_records").fetchone()["count"]
    campaign_token = session.get("campaign_token")
    if not campaign_token:
        campaign_token = secrets.token_urlsafe(24)
        session["campaign_token"] = campaign_token

    default_subject = "咨询：{{地址}} 房源租赁信息"
    default_body = """你好 {{中介姓名}}，

请问这套地址在{{地址}}、面积为 {{面积}} 、价格为 {{价格}} 的房源是否仍可租赁？

我想进一步了解相关信息，如果方便的话，麻烦您介绍一下房源详情。

谢谢！期待您的回复。"""
    if request.method == "POST":
        try:
            supplied_token = request.form.get("campaign_token", "")
            if not secrets.compare_digest(campaign_token, supplied_token):
                raise ValueError("本次群发请求已使用或已过期，请刷新页面后重试")
            if not emails:
                raise ValueError("知识库中没有可发送的邮箱")
            start_email = request.form.get("start_email", "").strip().lower() or (all_emails[0].lower() if all_emails else "")
            end_email = request.form.get("end_email", "").strip().lower() or (all_emails[-1].lower() if all_emails else "")
            normalized = [email.lower() for email in all_emails]
            if start_email not in normalized or end_email not in normalized:
                raise ValueError("请选择有效的开始和结束邮箱")
            start_index, end_index = normalized.index(start_email), normalized.index(end_email)
            if start_index > end_index:
                raise ValueError("开始邮箱必须位于结束邮箱之前")
            emails = all_emails[start_index:end_index + 1]
            selected_emails = [value.strip().lower() for value in request.form.getlist("selected_emails")]
            selected_set = set(selected_emails)
            if not selected_set:
                raise ValueError("请在右侧至少勾选 1 个邮箱后再发送")
            if not selected_set.issubset({value.lower() for value in emails}):
                raise ValueError("勾选的邮箱必须位于当前发送范围内")
            emails = [value for value in emails if value.lower() in selected_set]
            if len(emails) > current_runtime.config["MAX_CAMPAIGN_RECIPIENTS"]:
                raise ValueError(
                    f"收件人数超过单批上限 {current_runtime.config['MAX_CAMPAIGN_RECIPIENTS']}，请分批发送"
                )
            account_id = int(request.form.get("account_id", "0"))
            pool_mode = account_id == 0
            if pool_mode:
                account_id = accounts_list[0]["id"]
            elif not database.execute("SELECT 1 FROM mail_accounts WHERE id=?", (account_id,)).fetchone():
                raise ValueError("请选择有效的发件邮箱")
            subject_template = request.form.get("subject", "").strip()
            body_template = request.form.get("body", "")
            if not managed and (not subject_template or not body_template.strip()):
                raise ValueError("主题和正文不能为空")
            if "\r" in subject_template or "\n" in subject_template:
                raise ValueError("邮件主题不能包含换行符")
            matches = lookup_knowledge(database, emails)
            # 一个房源对应多个邮箱 -> 每个邮箱各发一封；一个邮箱对应多个房源 -> 每个房源各发一封。
            # 不再需要用户挑选房源，全部自动展开。
            targets = []
            for email in emails:
                records = matches.get(email.lower(), [])
                if not records:
                    raise ValueError("名单已变动，以下邮箱没有匹配房源，请刷新后重新确认：" + email)
                if rental_mode:
                    from .rental_contacts import outreach_block_reason
                    if outreach_block_reason(database, email):continue
                    if database.execute("SELECT 1 FROM mail_jobs WHERE LOWER(recipients)=? AND external_thread_key='' AND status IN ('queued','sending','sent')",(email.lower(),)).fetchone():continue
                    targets.append((email,records[0]))
                else:targets.extend((email, record) for record in records)
            if not targets:
                raise ValueError("所选联系人已有询价记录，或无可发送联系人，请查看已有会话")
            target_accounts={}
            if rental_mode:
                for email,record in targets:
                    target_accounts[email]=owner_for(database,email,[a['id'] for a in accounts_list] if pool_mode else [account_id])
                pool_mode=False
            if len(targets) > current_runtime.config["MAX_CAMPAIGN_RECIPIENTS"]:
                raise ValueError(
                    f"收件人数超过单批上限 {current_runtime.config['MAX_CAMPAIGN_RECIPIENTS']}，请分批发送"
                )
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            is_html = 1 if request.form.get("is_html") else 0
            batch_id = secrets.token_hex(8)
            scheduled_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            app = current_runtime._get_current_object()

            def prepare(target):
                """并行生成个性化正文；数据库写入仍由请求线程统一提交。"""
                email, record = target
                sending_account=target_accounts.get(email,account_id)
                records = [record] if record is not None else []
                if not records:
                    return None
                snapshot = json.dumps({
                    "email": email,
                    "records": records,
                    "personalize_opening": managed,
                    "recipient_timezone": estimate_contact_timezone(records[0]),
                }, ensure_ascii=False)
                if managed:
                    subject, body = opening_for_mail(snapshot)
                    return sending_account, email, subject, body, 0, scheduled_at, snapshot, "", "", 0, batch_id
                subject = render_personalized(subject_template, email, records, False)
                subject = " ".join(subject.splitlines()).strip()
                if not subject:
                    return None
                fallback_body = render_personalized(body_template, email, records, bool(is_html))
                with app.context():
                    generated_body = generate_email_body(email, records, fallback_body) if not is_html else fallback_body
                body = generated_body
                stored_template_body = "" if generated_body != fallback_body else body_template
                return (account_id, email, subject, body, is_html, scheduled_at, snapshot,
                        subject_template, stored_template_body, 1, batch_id)

            concurrency = max(1, min(len(targets), int(app.config.get("MAIL_SEND_CONCURRENCY", 4))))
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="mail-prepare") as executor:
                prepared = list(executor.map(prepare, targets))
            if any(values is None for values in prepared):
                flash("个性化主题为空，请检查模板和房源字段后重试。", "error")
                return redirect(url_for("main.quick_send"))
            begin_write(database)
            claimed = database.execute("INSERT OR IGNORE INTO campaign_tokens(token) VALUES(?)", (campaign_token,))
            if not claimed.rowcount:
                database.rollback()
                session.pop("campaign_token", None)
                flash("本次群发请求已处理，请刷新页面后再创建新任务", "error")
                return redirect(url_for("main.quick_send"))
            for values in prepared:
                database.execute(
                    """INSERT INTO mail_jobs
                       (account_id,recipients,subject,body,is_html,scheduled_at,knowledge_snapshot,
                        template_subject,template_body,knowledge_required,batch_id,account_pool,campaign_send)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                    values + (1 if pool_mode else 0,),
                )
            database.commit()
            session.pop("campaign_token", None)
            flash(f"一键群发已入队：{len(prepared)} 封个性化邮件", "success")
            return redirect(url_for("main.jobs"))

    previews = lookup_knowledge(database, all_emails) if all_emails else {}
    timezone_previews = {
        record["id"]: timezone_preview(estimate_contact_timezone(record))
        for records in previews.values() for record in records
    }
    selected_count = len({email.lower() for email in emails} & {email.lower() for email in selected_emails})
    return render_template(
        "quick_send.html", accounts=accounts_list, recipient_count=selected_count,
        all_emails=all_emails, start_email=start_email, end_email=end_email,
        selected_emails=selected_emails,
        property_count=property_count, campaign_token=campaign_token, previews=previews,
        timezone_previews=timezone_previews,
        default_subject=default_subject, default_body=default_body,
        rentflow_managed=managed, rentflow_opening=opening_message(),
    )


def account_form_values(existing=None):
    """读取新增或编辑发件邮箱表单值。"""
    def value(name, default=""):
        """从 POST 或已有数据库记录中取一个字段值。"""
        if request.method == "POST":
            return request.form.get(name, default).strip()
        return existing[name] if existing else default

    return {
        "label": value("label"), "email_address": value("email_address"),
        "display_name": value("display_name"), "smtp_host": value("smtp_host"),
        "smtp_port": value("smtp_port", "587"), "security": value("security", "starttls"),
        "imap_host": value("imap_host"), "imap_port": value("imap_port", "993"),
        "imap_security": value("imap_security", "ssl"),
        "username": value("username"),
    }


def _insert_mail_account(database, account, source_name="", file_sha256=""):
    """Save a mailbox and its encrypted credential."""
    database.execute(
        """INSERT INTO mail_accounts
           (label,email_address,display_name,smtp_host,smtp_port,security,imap_host,imap_port,imap_security,username,encrypted_password)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        tuple(account[field] for field in (
            "label", "email_address", "display_name", "smtp_host", "smtp_port", "security",
            "imap_host", "imap_port", "imap_security", "username", "encrypted_password",
        )),
    )
    record_source(database, account["email_address"], source_name, file_sha256)


@router.api_route("/accounts/new", methods=("GET", "POST"))
@http_endpoint
@login_required
def account_new():
    """创建并加密保存一个 SMTP 发件邮箱。"""
    if additions_locked(get_db()):
        flash(LOCK_MESSAGE, "error")
        return redirect(url_for("main.accounts"), code=303)
    values = account_form_values()
    if request.method == "POST":
        password = request.form.get("password", "")
        try:
            port = int(values["smtp_port"])
            imap_port = int(values["imap_port"])
            if not (1 <= port <= 65535):
                raise ValueError
            if not (1 <= imap_port <= 65535):
                raise ValueError
            parse_addresses(values["email_address"])
            if not all((values["label"], values["smtp_host"], values["username"], password)):
                raise ValueError("请填写全部必填项")
            if values["security"] not in ("ssl", "starttls", "none"):
                raise ValueError("无效的加密方式")
        except (ValueError, MailValidationError) as exc:
            flash(str(exc) or "SMTP 端口无效", "error")
        else:
            database = get_db()
            begin_write(database)
            if additions_locked(database):
                database.rollback()
                flash(LOCK_MESSAGE, "error")
            elif database.execute(
                "SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=LOWER(?)", (values["email_address"],),
            ).fetchone():
                database.rollback()
                flash("该邮箱已绑定，请在列表里编辑现有配置。", "error")
            else:
                _insert_mail_account(database, dict(values, smtp_port=port, imap_port=imap_port,
                                                   encrypted_password=encrypt_secret(password)))
                database.commit()
                flash("邮箱绑定成功，可以先测试连接", "success")
                return redirect(url_for("main.accounts"))
    return render_template("account_form.html", values=values, editing=False)


@router.api_route("/accounts")
@http_endpoint
@login_required
def accounts():
    """显示已绑定的发件邮箱列表。"""
    database = get_db()
    total = database.execute("SELECT COUNT(*) AS n FROM mail_accounts").fetchone()['n']
    pages = max(1, (total + 49) // 50)
    page = max(1, min(request.args.get('page', 1, type=int), pages))
    rows = database.execute("SELECT * FROM mail_accounts ORDER BY id DESC LIMIT 50 OFFSET ?", ((page-1)*50,)).fetchall()
    audit_total = database.execute("SELECT COUNT(*) AS n FROM mail_account_audit").fetchone()['n']
    audit_pages = max(1, (audit_total + 49) // 50)
    audit_page = max(1, min(request.args.get('audit_page', 1, type=int), audit_pages))
    audit = database.execute("SELECT * FROM mail_account_audit ORDER BY id DESC LIMIT 50 OFFSET ?", ((audit_page-1)*50,)).fetchall()
    return render_template("accounts.html", accounts=rows, additions_locked=additions_locked(database), audit=audit,
                           drafts=database.execute('SELECT id,email_address,label,config_issue FROM mail_account_drafts ORDER BY id DESC LIMIT 200').fetchall(),
                           total=total, page=page, pages=pages, audit_total=audit_total, audit_page=audit_page, audit_pages=audit_pages)


@router.api_route("/accounts/import", methods=("GET", "POST"))
@http_endpoint
@login_required
def account_import():
    """Import Mailcow accounts and test the server configuration from each row."""
    if additions_locked(get_db()):
        flash(LOCK_MESSAGE, "error")
        return redirect(url_for("main.accounts"), code=303)
    results = []
    if request.method == "POST":
        save_only=request.form.get('import_mode')=='save'
        if request.form.get('import_mode')=='verify':
            from .operating_mode import local_only
            if local_only(current_runtime):
                flash('本地模式请先保存账号；真实连接测试等待服务器恢复后进行。','error')
                return render_template('account_import.html',results=[],max_accounts=MAX_IMPORT_ACCOUNTS),400
        try:
            upload = request.files.get("file")
            if not upload or not upload.filename:
                raise ValueError("请选择邮箱配置文件。")
            results = parse_account_file(upload,allow_incomplete=save_only)
            upload.stream.seek(0)
            file_sha256 = hashlib.sha256(upload.stream.read(1024 * 1024 + 1)).hexdigest()
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            database = get_db()
            if save_only:
                from .account_drafts import save_import
                save_import(database,results,upload.filename,file_sha256)
                return render_template('account_import.html',results=results,max_accounts=MAX_IMPORT_ACCOUNTS),200,{'Cache-Control':'no-store'}
            known = {row["email_address"].lower() for row in database.execute(
                "SELECT email_address FROM mail_accounts"
            ).fetchall()}
            database.commit()
            candidates = []
            for row in results:
                password = row.pop("password")
                settings = row.pop("settings")
                if row["status"]:
                    continue
                address = row["email_address"]
                if address in known:
                    row["status"] = "已有绑定或在文件中重复，已跳过"
                    continue
                known.add(address)
                candidates.append((row, {
                    **settings, "email_address": address, "username": address,
                    "label": row["label"], "display_name": row["display_name"],
                    "encrypted_password": encrypt_secret(password),
                }))

            if candidates:
                app = current_runtime._get_current_object()
                with ThreadPoolExecutor(max_workers=min(5, len(candidates))) as executor:
                    checks = list(executor.map(lambda item: check_account(app, item[1]), candidates))
                begin_write(database)
                if additions_locked(database):
                    database.rollback()
                    flash(LOCK_MESSAGE, "error")
                    return redirect(url_for("main.accounts"), code=303)
                for (row, account), status in zip(candidates, checks):
                    row.update(status)
                    if any(status.values()):
                        row["status"] = "连接测试失败，未绑定"
                    elif database.execute(
                        "SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=?", (account["email_address"],),
                    ).fetchone():
                        row["status"] = "已被其他请求绑定，已跳过"
                    else:
                        _insert_mail_account(database, account, upload.filename, file_sha256)
                        row["status"] = "已绑定"
                database.commit()
    return render_template("account_import.html", results=results, max_accounts=MAX_IMPORT_ACCOUNTS), 200, {
        "Cache-Control": "no-store",
    }


@router.api_route("/accounts/{account_id:int}/edit", methods=("GET", "POST"))
@http_endpoint
@login_required
def account_edit(account_id):
    """更新指定 SMTP 发件邮箱配置。"""
    database = get_db()
    account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        flash("邮箱不存在", "error")
        return redirect(url_for("main.accounts"))
    values = account_form_values(account)
    if request.method == "POST":
        try:
            port = int(values["smtp_port"])
            imap_port = int(values["imap_port"])
            if not (1 <= port <= 65535):
                raise ValueError("SMTP 端口无效")
            if not (1 <= imap_port <= 65535):
                raise ValueError("IMAP 端口无效")
            parse_addresses(values["email_address"])
            if not all((values["label"], values["smtp_host"], values["username"])):
                raise ValueError("请填写全部必填项")
        except (ValueError, MailValidationError) as exc:
            flash(str(exc), "error")
        else:
            password = request.form.get("password", "")
            encrypted = encrypt_secret(password) if password else account["encrypted_password"]
            database.execute(
                """UPDATE mail_accounts SET label=?,email_address=?,display_name=?,smtp_host=?,
                   smtp_port=?,security=?,imap_host=?,imap_port=?,imap_security=?,username=?,
                   encrypted_password=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (values["label"], values["email_address"], values["display_name"], values["smtp_host"],
                 port, values["security"], values["imap_host"], imap_port, values["imap_security"],
                 values["username"], encrypted, account_id),
            )
            database.commit()
            flash("邮箱设置已更新", "success")
            return redirect(url_for("main.accounts"))
    return render_template("account_form.html", values=values, editing=True)


@router.post("/accounts/{account_id:int}/test")
@http_endpoint
@login_required
def account_test(account_id):
    """测试指定邮箱的 SMTP 登录和 IMAP 收件箱访问。"""
    account = get_db().execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        flash("邮箱不存在", "error")
    else:
        get_db().commit()
        status = check_account(current_runtime._get_current_object(), account)
        flash(f"SMTP：{status['smtp'] or '登录成功'}。IMAP：{status['imap'] or '收件箱可访问'}。",
              "error" if any(status.values()) else "success")
    return redirect(url_for("main.accounts"))


@router.post("/accounts/{account_id:int}/delete")
@http_endpoint
@login_required
def account_delete(account_id):
    """删除未被邮件任务引用的发件邮箱。"""
    database = get_db()
    used = database.execute("SELECT 1 FROM mail_jobs WHERE account_id=? LIMIT 1", (account_id,)).fetchone()
    if used:
        flash("该邮箱已有发送记录，不能删除；可以修改其配置", "error")
    else:
        database.execute("DELETE FROM mail_accounts WHERE id=?", (account_id,))
        database.commit()
        flash("邮箱已删除", "success")
    return redirect(url_for("main.accounts"))


@router.api_route("/jobs")
@http_endpoint
@login_required
def jobs():
    """显示最近的邮件任务及其发送状态。"""
    database = get_db()
    total = database.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n']
    pages = max(1, (total + 49) // 50)
    page = max(1, min(request.args.get('page', 1, type=int), pages))
    rows = database.execute(
        """SELECT j.*, a.label AS account_label, l.day AS quota_day, l.used AS quota_used,
                  l.owner,l.available_at,l.last_recipient_key,l.recipient_available_at,
                  l.pending_recipient_key,l.pending_recipient_delay
           FROM mail_jobs j JOIN mail_accounts a ON a.id=j.account_id
           LEFT JOIN send_limits l ON l.account_id=j.account_id
           ORDER BY CASE WHEN j.status='sent' THEN 0 ELSE 1 END,j.id DESC LIMIT 50 OFFSET ?""",
        ((page - 1) * 50,),
    ).fetchall()
    try:
        zone = ZoneInfo(current_runtime.config["APP_TIMEZONE"])
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    now = datetime.now(zone)
    tomorrow = now.date() + timedelta(days=1)
    limit = current_runtime.config["MAIL_DAILY_LIMIT"]
    quota_waits = {job["id"]: tomorrow.isoformat() for job in rows
                   if limit > 0 and job["status"] == "queued"
                   and job["scheduled_at"] <= now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                   and job["quota_day"] == now.date().isoformat() and job["quota_used"] >= limit}
    recipient_waits = {}
    scheduled_enabled, _ = inquiry_settings(database)
    for job in rows:
        if job["status"] != "queued":
            continue
        if job["scheduled_inquiry"] and not scheduled_enabled:
            recipient_waits[job["id"]] = "定时自动发送已暂停"
            continue
        if job["id"] in quota_waits:
            continue
        if job["scheduled_inquiry"]:
            cross_wait = database.execute(
                "SELECT available_at FROM recipient_delivery_limits WHERE destination=?",
                (recipient_key(job["recipients"], job["cc"], job["bcc"]),),
            ).fetchone()
            if cross_wait and cross_wait["available_at"] > now.timestamp():
                earliest = datetime.fromtimestamp(cross_wait["available_at"], zone)
                recipient_waits[job["id"]] = "交叉发送等待：同一收件人最早 " + earliest.strftime("%Y-%m-%d %H:%M:%S")
                continue
        deadline = 0 if job["external_thread_key"] else recipient_deadline(
            job, recipient_key(job["recipients"], job["cc"], job["bcc"]), now.timestamp())
        if deadline > now.timestamp():
            earliest = datetime.fromtimestamp(deadline, zone)
            if job["scheduled_at"] < earliest.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"):
                recipient_waits[job["id"]] = "换收件人最早 " + earliest.strftime("%Y-%m-%d %H:%M:%S")
        if not merge_work_clock(job, now.astimezone(timezone.utc)):
            job_zone = job_timezone(job)
            start_hour, end_hour = working_hours_config(current_runtime.config)
            waiting = next_working_window(job_zone, now.astimezone(timezone.utc), start_hour, end_hour,
                                          weekdays_only=bool(job["scheduled_inquiry"]))
            if job_zone:
                try:
                    waiting_text = waiting.astimezone(ZoneInfo(job_zone)).strftime("%m-%d %H:%M")
                except (ZoneInfoNotFoundError, ValueError):
                    waiting_text = waiting.astimezone(zone).strftime("%m-%d %H:%M")
                recipient_waits[job["id"]] = f"收件人工作时间 {waiting_text} 起发送"
            else:
                recipient_waits[job["id"]] = "等待收件人工作时间"
    has_active = database.execute("SELECT 1 FROM mail_jobs WHERE status IN ('queued','sending') LIMIT 1").fetchone() is not None
    return render_template("jobs.html", jobs=rows, quota_waits=quota_waits, recipient_waits=recipient_waits,
                           page=page, pages=pages, total=total, has_active=has_active)


@router.post("/jobs/{job_id:int}/cancel")
@http_endpoint
@login_required
def job_cancel(job_id):
    """取消尚未开始发送的邮件任务。"""
    database = get_db()
    database.execute("UPDATE mail_jobs SET status='cancelled' WHERE id=? AND status='queued'", (job_id,))
    database.commit()
    flash("任务已取消", "success")
    return redirect(url_for("main.jobs"))


@router.post("/jobs/{job_id:int}/retry")
@http_endpoint
@login_required
def job_retry(job_id):
    """把失败或已取消的邮件重新放回发送队列。"""
    database = get_db()
    result = database.execute(
        """UPDATE mail_jobs SET status='queued', scheduled_at=?, error_message=''
           WHERE id=? AND status IN ('failed','cancelled') AND delivery_stage<>'unknown' AND error_message NOT LIKE ?
           AND error_message NOT LIKE ?""",
        (datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), job_id,
         "邮件已部分提交%", "%投递结果待确认%"),
    )
    if result.rowcount:
        database.execute("UPDATE rental_tasks SET status='queued',note='人工从发送记录重试',updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='blocked'",(job_id,))
    database.commit()
    if result.rowcount:
        flash("任务已重新加入队列", "success")
    else:
        flash("此任务不能直接重试。请核对投递结果，或仅针对明确被拒收的地址新建任务。", "error")
    return redirect(url_for("main.jobs"))


@router.post("/jobs/{job_id:int}/delete")
@http_endpoint
@login_required
def job_delete(job_id):
    """删除本地发送记录，不影响已经发送到邮箱的邮件。"""
    database = get_db()
    if not database.execute("DELETE FROM mail_jobs WHERE id=? AND status<>'sending'", (job_id,)).rowcount:
        database.commit()
        flash("任务正在发送或不存在","error")
        return redirect(url_for("main.jobs"))
    database.commit()
    flash("发送记录已删除", "success")
    return redirect(url_for("main.jobs"))


@router.post("/auto-reply/logs/{message_id:int}/delete")
@http_endpoint
@login_required
def auto_reply_log_delete(message_id):
    """删除自动回复记录并保留去重标记，避免邮件再次被自动回复。"""
    database = get_db()
    database.execute("BEGIN IMMEDIATE")
    if request.form.get('grouped') == '1':
        row = database.execute('SELECT sender FROM auto_reply_messages WHERE id=?', (message_id,)).fetchone()
        if row:
            sender = row['sender'].strip().lower()
            active = database.execute("SELECT 1 FROM auto_reply_messages WHERE LOWER(TRIM(sender))=? AND status IN ('processing','retrying') LIMIT 1", (sender,)).fetchone()
            if active:
                database.commit()
                flash('该客户仍有处理中的回复，请处理完成后再删除汇总显示', 'error')
                return redirect(url_for('main.auto_reply_logs'))
            latest = database.execute('SELECT MAX(id) AS n FROM auto_reply_messages WHERE LOWER(TRIM(sender))=?', (sender,)).fetchone()['n']
            database.execute('INSERT INTO auto_reply_log_visibility(sender,hidden_through_id) VALUES(?,?) ON CONFLICT(sender) DO UPDATE SET hidden_through_id=excluded.hidden_through_id', (sender, latest))
            flash('该邮箱汇总已从页面移除，底层去重、轮数和处理记录保留；新来信处理后重新显示', 'success')
        database.commit()
        return redirect(url_for('main.auto_reply_logs'))
    row = database.execute(
        "SELECT account_id,message_id,status FROM auto_reply_messages WHERE id=?", (message_id,)
    ).fetchone()
    if row and row["status"] in ("processing","retrying"):
        database.commit()
        flash("请先暂停会话并等待当前处理完成","error")
        return redirect(url_for("main.auto_reply_logs"))
    if row:
        database.execute(
            "INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)",
            (row["account_id"], row["message_id"]),
        )
        database.execute("DELETE FROM auto_reply_messages WHERE id=?", (message_id,))
        database.commit()
        flash("自动回复记录已删除，系统仍会保留该邮件的去重标记", "success")
    else:
        flash("自动回复记录不存在", "error")
    return redirect(url_for("main.auto_reply_logs"))


@router.get("/health")
@http_endpoint
def health():
    """提供无需登录的健康检查接口。"""
    return {"status": "ok"}


@router.get("/health/ready")
@http_endpoint
def readiness():
    """检查业务数据库和队列连接，供容器健康检查使用。"""
    try:
        get_db().execute("SELECT 1")
        if current_runtime.config.get("QUEUE_BACKEND") == "celery":
            import redis

            with redis.from_url(
                current_runtime.config["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2
            ) as client:
                client.ping()
    except Exception:
        current_runtime.logger.warning("就绪检查失败：数据库或 Redis 不可用")
        return {"status": "unavailable"}, 503
    return {"status": "ok"}


@router.get("/health/detailed")
@http_endpoint
def detailed_health():
    """返回监控快照，不触发实际推送。"""
    from .monitor import snapshot
    result = snapshot()
    return result, (200 if result["status"] == "ok" else 503)

# Register rental operations on the shared authenticated router.
from . import rental_routes  # noqa: E402,F401
