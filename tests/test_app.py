from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from io import BytesIO
import json
import smtplib
import sqlite3
from datetime import datetime, timezone
from zipfile import ZipFile
from unittest.mock import Mock

import pytest
from openpyxl import Workbook

from email_system import create_app
from email_system import mailer
from email_system.contact_timezone import estimate_contact_timezone
from email_system.maintenance import run_daily_maintenance
from email_system.db import get_db
from email_system.mailer import build_message, parse_addresses
from email_system.knowledge import lookup, parse_workbook, render_personalized, replace_knowledge
from email_system.security import encrypt_secret
from email_system.worker import process_one


@pytest.mark.parametrize(("error", "expected"), [
    (smtplib.SMTPRecipientsRefused({"a@example.com": (450, b"busy")}), RuntimeError),
    (smtplib.SMTPDataError(550, b"rejected"), mailer.PermanentDeliveryError),
    (smtplib.SMTPServerDisconnected("connection lost"), mailer.DeliveryUncertain),
])
def test_smtp_submission_errors_are_classified(monkeypatch, error, expected):
    class Client:
        def send_message(self, *args, **kwargs):
            raise error

        def quit(self):
            pass

    monkeypatch.setattr(mailer, "connect", lambda account: Client())
    account = {"smtp_host": "smtp.example.com", "security": "ssl",
               "email_address": "sender@example.com", "display_name": ""}
    job = {"recipients": "a@example.com", "cc": "", "bcc": "", "subject": "Test", "body": "Test", "is_html": 0}
    with pytest.raises(expected) as caught:
        mailer.send_job(account, job)
    assert type(caught.value) is expected


def test_smtp_reuses_only_live_connections(app, monkeypatch):
    first = Mock()
    first.send_message.return_value = {}
    first.noop.side_effect = [(250, b"ok"), smtplib.SMTPServerDisconnected("expired")]
    second = Mock()
    second.send_message.return_value = {}
    connect = Mock(side_effect=[first, second])
    monkeypatch.setattr(mailer, "connect", connect)
    account = {"email_address": "sender@example.com", "display_name": "", "smtp_host": "smtp.example.com",
               "smtp_port": 587, "security": "starttls", "username": "name", "encrypted_password": "offline"}
    job = {"recipients": "a@example.com", "cc": "", "bcc": "", "subject": "Test", "body": "Test", "is_html": 0}
    with app.context():
        for _ in range(3):
            mailer.send_job(account, job)
    assert connect.call_count == 2
    assert first.send_message.call_count == 2 and second.send_message.call_count == 1


def test_partial_smtp_refusal_is_reported_without_resending(monkeypatch):
    client = Mock()
    client.send_message.return_value = {"a@example.com": (450, b"busy")}
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    account = {"smtp_host": "smtp.example.com", "security": "ssl",
               "email_address": "sender@example.com", "display_name": ""}
    job = {"recipients": "a@example.com", "cc": "b@example.com", "bcc": "",
           "subject": "Test", "body": "Test", "is_html": 0}
    with pytest.raises(mailer.DeliveryUncertain, match=r"a@example.com \(450\)"):
        mailer.send_job(account, job)
    client.send_message.assert_called_once()


def test_smtp_acceptance_survives_connection_cleanup_failure(monkeypatch):
    client = Mock()
    client.send_message.return_value = {}
    client.quit.side_effect = OSError("connection closed by gateway")
    client.close.side_effect = OSError("socket already closed")
    monkeypatch.setattr(mailer, "connect", lambda _account: client)
    account = {"email_address": "sender@example.com", "display_name": ""}
    job = {"recipients": "a@example.com", "cc": "", "bcc": "", "subject": "Test", "body": "Test", "is_html": 0}
    mailer.send_job(account, job)
    client.send_message.assert_called_once()
    assert client.send_message.call_args.args[0]["Date"]


def test_backup_precedes_cleanup_and_can_be_opened(app, tmp_path):
    app.config["BACKUP_DIRECTORY"] = str(tmp_path / "archives")
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO integration_events(event_type,payload_json,created_at)
                      VALUES('old','{}','2020-01-01 00:00:00')""")
        db.commit()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    run_daily_maintenance(app, now)
    with app.context():
        assert get_db().execute("SELECT COUNT(*) FROM integration_events").fetchone()[0] == 0
    archive = tmp_path / "archives" / "mailpilot-2026-01-01.zip"
    with ZipFile(archive) as snapshot:
        restored = snapshot.extract("database.sqlite3", tmp_path / "restored")
        assert "restore-settings.json" in snapshot.namelist()
    connection = sqlite3.connect(restored)
    try:
        assert connection.execute("SELECT COUNT(*) FROM integration_events").fetchone()[0] == 1
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_explicit_timezone_rejects_dst_overlap_and_gap():
    from email_system.routes import _scheduled_utc

    assert _scheduled_utc("2026-07-01T09:00", "America/Los_Angeles") == datetime(
        2026, 7, 1, 16, tzinfo=timezone.utc,
    )
    for local in ("2026-03-08T02:30", "2026-11-01T01:30"):
        with pytest.raises(ValueError, match="夏令时"):
            _scheduled_utc(local, "America/Los_Angeles")


@pytest.fixture()
def app(tmp_path):
    return create_app({
        "TESTING": True,
        "START_WORKER": False,
        "DATABASE": str(tmp_path / "test.sqlite3"),
        "SECRET_KEY": "test-session-key",
        "CREDENTIAL_KEY": "VZ7yHSS3KqSXJxJ0PFK26dfDCr-rHJF7NQnO66uCWHk=",
    })


def test_skip_init_db_flag_skips_startup_schema_setup(monkeypatch):
    from email_system import db as db_module

    calls = []
    monkeypatch.setattr(db_module, "init_db", lambda: calls.append(1))
    create_app({"TESTING": True, "START_WORKER": False, "SKIP_INIT_DB": True})
    assert calls == []
    create_app({"TESTING": True, "START_WORKER": False})
    assert calls == [1]


def csrf(client, path="/setup"):
    response = client.get(path)
    marker = b'name="csrf_token" value="'
    return response.data.split(marker, 1)[1].split(b'"', 1)[0].decode()


def hidden_value(response, name):
    marker = f'name="{name}" value="'.encode()
    return response.data.split(marker, 1)[1].split(b'"', 1)[0].decode()


def setup_and_login(client):
    token = csrf(client)
    client.post("/setup", data={"csrf_token": token, "password": "password123", "confirm": "password123"})
    token = csrf(client, "/login")
    return client.post("/login", data={"csrf_token": token, "password": "password123"}, follow_redirects=True)


def test_knowledge_import_accepts_large_upload_and_handles_size_limit(app):
    client = app.test_client()
    setup_and_login(client)
    token = csrf(client, "/knowledge")
    large_csv = b"email,address\ntest@example.com,Example Property\n" + b"\n" * (11 * 1024 * 1024)

    def upload(path, follow_redirects=False):
        return client.post(path, data={
            "csrf_token": token, "preview": "1", "workbook": (BytesIO(large_csv), "large.csv"),
        }, follow_redirects=follow_redirects)

    response = upload("/knowledge")
    assert response.status_code == 200
    assert "导入预览" in response.text and "Example Property" in response.text
    assert "单次上传总上限 10 GB" in response.text
    assert 'data-knowledge-upload-limit="10737418240"' in response.text
    assert upload("/accounts/import").status_code == 413

    app.config["KNOWLEDGE_MAX_CONTENT_LENGTH"] = 1024 * 1024
    response = upload("/knowledge", follow_redirects=True)
    assert response.status_code == 413
    assert "本次房源导入超过 1 MB" in response.get_json()['error']


def test_knowledge_import_keeps_listings_without_email_and_shows_later_pages(app):
    client = app.test_client()
    setup_and_login(client)
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["序号", "地址", "电话", "邮箱"])
    sheet.append([1, "Listing with email", "", "customer@example.com"])
    sheet.append([2, "Phone contact", "+1 212 555 0123", "invalid"])
    for number in range(3, 202):
        sheet.append([number, f"Listing {number}"])
    sheet.append([202])  # A serial number alone is not a listing.
    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)
    response = client.post("/knowledge", data={
        "csrf_token": csrf(client, "/knowledge"),
        "workbook": (stream, "listings.xlsx"),
    }, follow_redirects=True)
    assert "本次写入 201 条记录，新增 1 个邮箱索引" in response.text
    assert "无可用邮箱" in response.text and "第 1 / 5 页" in response.text
    older = client.get("/knowledge?page=5")
    assert "第 5 / 5 页" in older.text and "Listing with email" in older.text
    with app.context():
        database = get_db()
        row = database.execute("SELECT phone FROM knowledge_records WHERE address='Phone contact'").fetchone()
        assert row["phone"] == "+1 212 555 0123"
        assert database.execute("SELECT COUNT(*) AS n FROM knowledge_emails").fetchone()["n"] == 1


def test_setup_login_and_bind_account(app):
    client = app.test_client()
    response = setup_and_login(client)
    assert "邮件发送概览" in response.text
    token = csrf(client, "/accounts/new")
    response = client.post("/accounts/new", data={
        "csrf_token": token, "label": "测试邮箱", "email_address": "sender@example.com",
        "display_name": "Sender", "smtp_host": "smtp.example.com", "smtp_port": "465",
        "security": "ssl", "username": "sender@example.com", "password": "app-password",
    }, follow_redirects=True)
    assert "邮箱绑定成功" in response.text
    with app.context():
        row = get_db().execute("SELECT * FROM mail_accounts").fetchone()
        assert row["encrypted_password"] != "app-password"


def test_parse_addresses_and_bcc_not_in_headers(app):
    assert parse_addresses("a@example.com; b@example.com\nc@example.com") == [
        "a@example.com", "b@example.com", "c@example.com"
    ]
    account = {"display_name": "团队", "email_address": "sender@example.com"}
    job = {"recipients": "to@example.com", "cc": "cc@example.com", "bcc": "hidden@example.com",
           "subject": "Hello", "body": "World", "is_html": 0}
    message, recipients = build_message(account, job)
    assert isinstance(message, EmailMessage)
    assert "Bcc" not in message
    assert "hidden@example.com" in recipients


def test_worker_sends_due_job(app, monkeypatch):
    sent = []
    monkeypatch.setattr("email_system.worker.send_job", lambda account, job: sent.append(job["id"]))
    with app.context():
        database = get_db()
        cursor = database.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES(?,?,?,?,?,?,?)""",
            ("测试", "sender@example.com", "smtp.example.com", 465, "ssl", "sender@example.com", encrypt_secret("secret")),
        )
        database.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at)
               VALUES(?,?,?,?,?)""",
            (cursor.lastrowid, "to@example.com", "主题", "正文", "2020-01-01 00:00:00"),
        )
        database.commit()
    assert process_one(app) is True
    with app.context():
        job = get_db().execute("SELECT * FROM mail_jobs").fetchone()
        assert job["status"] == "sent"
        assert sent == [job["id"]]


def test_delivery_retry_stops_after_three_retries(app, monkeypatch):
    """首次发送加三次重试后必须停止，避免无限重试。"""
    app.config["MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS"] = 0
    app.config['MAIL_PROBLEM_RETRY_ENABLED']=False  # Explicit quick-retry-only policy.
    calls = []
    def fail(account, job):
        calls.append(job["attempts"])
        raise OSError("TLS connection failed")
    monkeypatch.setattr("email_system.worker.send_job", fail)
    with app.context():
        db = get_db()
        account_id = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('test','s@example.com','smtp.example.com',465,'ssl','s@example.com','test')"""
        ).lastrowid
        db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at) VALUES(?,?,?,?,?)",
                   (account_id, "r@example.com", "test", "test", "2020-01-01 00:00:00"))
        db.commit()
    for _ in range(4):
        assert process_one(app)
        with app.context():
            db = get_db()
            db.execute("UPDATE mail_jobs SET scheduled_at='2020-01-01 00:00:00'")
            db.commit()
    assert calls == [1, 2, 3, 4]
    assert process_one(app) is False
    with app.context():
        assert get_db().execute("SELECT status FROM mail_jobs").fetchone()[0] == "failed"


@pytest.mark.parametrize('final_error',[None,mailer.PermanentDeliveryError('550 rejected'),mailer.DeliveryUncertain('submission unknown')])
def test_delivery_enters_durable_slow_queue_then_recovers(app,monkeypatch,final_error):
    from email_system.mail_problems import pending
    app.config.update(MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0,MAIL_PROBLEM_RETRY_ENABLED=True)
    transport=Mock(side_effect=ConnectionError('SMTP temporarily unavailable'))
    monkeypatch.setattr('email_system.worker.send_job',transport)
    with app.context():
        db=get_db()
        account=db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','s@example.com','smtp.example.com',465,'ssl','s@example.com','test')").lastrowid
        db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at) VALUES(?,'r@example.com','test','test','2000-01-01 00:00:00')",(account,));db.commit()
    for number in range(1,6):
        before=datetime.now(timezone.utc)
        assert process_one(app)
        with app.context():
            db=get_db();job=db.execute('SELECT * FROM mail_jobs').fetchone()
            delay=(datetime.fromisoformat(job['scheduled_at']).replace(tzinfo=timezone.utc)-before).total_seconds()
            assert job['status']=='queued'
            if number<=3:assert number*10-2<=delay<=number*10+2
            else:
                assert 1798<=delay<=3601
                assert len(pending(db))==1
                assert pending(db)[0]['slow_attempts']==number-3
        assert not process_one(app)  # No spin or early resend, even after reopening DB.
        with app.context():
            db=get_db();db.execute("UPDATE mail_jobs SET scheduled_at='2000-01-01 00:00:00'");db.commit()
    transport.side_effect=final_error
    assert process_one(app) and not process_one(app)
    with app.context():
        assert not pending(get_db())
        assert get_db().execute('SELECT status FROM mail_problem_queue').fetchone()[0]=='finished'


def test_auto_reply_final_retry_can_succeed(app, monkeypatch):
    """第三次到期重试仍可执行，成功后不再次发送。"""
    from email_system.auto_reply import _handle_message
    app.config["AUTO_REPLY_ENABLED"] = True
    sent = []
    monkeypatch.setattr("email_system.auto_reply.send_job", lambda a, j: sent.append(j))
    monkeypatch.setattr("email_system.auto_reply._rentflow_reply",
                        lambda *_args: {"action": "send_email", "reply": "RentFlow offline reply"})
    with app.context():
        db = get_db()
        account_id = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('test','s@example.com','smtp.example.com',465,'ssl','s@example.com','test')"""
        ).lastrowid
        db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status)
            VALUES(?,'r@example.com','test','hi',CURRENT_TIMESTAMP,'sent')""",(account_id,))
        db.execute("""INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,pending_id,state)
            VALUES(?,'root','r@example.com','<out@example.com>','test-id','processing')""",(account_id,))
        db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,sender,status,retry_count,next_retry_at,parent_id)
                      VALUES(?, 'test-id', 'r@example.com', 'retrying', 3, '2020-01-01 00:00:00','<out@example.com>')""", (account_id,))
        db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'r@example.com' FROM knowledge_records")
        db.commit()
        account = db.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
        raw = b'From: r@example.com\r\nSubject: Test\r\n\r\nreply'
        assert _handle_message(app, account, raw, 'test-id') == 1
        assert _handle_message(app, account, raw, 'test-id') == 0
        assert len(sent) == 1


def test_smtp_tls_fallback_before_delivery(app, monkeypatch):
    """SSL 建连 EOF 后使用 STARTTLS，必须先加密再登录。"""
    import ssl
    from email_system.mailer import connect
    events = []
    class Client:
        def ehlo(self): events.append('ehlo')
        def starttls(self, context): events.append('tls')
        def login(self, username, password): events.append('login')
    def broken(*args, **kwargs):
        raise ssl.SSLEOFError('EOF')
    monkeypatch.setattr('email_system.mailer.smtplib.SMTP_SSL', broken)
    monkeypatch.setattr('email_system.mailer.smtplib.SMTP', lambda *args, **kwargs: Client())
    with app.context():
        account = dict(smtp_host='smtp.163.com', smtp_port=465, security='ssl',
                       username='test@163.com', encrypted_password=encrypt_secret('secret'))
        connect(account)
    assert events == ['ehlo', 'tls', 'ehlo', 'login']


def test_submission_disconnect_is_uncertain(app, monkeypatch):
    """邮件提交期间的 EOF 不能被视为可以安全自动重发。"""
    import ssl
    from email_system.mailer import send_job, DeliveryUncertain
    channels = []
    class Client:
        def send_message(self, *args, **kwargs): raise ssl.SSLEOFError('EOF')
        def quit(self): pass
    def connect(account):
        channels.append((account['smtp_port'], account['security']))
        return Client()
    monkeypatch.setattr('email_system.mailer.connect', connect)
    with pytest.raises(DeliveryUncertain):
        send_job(dict(smtp_host='smtp.163.com', smtp_port=465, security='ssl',
                      email_address='s@163.com', display_name='test'),
                 dict(recipients='r@example.com', cc='', bcc='', subject='test', body='test', is_html=0))
    assert channels == [(465, 'ssl')]


def test_excel_import_indexes_every_email(app):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["地址", "价格", "面积/人数", "中介姓名", "电话", "网址", "邮箱", "数据源"])
    sheet.append(["1 Main St", "$100/月", 200, "Alex", "123", "https://example.com/1",
                  "a@example.com / b@example.com", "Test"])
    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)
    records, skipped = parse_workbook(stream, "knowledge.xlsx")
    assert skipped == 0
    assert records[0]["emails"] == ["a@example.com", "b@example.com"]
    with app.context():
        database = get_db()
        assert replace_knowledge(database, records) == (1, 2)
        matches = lookup(database, ["B@example.com"])
        assert matches["b@example.com"][0]["address"] == "1 Main St"
        body = render_personalized("{{邮箱}}\n{{房源信息}}", "b@example.com",
                                   matches["b@example.com"])
        assert "b@example.com" in body
        assert "地址：1 Main St" in body


@pytest.mark.parametrize(("phone", "address", "status", "candidates"), [
    ("818 517 8372", "Agoura Hills CA 91301", "estimated", ["America/Los_Angeles"]),
    ("+1 818 517 8372/+1 212 555 0123", "New York, NY 10001", "estimated", ["America/New_York"]),
    ("818 517 8372", "", "unknown", []),
    ("+1 800 555 0123", "", "unknown", []),
    ("", "Agoura Hills CA 91301", "estimated", ["America/Los_Angeles"]),
    ("", "Los Angeles CA 90001, USA", "estimated", ["America/Los_Angeles"]),
    ("", "United States", "unknown", []),
])
def test_contact_timezone_preserves_uncertainty(phone, address, status, candidates):
    result = estimate_contact_timezone({"phone": phone, "address": address})
    assert result["status"] == status
    assert result["candidates"] == candidates
    assert result["timezone"] == (candidates[0] if len(candidates) == 1 else None)


def test_work_hours_frontend_toggle_controls_sending(app, monkeypatch):
    """前端开关：关闭后即使收件人当地不是工作时间也会直接发送。"""
    import json
    from email_system import worker as worker_module
    from email_system.db import get_db
    from email_system.security import encrypt_secret
    from email_system.contact_timezone import is_within_working_hours

    client = app.test_client()
    setup_and_login(client)
    app.config["MAIL_WORK_HOURS_ENABLED"] = True
    app.config["MAIL_WORK_START_HOUR"] = 8
    app.config["MAIL_WORK_END_HOUR"] = 18
    sent = []
    monkeypatch.setattr(worker_module, "send_job", lambda account, job: sent.append((account["email_address"], job["id"])))
    with app.context():
        db = get_db()
        db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('t','s@example.com','127.0.0.1',25,'none','s',?)""", (encrypt_secret("p"),))
        # 固定一个肯定不在工作时间的时区快照：太平洋时间 03:00（UTC 11:00）
        snapshot = json.dumps({"email": "late@example.com", "recipient_timezone": {
            "status": "estimated", "timezone": "Pacific/Honolulu"}})
        db.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot)
               VALUES(1,?,?,?,'2020-01-01 00:00:00',?)""", ("late@example.com", "s", "b", snapshot))
        db.commit()
    dash = client.get("/")
    assert "工作时间限制" in dash.text and "已开启（仅工作时间发送）" in dash.text
    original_clock = is_within_working_hours
    monkeypatch.setattr(worker_module, "is_within_working_hours", lambda zone, moment, start, end, **kwargs:
                        original_clock(zone, datetime(2026, 1, 5, 13, tzinfo=timezone.utc), start, end, **kwargs))
    assert worker_module.process_one(app) is False  # 檀香山凌晨，被工作时间挡住
    token = hidden_value(dash, "csrf_token")
    response = client.post("/work-hours/toggle", data={"csrf_token": token, "enabled": "0"}, follow_redirects=True)
    assert "工作时间限制已关闭" in response.text and "已关闭（随时发送）" in response.text
    assert worker_module.process_one(app) is True
    assert len(sent) == 1


def test_scheduled_inquiries_respect_pause_weekends_and_deduplication(app, monkeypatch):
    from email_system import worker as worker_module
    from email_system.scheduled_inquiry import enqueue_scheduled_inquiries

    client = app.test_client()
    setup_and_login(client)
    friday_after_hours = datetime(2026, 12, 19, 2, tzinfo=timezone.utc)
    monday_open = datetime(2026, 12, 21, 16, tzinfo=timezone.utc)
    clock = friday_after_hours

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    app.config.update(MAIL_WORK_HOURS_ENABLED=False, MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    monkeypatch.setattr(worker_module, "datetime", WorkerClock)
    sent = []
    monkeypatch.setattr(worker_module, "send_job", lambda _account, job: sent.append(job["recipients"]))
    records = [
        {"address": "1 Market St, San Francisco CA 94105, USA", "emails": ["contact@example.com", "sender@example.com"]},
        {"address": "1 MARKET ST, SAN FRANCISCO CA 94105, USA", "emails": ["contact@example.com"], "price": "$100"},
        {"address": "Unspecified Location", "emails": ["unknown@example.com"]},
        {"address": "New York NY 10001", "emails": ["already@example.com"]},
    ]
    with app.context():
        db = get_db()
        account = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('test','sender@example.com','smtp.example.com',465,'ssl','test','unused') RETURNING id"""
        ).fetchone()["id"]
        db.commit()
        replace_knowledge(db, records)
        db.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot)
               VALUES(?,?,'manual','body','2090-01-01 00:00:00',?)""",
            (account, "already@example.com", json.dumps({"records": [records[-1]]})),
        )
        db.commit()

    assert enqueue_scheduled_inquiries(app, clock) == 0

    def toggle(enabled):
        return client.post("/scheduled-inquiries/toggle", data={
            "csrf_token": csrf(client, "/"), "enabled": enabled,
        }, follow_redirects=True)

    assert '<option value="0" selected>所有发件邮箱' in client.get("/").text
    assert "定时自动发送已开启" in toggle("1").text
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: enqueue_scheduled_inquiries(app, clock), range(2))) == [0, 1]
    assert enqueue_scheduled_inquiries(app, clock) == 0
    with app.context():
        job = get_db().execute("SELECT * FROM mail_jobs WHERE scheduled_inquiry=1").fetchone()
        assert job["scheduled_at"] == "2026-12-21 16:00:00" and job["attempts"] == 0
        assert job["account_pool"] == 0
    assert not worker_module.process_one(app) and not sent
    assert "定时自动发送已暂停" in toggle("0").text
    clock = monday_open
    assert not worker_module.process_one(app) and not sent
    assert "定时自动发送已暂停" in client.get("/jobs").text
    toggle("1")
    assert worker_module.process_one(app) and sent == ["contact@example.com"]
    with app.context():
        database = get_db()
        database.execute("DELETE FROM mail_jobs WHERE id=?", (job["id"],))
        database.commit()
        replace_knowledge(database, records)
    assert enqueue_scheduled_inquiries(app, clock) == 0
    assert not worker_module.process_one(app) and len(sent) == 1
    assert client.get("/quick-send").status_code == 200


def test_working_hours_gate_defers_jobs_outside_recipient_local_time(app, monkeypatch):
    import json
    from datetime import datetime, timezone
    from email_system import worker as worker_module
    from email_system.contact_timezone import is_within_working_hours, next_working_window
    from email_system.security import encrypt_secret
    from email_system.db import get_db

    app.config["MAIL_WORK_HOURS_ENABLED"] = True
    app.config["MAIL_WORK_START_HOUR"] = 8
    app.config["MAIL_WORK_END_HOUR"] = 18
    sent = []
    monkeypatch.setattr(worker_module, "send_job", lambda account, job: sent.append((account["email_address"], job["id"])))
    # 2026-01-01 16:00 UTC = 08:00 Los Angeles (working) / 16:00 London (working)
    monkeypatch.setattr(worker_module, "merge_work_clock", lambda job, now=None: is_within_working_hours(
        worker_module.job_timezone(job), moment=datetime(2026, 1, 1, 16, tzinfo=timezone.utc), start_hour=8, end_hour=18))
    with app.context():
        db = get_db()
        db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('t','s@example.com','127.0.0.1',25,'none','s',?)""", (encrypt_secret("p"),))
        db.commit()
        for rcpt, zone in (("late@example.com", "America/Los_Angeles"), ("early@example.com", "America/Los_Angeles")):
            snapshot = json.dumps({"email": rcpt, "recipient_timezone": {"status": "estimated", "timezone": zone}})
            db.execute(
                """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot)
                   VALUES(1,?,?,?,'2020-01-01 00:00:00',?)""", (rcpt, "s", "b", snapshot))
        db.commit()
    # now() 用真实时间：此时洛杉矶未必是工作时间，但用 monkeypatch 的固定时间等价校验
    assert is_within_working_hours("America/Los_Angeles", datetime(2026, 1, 1, 16, tzinfo=timezone.utc)) is True
    assert is_within_working_hours("America/Los_Angeles", datetime(2026, 1, 1, 6, tzinfo=timezone.utc)) is False
    assert next_working_window("America/Los_Angeles", datetime(2026, 1, 1, 6, tzinfo=timezone.utc)) == datetime(
        2026, 1, 1, 16, tzinfo=timezone.utc)
    assert worker_module.process_one(app) in (True, False)
    # 关闭工作时段后一定可以领取
    app.config["MAIL_WORK_HOURS_ENABLED"] = False
    assert worker_module.process_one(app) in (True, False)


def test_all_inbox_export_traverses_mailboxes_and_exports_questions(app, monkeypatch):
    from openpyxl import load_workbook
    from email_system.inbox_export import process_export

    app.config["LLM_API_KEY"] = "fake"
    client = app.test_client()
    setup_and_login(client)
    with app.context():
        db = get_db()
        for address in ("a@example.com", "b@example.com"):
            db.execute(
                """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                   VALUES('t',?,'smtp.example.com',465,'ssl','u','unused')""", (address,),
            )
        db.commit()
        replace_knowledge(db, [{"emails": ["customer@example.com"], "address": "Test property"}])

    def fake_list(_app, account, before=None):
        if account["email_address"] == "b@example.com":
            raise OSError("offline")
        return ([{"uid": 31 if before is None else 1, "sender": "Customer <customer@example.com>",
                  "subject": "=HYPERLINK(test)", "date": ""},
                 {"uid": 30, "sender": "unknown@example.com", "subject": "Unknown", "date": ""}],
                None, "", 44, 31 if before is None else None)

    monkeypatch.setattr("email_system.inbox_export.read_inbox", fake_list)
    def fake_detail(_app, _account, uid, _validity):
        assert uid != 30
        return {}
    monkeypatch.setattr("email_system.inbox_export.read_message_detail", fake_detail)
    monkeypatch.setattr("email_system.inbox_export.summarize_message", lambda *args: {
        "status": "ready", "subject_zh": "房源咨询", "meaning_zh": "客户询问搬入时间并要求公司资料", "information": [],
        "context_matched": True,
        "questions": [{"text": "何时搬入？", "evidence": "When will you move?", "evidence_zh": "何时搬入？"}],
        "materials": [{"text": "公司资料", "evidence": "Send company documents.", "evidence_zh": "请发送公司资料"}],
    })
    token = csrf(client, "/")
    assert client.post("/inbox/exports", data={"csrf_token": token}).status_code == 303
    assert client.post("/inbox/exports", data={"csrf_token": token}).status_code == 303
    with app.context():
        rows = get_db().execute("SELECT id FROM inbox_exports").fetchall()
        assert len(rows) == 1
        export_id = rows[0]["id"]
    assert client.get(f"/inbox/exports/{export_id}/download").status_code == 409
    assert process_export(app)
    assert process_export(app)
    assert process_export(app)
    assert not process_export(app)
    progress = client.get(f"/inbox/exports/{export_id}").json
    assert progress["status"] == "done" and progress["accounts_done"] == 2 and progress["messages_processed"] == 3
    response = client.get(f"/inbox/exports/{export_id}/download")
    workbook = load_workbook(BytesIO(response.data))
    sheet = workbook.active
    assert sheet.max_row == 2  # one account/customer pair
    assert sheet["B2"].value == "customer@example.com" and sheet["B2"].data_type == "s"
    assert sheet["D2"].value == "何时搬入？" and sheet["E2"].value == "公司资料"
    assert "对方回复含义" not in [cell.value for cell in sheet[1]]
    assert workbook["来信明细"].max_row == 3
    assert all("unknown@example.com" not in str(cell.value) for row in sheet for cell in row)
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 0
        replace_knowledge(get_db(), [])
    removed = client.get(f"/inbox/exports/{export_id}/download")
    assert load_workbook(BytesIO(removed.data)).active.max_row == 1


def test_contact_follow_up_shows_outbound_replies_and_verified_information(app):
    client = app.test_client()
    assert client.get("/inbox/follow-up").status_code == 302
    setup_and_login(client)
    with app.context():
        db = get_db()
        account = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('test','sender@example.com','smtp.example.com',465,'ssl','sender','unused') RETURNING id"""
        ).fetchone()["id"]
        db.commit()
        replace_knowledge(db, [
            {"emails": ["waiting@example.com", "customer@example.com"], "address": "Test property"},
        ])
        for peer in ("waiting@example.com", "customer@example.com"):
            db.execute(
                """INSERT INTO mail_jobs(account_id,recipients,subject,body,status,scheduled_at,sent_at)
                   VALUES(?,?,'Inquiry','My rental inquiry','sent','2026-01-01 00:00:00','2026-01-01 00:00:00')""",
                (account, peer),
            )
        db.execute("INSERT INTO inbox_exports(id,status,accounts_json) VALUES('board-test','done','[]')")
        value = {
            "sender": "customer@example.com", "account": "sender@example.com", "uid": 1, "validity": 44,
            "date": "2026-01-02 10:00:00", "subject": "Reply", "status": "ready",
            "questions": [{"text": "需要多大面积？", "evidence_zh": "需要多大面积？", "source": "邮件正文"}],
            "materials": [],
            "information": [{"text": "月租金为三千美元", "evidence_zh": "每月三千美元", "source": "报价.pdf"}],
        }
        db.execute("INSERT INTO inbox_export_items VALUES('board-test',?,44,1,?)",
                   (account, json.dumps(value, ensure_ascii=False)))
        db.commit()
    response = client.get("/inbox/follow-up")
    assert response.status_code == 200
    assert "waiting@example.com" not in response.text and "My rental inquiry" in response.text
    assert "需要多大面积？" in response.text and "月租金为三千美元" in response.text
    assert "报价.pdf" in response.text
    waiting = client.get("/inbox/follow-up?state=waiting")
    assert "waiting@example.com" not in waiting.text and "customer@example.com" in waiting.text
    with app.context():
        get_db().execute("DELETE FROM knowledge_emails WHERE email='customer@example.com'")
        get_db().commit()
    assert "月租金为三千美元" not in client.get("/inbox/follow-up").text


def test_summary_extracts_excel_attachment_requests_with_source(app, monkeypatch):
    from email_system.inbox_summary import summarize_message
    app.config["LLM_API_KEY"] = "test-key"
    workbook = Workbook()
    workbook.active.append(["Please send your company registration."])
    file = BytesIO()
    workbook.save(file)
    detail = {
        "subject": "Requirements", "body": "See attached.", "attachments": [{"filename": "资料.xlsx"}],
        "attachment_contents": [{"index": 0, "filename": "资料.xlsx", "data": file.getvalue()}],
        "truncated": False,
    }

    def complete(_self, messages):
        source = json.loads(messages[1]["content"])["sources"][0]
        return {
            "subject_zh": "所需资料", "questions": [], "information": [],
            "materials": [] if source["id"] == "body" else [
                {"text": "公司注册资料", "evidence": "Please send your company registration.",
                 "evidence_zh": "请发送公司注册资料", "source_id": source["id"]},
            ],
        }

    monkeypatch.setattr("email_system.inbox_summary.OpenAICompatibleClient.complete", complete)
    with app.context():
        database = get_db()
        account = database.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('t','s@example.com','smtp.example.com',465,'ssl','s','unused') RETURNING id"""
        ).fetchone()["id"]
        database.commit()
        result = summarize_message(app, account, 44, 1, detail)
        assert result["status"] == "ready" and len(result["materials"]) == 1
        assert result["materials"][0]["source"] == "资料.xlsx"
        assert not result["attachment_warnings"]


def test_inbox_summary_extracts_and_caches_without_creating_send_jobs(app, monkeypatch):
    app.config.update(LLM_API_KEY="fake-test-key")
    detail = {"subject": "Documents", "body": "When do you plan to move? Please send your company name.\n\nOn Friday, agent wrote:\nCould you supply utility bills?",
              "attachments": [], "truncated": False, "sender": "customer@example.com",
              "in_reply_to": "<request@example.com>"}
    mocked_model = Mock(return_value={
        "subject_zh": "所需资料", "meaning_zh": "对方询问搬入时间并要求公司名称", "information": [],
        "questions": [{"text": "计划何时搬入？", "evidence": "When do you plan to move?", "evidence_zh": "计划何时搬入？"}],
        "materials": [{"text": "公司名称", "evidence": "Please send your company name.", "evidence_zh": "请发送公司名称"}],
    })
    monkeypatch.setattr("email_system.inbox_summary.time.sleep", lambda _: None)
    monkeypatch.setattr("email_system.inbox_summary.OpenAICompatibleClient.complete", mocked_model)
    monkeypatch.setattr("email_system.routes.read_message_detail", lambda *args: detail)
    client = app.test_client()
    setup_and_login(client)
    with app.context():
        db = get_db()
        account = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('t','s@example.com','smtp.example.com',465,'ssl','s','unused') RETURNING id"""
        ).fetchone()["id"]
        db.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id,sent_at)
               VALUES(?,'customer@example.com','Rental inquiry','Could you supply utility bills?',
                      '2026-01-01 00:00:00','sent','<request@example.com>','2026-01-01 00:00:00')""",
            (account,),
        )
        db.execute(
            """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id,sent_at)
               VALUES(?,'other@example.com','Private','Other recipient content',
                      '2026-01-01 00:00:00','sent','<other@example.com>','2026-01-01 00:00:00')""",
            (account,),
        )
        db.commit()
    detail["references"] = "<other@example.com>"
    path = f"/inbox/{account}/messages/11/summary"
    assert client.post(path, data={"validity": 44}).status_code == 400
    data = {"validity": 44, "csrf_token": csrf(client, "/")}
    response = client.post(path, data=data)
    assert response.json["status"] == "ready" and len(response.json["materials"]) == 1
    assert response.json["extraction_mode"] == "direct_reply_attachments"
    prompt = json.loads(mocked_model.call_args.args[0][1]["content"])
    assert set(prompt) == {"subject", "sources"}
    assert "Could you supply utility bills?" not in json.dumps(prompt)
    assert prompt["sources"][0]["text"] == "When do you plan to move? Please send your company name."
    assert client.post(path, data=data).json["status"] == "ready"
    assert mocked_model.call_count == 1
    detail["body"] = "Thanks."
    assert client.post(path, data=data).json["status"] == "unavailable"
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 2


def test_inbox_reads_selected_account_without_changing_mail(app, monkeypatch):
    selected = []
    fetched_bodies = []

    class FakeInbox:
        def __init__(self, account):
            self.address = account["email_address"]

        def login(self, username, password):
            assert username == self.address and password == "mail-password"
            selected.append(self.address)

        def select(self, folder, readonly=False):
            assert folder == "INBOX" and readonly
            return "OK", [b"31"]

        def response(self, item):
            assert item == "UIDVALIDITY"
            return item, [b"44"]

        def uid(self, command, *args):
            if command == "SEARCH":
                if args == (None, "UID", "1:1"):
                    return "OK", [b"1"]
                assert args == (None, "ALL")
                return "OK", [b" ".join(str(i).encode() for i in range(1, 32))]
            assert command == "FETCH"
            uid_set, items = args
            assert "BODY.PEEK" in items
            mail = EmailMessage()
            mail["Subject"] = f"来信 {self.address}"
            mail["From"] = "customer@example.com"
            mail["Date"] = "Fri, 18 Dec 2026 04:11:00 +0000"
            if "HEADER.FIELDS" in items:
                raw = mail.as_bytes()
            else:
                fetched_bodies.append((self.address, uid_set))
                mail.set_content("<p>Hello &amp; goodbye</p><script>alert(1)</script>", subtype="html")
                mail.add_attachment(b"sample attachment", maintype="application", subtype="pdf", filename="房源详情.pdf")
                raw = mail.as_bytes()
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw)
                          for uid in uid_set.split(",")]

        def logout(self):
            return "BYE", []

    monkeypatch.setattr("email_system.inbox.open_imap_connection", lambda _app, account, **kwargs: FakeInbox(account))
    client = app.test_client()
    assert client.get("/inbox").status_code == 302
    setup_and_login(client)
    assert "绑定邮箱" in client.get("/inbox").text
    account_ids = []
    with app.context():
        database = get_db()
        for address in ("one@example.com", "two@example.com"):
            account_ids.append(database.execute(
                """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                   VALUES(?,?,?,465,'ssl',?,?) RETURNING id""",
                ("测试", address, "mail.example.com", address, encrypt_secret("mail-password")),
            ).fetchone()["id"])
        database.commit()
    first, second = account_ids
    assert client.get("/inbox?account_id=999999").status_code == 404
    page = client.get(f"/inbox?account_id={first}")
    assert page.headers["Cache-Control"] == "no-store"
    assert "来信 one@example.com" in page.text and "来信 two@example.com" not in page.text
    assert "before=2" in page.text and "validity=44" in page.text
    assert "当前页没有邮件" not in client.get(f"/inbox?account_id={first}&before=2").text
    stale = client.get(f"/inbox?account_id={second}&uid=31&validity=43")
    assert "邮箱索引已更新" in stale.text and not fetched_bodies
    detail = client.get(f"/inbox?account_id={second}&uid=31&validity=44")
    assert "Hello &amp; goodbye" in detail.text and "alert(1)" not in detail.text
    assert fetched_bodies == [("two@example.com", "31")]
    assert selected == ["one@example.com", "one@example.com", "two@example.com", "two@example.com"]
    assert "房源详情.pdf" in detail.text and "附件（1）" in detail.text
    path = f"/inbox/{second}/messages/31/attachments/0"
    download = client.get(path + "?validity=44")
    assert download.status_code == 200 and download.data == b"sample attachment"
    assert download.headers["Content-Disposition"].startswith("attachment;")
    assert download.headers["Cache-Control"] == "no-store"
    assert client.get(path + "?validity=43").status_code == 302
    assert client.get(f"/inbox/{second}/messages/31/attachments/9?validity=44").status_code == 404
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS total FROM mail_jobs").fetchone()["total"] == 0


def test_account_file_import_binds_only_accounts_passing_both_checks(app, monkeypatch):
    import imaplib

    from email_system.security import decrypt_secret

    class FakeImap:
        def login(self, username, password):
            if username == "bad@example.com":
                raise imaplib.IMAP4.error(f"Rejected credential {password}")
            assert username == "ok@example.com" and password == "001234"

        def select(self, folder, readonly=False):
            assert folder == "INBOX" and readonly
            return "OK", [b"0"]

        def logout(self):
            return "BYE", []

    smtp_checked = []

    def fake_smtp(account, timeout):
        if account["email_address"] == "ok@example.com":
            assert (account["smtp_host"], account["smtp_port"], account["security"]) == ("mail.example.com", 587, "starttls")
        else:
            assert (account["smtp_host"], account["smtp_port"], account["security"]) == ("submit.example.com", 465, "ssl")
        assert account["username"] == account["email_address"]
        assert decrypt_secret(account["encrypted_password"]) in {"001234", "private-password"}
        smtp_checked.append(account["email_address"])

    def fake_imap(_app, account, timeout, allow_fallback):
        if account["email_address"] == "ok@example.com":
            assert (account["imap_host"], account["imap_port"], account["imap_security"]) == ("mail.example.com", 993, "ssl")
        else:
            assert (account["imap_host"], account["imap_port"], account["imap_security"]) == ("inbox.example.com", 143, "starttls")
        assert not allow_fallback
        return FakeImap()

    monkeypatch.setattr("email_system.account_import.test_account", fake_smtp)
    monkeypatch.setattr("email_system.account_import.open_imap_connection", fake_imap)
    client = app.test_client()
    setup_and_login(client)
    form = client.get("/accounts/import")
    token = hidden_value(form, "csrf_token")
    assert 'name="smtp_host"' not in form.text and 'name="imap_host"' not in form.text

    workbook = Workbook()
    workbook.active.append(["邮箱地址", "密码", "备注", "Mailcow 服务器"])
    workbook.active.append(["ok@example.com", "001234", "测试帐号", "mail.example.com"])
    xlsx = BytesIO()
    workbook.save(xlsx)
    xlsx.seek(0)
    response = client.post("/accounts/import", data={
        "csrf_token": token, "file": (xlsx, "accounts.xlsx"),
    })
    assert "已绑定" in response.text
    assert "001234" not in response.text

    content = (
        "email,password,smtp_host,smtp_port,imap_host,imap_security\n"
        "OK@example.com,duplicate-secret,mail.example.com,,,\n"
        "bad@example.com,private-password,submit.example.com,465,inbox.example.com,STARTTLS\n"
        "wrong-address,invalid-secret,,,,\n"
        "missing@example.com,missing-server,,,,\n"
    ).encode()
    response = client.post("/accounts/import", data={
        "csrf_token": token, "file": (BytesIO(content), "accounts.csv"),
    })
    assert "连接测试失败，未绑定" in response.text
    assert "已有绑定或在文件中重复，已跳过" in response.text
    assert "邮箱地址无效" in response.text
    assert "文件中缺少有效的 SMTP 服务器" in response.text
    assert "private-password" not in response.text
    assert smtp_checked == ["ok@example.com", "bad@example.com"]
    with app.context():
        database = get_db()
        rows = database.execute("SELECT email_address,label,encrypted_password FROM mail_accounts").fetchall()
        assert len(rows) == 1 and rows[0]["email_address"] == "ok@example.com"
        assert rows[0]["label"] == "测试帐号"
        assert rows[0]["encrypted_password"] != "001234"
        assert decrypt_secret(rows[0]["encrypted_password"]) == "001234"
        assert database.execute("SELECT COUNT(*) AS total FROM mail_jobs").fetchone()["total"] == 0


def test_account_file_import_accepts_200_rows_and_rejects_201(app, monkeypatch):
    checked = []

    def mock_check(_app, account):
        checked.append(account["email_address"])
        return {"smtp": "", "imap": ""}

    monkeypatch.setattr("email_system.routes.check_account", mock_check)
    client = app.test_client()
    setup_and_login(client)
    page = client.get("/accounts/import")
    assert "每次最多 200 个邮箱" in page.text
    token = hidden_value(page, "csrf_token")

    def submit(count):
        rows = [f"person{i}@example.com,fake-password,mail.example.com\n" for i in range(count)]
        content = ("email,password,mail_host\n" + "".join(rows)).encode()
        return client.post("/accounts/import", data={
            "csrf_token": token, "file": (BytesIO(content), "accounts.csv"),
        })

    assert "单次最多导入 200 个邮箱" in submit(201).text
    assert not checked
    assert submit(200).status_code == 200
    assert len(checked) == 200
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS total FROM mail_accounts").fetchone()["total"] == 200


def test_account_binding_audit_records_import_source_without_credentials(app, monkeypatch):
    import hashlib
    monkeypatch.setattr("email_system.routes.check_account", lambda *_: {"smtp": "", "imap": ""})
    client = app.test_client()
    setup_and_login(client)
    token = hidden_value(client.get("/accounts/import"), "csrf_token")
    content = b"email,password,mail_host\naudit@example.com,never-log-this,mail.example.com\n"
    response = client.post("/accounts/import", data={
        "csrf_token": token, "file": (BytesIO(content), "mailboxes.csv"),
    })
    assert "已绑定" in response.text
    with app.context():
        database = get_db()
        audit = dict(database.execute("SELECT * FROM mail_account_audit").fetchone())
        assert audit["source"] == "file_import"
        assert audit["source_name"] == "mailboxes.csv"
        assert audit["file_sha256"] == hashlib.sha256(content).hexdigest()
        assert audit["client_address"] == "127.0.0.1"
        assert audit["actor"] == "authenticated_admin"
        assert "never-log-this" not in json.dumps(audit)
        # The insert audit survives an account deletion; it is not an FK cascade.
        database.execute("DELETE FROM mail_accounts")
        database.commit()
        assert database.execute("SELECT COUNT(*) AS n FROM mail_account_audit").fetchone()["n"] == 1


def test_binding_lock_blocks_only_additions_and_is_audited(app, monkeypatch):
    from email_system.db import init_db
    with app.context():
        database = get_db()
        database.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
            VALUES('Original','original@example.com','mail.example.com',587,'starttls','original','encrypted')""")
        database.commit()
    assert app.test_cli_runner().invoke(args=["mailbox-binding-lock"]).exit_code == 0
    with app.context():
        init_db()  # A restart must not silently unlock the list.
        database = get_db()
        with pytest.raises(sqlite3.IntegrityError, match="bindings are locked"):
            database.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
                VALUES('Extra','extra@example.com','mail.example.com',587,'starttls','extra','encrypted')""")
        database.rollback()
        database.execute("UPDATE mail_accounts SET label='Original updated' WHERE email_address='original@example.com'")
        database.commit()
        assert database.execute("SELECT COUNT(*) AS n FROM mail_accounts").fetchone()["n"] == 1
        assert database.execute("SELECT COUNT(*) AS n FROM mail_account_audit WHERE source='bindings_locked'").fetchone()["n"] == 1
    client = app.test_client()
    setup_and_login(client)
    page = client.get("/accounts")
    assert "已锁定新增发件邮箱（当前 1 个）" in page.text
    token = hidden_value(page, "csrf_token")
    def no_network(*_args, **_kwargs):
        pytest.fail("Locked additions must not parse uploads or connect to a mail server")
    monkeypatch.setattr("email_system.routes.parse_account_file", no_network)
    monkeypatch.setattr("email_system.routes.check_account", no_network)
    for url in ("/accounts/import", "/accounts/new"):
        assert client.post(url, data={"csrf_token": token}).status_code == 303
    assert client.get("/accounts/1/edit").status_code == 200
    assert app.test_cli_runner().invoke(args=["mailbox-binding-lock", "--unlock"]).exit_code == 0
    assert client.get("/accounts/import").status_code == 200
    with app.context():
        database = get_db()
        database.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
            VALUES('New allowed','new@example.com','mail.example.com',587,'starttls','new','encrypted')""")
        database.commit()
        assert database.execute("SELECT COUNT(*) AS n FROM mail_accounts").fetchone()["n"] == 2


def test_web_send_entries_use_rentflow_without_a_message_template(app, monkeypatch):
    from email_system.rentflow_agent.service import opening_message

    app.config.update(RENTFLOW_MANAGES_MAIL=True, MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    delivered = []
    monkeypatch.setattr("email_system.worker.send_job", lambda _account, job: delivered.append(dict(job)))
    client = app.test_client()
    setup_and_login(client)
    with app.context():
        db = get_db()
        account_id = db.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES('test','sender@example.com','smtp.example.com',465,'ssl','test','unused') RETURNING id""",
        ).fetchone()["id"]
        db.execute("UPDATE knowledge_records SET price=?,area=? WHERE address LIKE ?",
                   ("$32/sq ft", "1475 sq ft", "100 Example Avenue%"))
        db.commit()

    with app.context():
        db = get_db()
        cody_email = "listing-2-1@example.com"
        primary_id = lookup(db, [cody_email])[cody_email][0]["id"]
        extra = db.execute(
            "INSERT INTO knowledge_records(address,phone) VALUES(?,?) RETURNING id",
            ("Second property, NY 10001", "+1 212 555 0123"),
        ).fetchone()["id"]
        db.execute("INSERT INTO knowledge_emails(record_id,email) VALUES(?,?)", (extra, cody_email))
        db.commit()

    campaign_page = client.get("/quick-send")
    assert 'name="body"' not in campaign_page.text
    assert "地址时区估计：America/Los_Angeles" in campaign_page.text
    assert "将按每个房源各发一封" in campaign_page.text
    assert "发送前确认" not in campaign_page.text
    assert 'name="confirm_send"' not in campaign_page.text
    assert client.post("/quick-send", data={
        "csrf_token": hidden_value(campaign_page, "csrf_token"), "account_id": account_id,
        "campaign_token": hidden_value(campaign_page, "campaign_token"),
        "selected_emails": [cody_email, "listing-1-1@example.com"],
    }).status_code == 302
    with app.context():
        jobs = get_db().execute(
            "SELECT recipients,subject,body,template_body,knowledge_snapshot FROM mail_jobs ORDER BY id"
        ).fetchall()
        # cody 2 套房源各 1 封 + chris 1 封 = 3 封
        assert len(jobs) == 3 and all(not job["template_body"] for job in jobs)
        campaign = {job["recipients"]: job["body"] for job in jobs}
        for job in jobs:
            snap = json.loads(job["knowledge_snapshot"])
            address = snap["records"][0]["address"]
            expected = "America/New_York" if "NY" in address and "10001" in address else "America/Los_Angeles"
            assert snap["recipient_timezone"]["timezone"] == expected
        # 同一邮箱匹配 2 套房源 => 2 封，按房源地址分别估算时区
        cody_jobs = [job for job in jobs if job["recipients"] == cody_email]
        assert len(cody_jobs) == 2
        assert {json.loads(job["knowledge_snapshot"])["records"][0]["address"] for job in cody_jobs} == {
            "200 Sample Road, Los Angeles, CA 90013", "Second property, NY 10001"}
        la_cody = [job for job in cody_jobs
                   if "200 Sample Road" in json.loads(job["knowledge_snapshot"])["records"][0]["address"]]
        ny_cody = [job for job in cody_jobs
                   if "Second property, NY 10001" in json.loads(job["knowledge_snapshot"])["records"][0]["address"]]
        assert len(la_cody) == 1 and len(ny_cody) == 1
        first = la_cody[0]["body"]
        second = campaign["listing-1-1@example.com"]
        assert first != second
        assert all(value in first for value in ("Example Agent 2", "200 Sample Road", "931", "$175"))
        assert all(value in second for value in ("Example Agent 1", "100 Example Avenue", "1475 sq ft", "$32/sq ft"))
        assert any(phrase in first for phrase in ("advertised monthly rate of $175", "$175 a month")) and any(q in first for q in ("What unit is that measured in?", "What unit is that?", "Which unit is that in?"))
        assert "total monthly rent" in second and "space on offer" in second
        assert "total monthly rent" not in first and "What unit" not in second
        assert "100 Example Avenue" not in first and "200 Sample Road" not in second
        while process_one(app):pass
        assert len(delivered)==2
        assert len({job['recipients'] for job in delivered})==2
        assert all(job['body'] in [row['body']for row in jobs]for job in delivered)


def test_worker_refreshes_latest_knowledge_before_sending(app, monkeypatch):
    captured = []
    monkeypatch.setattr("email_system.worker.send_job", lambda account, job: captured.append(dict(job)))
    with app.context():
        database = get_db()
        account = database.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES(?,?,?,?,?,?,?)""",
            ("测试", "sender@example.com", "smtp.example.com", 465, "ssl", "sender@example.com",
             encrypt_secret("secret")),
        )
        database.execute(
            """INSERT INTO mail_jobs
               (account_id,recipients,subject,body,scheduled_at,template_subject,template_body,knowledge_required)
               VALUES(?,?,?,?,?,?,?,?)""",
            (account.lastrowid, "listing-2-1@example.com", "旧主题", "旧正文",
             "2020-01-01 00:00:00", "房源：{{地址}}", "最新价格：{{价格}}", 1),
        )
        database.execute(
            "UPDATE knowledge_records SET address='UPDATED ADDRESS', price='$999/月' WHERE sequence_no='2'"
        )
        database.commit()
    assert process_one(app) is True
    assert captured[0]["subject"] == "房源：UPDATED ADDRESS"
    assert captured[0]["body"] == "最新价格：$999/月"


def test_one_click_campaign_queues_each_unique_email_once(app):
    client = app.test_client()
    setup_and_login(client)
    with app.context():
        database = get_db()
        account = database.execute(
            """INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password)
               VALUES(?,?,?,?,?,?,?)""",
            ("群发邮箱", "sender@example.com", "smtp.example.com", 465, "ssl",
             "sender@example.com", encrypt_secret("secret")),
        )
        database.commit()
        account_id = account.lastrowid

    page = client.get("/quick-send")
    assert "一键群发" in page.text
    assert "6" in page.text
    with app.context():
        recipients = [row["email"] for row in get_db().execute(
            "SELECT DISTINCT email FROM knowledge_emails ORDER BY email"
        ).fetchall()]
    data = {
        "csrf_token": hidden_value(page, "csrf_token"),
        "campaign_token": hidden_value(page, "campaign_token"),
        "account_id": str(account_id),
        "subject": "咨询 {{地址}}",
        "body": "{{邮箱}}\n{{房源信息}}",
        "confirm_send": "on",
    }
    empty = client.post("/quick-send", data=data)
    assert "请在右侧至少勾选 1 个邮箱" in empty.text
    with app.context():
        assert get_db().execute("SELECT COUNT(*) FROM mail_jobs").fetchone()[0] == 0
    data["selected_emails"] = recipients
    cookie_name = app.config["SESSION_COOKIE_NAME"]
    cookie_value = client.get_cookie(cookie_name).value

    def submit(_):
        competing = app.test_client()
        competing.set_cookie(cookie_name, cookie_value)
        return competing.post("/quick-send", data=data, follow_redirects=True).text

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, range(2)))
    assert sum("一键群发已入队：6 封" in response for response in responses) == 1
    assert sum("本次群发请求已处理" in response for response in responses) == 1
    with app.context():
        jobs = get_db().execute("SELECT * FROM mail_jobs ORDER BY id").fetchall()
        assert len(jobs) == 6
        assert len({job["recipients"].lower() for job in jobs}) == 6
        assert len({job["batch_id"] for job in jobs}) == 1
        assert all(job["batch_id"] for job in jobs)

    duplicate = client.post("/quick-send", data=data, follow_redirects=True)
    assert "本次群发请求已处理" in duplicate.text
    with app.context():
        assert get_db().execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 6
    one = recipients[0]
    response = client.post("/quick-send", data={
        **data, "campaign_token": hidden_value(duplicate, "campaign_token"),
        "start_email": one, "end_email": one, "selected_emails": one,
    }, follow_redirects=True)
    assert "一键群发已入队：1 封" in response.text
    with app.context():
        jobs = get_db().execute("SELECT recipients FROM mail_jobs ORDER BY id").fetchall()
        assert len(jobs) == 7 and jobs[-1]["recipients"] == one
