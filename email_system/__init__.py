import atexit
import os
import secrets
from pathlib import Path

from .runtime import ServiceRuntime

from . import db
from .worker import MailWorker
from .database_config import resolve_database_url


def _load_dotenv(path: Path) -> None:
    """读取简单的 .env 键值，且不覆盖已有环境变量。"""
    """Load simple KEY=VALUE settings without overriding real environment vars."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        if key:
            os.environ.setdefault(key, value)


def _read_or_create_secret(path: Path) -> str:
    """读取或创建 HTTP 会话签名密钥文件。"""
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    value = secrets.token_hex(32)
    path.write_text(value, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return value


def _read_optional_value(path: Path) -> str:
    """读取可选文本配置文件，不存在时返回空字符串。"""
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8").strip()


def create_app(test_config=None):
    """创建并初始化 运行时、数据库和可选的本地 worker。"""
    testing = (test_config or {}).get("TESTING")
    instance = os.getenv('MAILPILOT_INSTANCE_PATH') or None
    if testing:
        import tempfile
        import weakref
        temp = tempfile.TemporaryDirectory()
        instance = temp.name
    app = ServiceRuntime(instance_path=instance)
    if testing:
        weakref.finalize(app, temp.cleanup)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    if not testing:
        _load_dotenv(Path(app.root_path).parent / ".env")

    secret_path = Path(app.instance_path) / "session.key"
    feishu_webhook_path = Path(app.instance_path) / "feishu_webhook.url"
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY") or _read_or_create_secret(secret_path),
        DATABASE=str(Path(app.instance_path) / "mailhub.sqlite3"),
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        SKIP_INIT_DB=os.getenv("MAILPILOT_SKIP_INIT_DB", "false").lower() in ("1", "true", "yes", "on"),
        DATABASE_REMOTE_ENABLED=os.getenv("DATABASE_REMOTE_ENABLED", "false"),
        DATABASE_REMOTE_HOST=os.getenv("DATABASE_REMOTE_HOST", ""),
        DATABASE_REMOTE_PORT=os.getenv("DATABASE_REMOTE_PORT", "5432"),
        DB_BUSY_TIMEOUT_MS=int(os.getenv("DB_BUSY_TIMEOUT_MS", "60000")),
        CREDENTIAL_KEY=os.getenv("CREDENTIAL_KEY", ""),
        APP_HOST=os.getenv("APP_HOST", "127.0.0.1"),
        APP_PORT=int(os.getenv("APP_PORT", "8000")),
        APP_TIMEZONE=os.getenv("APP_TIMEZONE", "Asia/Shanghai"),
        MAIL_SEND_INTERVAL_SECONDS=float(os.getenv("MAIL_SEND_INTERVAL_SECONDS", "2")),
        MAIL_MAX_RETRIES=int(os.getenv("MAIL_MAX_RETRIES", "3")),
        MAIL_DELIVERY_RECEIPT_PROVIDER=os.getenv('MAIL_DELIVERY_RECEIPT_PROVIDER',''),
        MAIL_TRUSTED_AUTH_SERVERS=os.getenv('MAIL_TRUSTED_AUTH_SERVERS',''),
        MAIL_AUTH_HEADER_SANITIZED=os.getenv('MAIL_AUTH_HEADER_SANITIZED','false').lower() in ('true','1','yes','on'),
        MAIL_RETRY_BACKOFF_SECONDS=int(os.getenv("MAIL_RETRY_BACKOFF_SECONDS", "10")),
        MAIL_PROBLEM_RETRY_ENABLED=os.getenv('MAIL_PROBLEM_RETRY_ENABLED','true').lower() in ('1','true','yes','on'),
        RENTAL_AUTONOMOUS_ENABLED=os.getenv('RENTAL_AUTONOMOUS_ENABLED','true').lower() in ('1','true','yes','on'),
        MAIL_SEND_CONCURRENCY=int(os.getenv("MAIL_SEND_CONCURRENCY", "4")),
        SMTP_REUSE_SECONDS=max(0, int(os.getenv("SMTP_REUSE_SECONDS", "60"))),
        BACKUP_KEEP_DAYS=max(1, int(os.getenv("BACKUP_KEEP_DAYS", "14"))),
        HISTORY_KEEP_DAYS=max(1, int(os.getenv("HISTORY_KEEP_DAYS", "90"))),
        BACKUP_DIRECTORY=os.getenv("BACKUP_DIRECTORY", ""),
        MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=float(os.getenv("MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS", "2")),
        MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=int(os.getenv("MAIL_RECIPIENT_INTERVAL_MIN_SECONDS", "600")),
        MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=int(os.getenv("MAIL_RECIPIENT_INTERVAL_MAX_SECONDS", "1200")),
        MAIL_WORK_HOURS_ENABLED=os.getenv("MAIL_WORK_HOURS_ENABLED", "true").lower() in ("1", "true", "yes", "on"),
        MAIL_WORK_START_HOUR=int(os.getenv("MAIL_WORK_START_HOUR", "8")),
        MAIL_WORK_END_HOUR=int(os.getenv("MAIL_WORK_END_HOUR", "18")),
        MAIL_DAILY_LIMIT=int(os.getenv("MAIL_DAILY_LIMIT", "500")),
        MAX_CAMPAIGN_RECIPIENTS=min(int(os.getenv("MAX_CAMPAIGN_RECIPIENTS", "500")), 500),
        FEISHU_WEBHOOK_URL=os.getenv("FEISHU_WEBHOOK_URL") or _read_optional_value(feishu_webhook_path),
        FEISHU_NOTIFY_TIMEOUT=float(os.getenv("FEISHU_NOTIFY_TIMEOUT", "10")),
        FEISHU_NOTIFY_RETRIES=int(os.getenv("FEISHU_NOTIFY_RETRIES", "3")),
        INTEGRATION_API_KEY=os.getenv("INTEGRATION_API_KEY", ""),
        RENTAL_RECEIPT_PROVIDERS=os.getenv('RENTAL_RECEIPT_PROVIDERS','{}'),
        RENTFLOW_MANAGES_MAIL=True,
        RENTAL_WORKFLOW=os.getenv("RENTAL_WORKFLOW", "application"),
        RENTAL_PROGRESSIVE_DISCOVERY=os.getenv('RENTAL_PROGRESSIVE_DISCOVERY','false').lower() in ('true','1','yes','on'),
        RENTAL_REQUIRE_COMMERCIAL_ADDRESS=os.getenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS','false').lower() in ('true','1','yes','on'),
        RENTAL_SEND_TIMEZONE=os.getenv('RENTAL_SEND_TIMEZONE',''),
        RENTAL_LAUNCH_REQUIRED=os.getenv('RENTAL_LAUNCH_REQUIRED','false').lower() in ('true','1','yes','on'),
        OUTREACH_DAILY_LIMIT_ENABLED=os.getenv('OUTREACH_DAILY_LIMIT_ENABLED','false').lower() in ('true','1','yes','on'),
        OUTREACH_DAILY_TOTAL=int(os.getenv('OUTREACH_DAILY_TOTAL','2400')),
        OUTREACH_DAILY_PER_ACCOUNT=int(os.getenv('OUTREACH_DAILY_PER_ACCOUNT','60')),
        RENTAL_OPERATING_MODE=os.getenv('RENTAL_OPERATING_MODE','live'),
        RENTAL_TRIAL_DATABASE=os.getenv('RENTAL_TRIAL_DATABASE',''),
        MAIL_TEST_MODE=os.getenv('MAIL_TEST_MODE','false').lower() in {'1','true','yes','on'},
        MAIL_TEST_ALLOWLIST=os.getenv('MAIL_TEST_ALLOWLIST',''),
        RENTAL_CONTACT_DEFAULT_TIMEZONE=os.getenv('RENTAL_CONTACT_DEFAULT_TIMEZONE','America/New_York' if os.getenv('RENTAL_AUTONOMOUS_ENABLED','true').lower() in ('1','true','yes','on') else ''),
        RENTAL_FOLLOWUP_ENABLED=os.getenv('RENTAL_FOLLOWUP_ENABLED',os.getenv('RENTAL_AUTONOMOUS_ENABLED','true')).lower() in {'1','true','yes'},
        LANDLORD_TEST_DATABASE=os.getenv('LANDLORD_TEST_DATABASE',''),
        RENTAL_FOLLOWUP_HOURS=max(1,int(os.getenv('RENTAL_FOLLOWUP_HOURS','48'))),
        RENTAL_FOLLOWUP_MAX_ATTEMPTS=max(0,min(5,int(os.getenv('RENTAL_FOLLOWUP_MAX_ATTEMPTS','2')))),
        INTEGRATION_SEND_REQUESTS_PER_MINUTE=max(1, int(os.getenv("INTEGRATION_SEND_REQUESTS_PER_MINUTE", "30"))),
        LLM_ENABLED=os.getenv("LLM_ENABLED", "false").lower() in ("1", "true", "yes", "on"),
        LLM_API_KEY=os.getenv("LLM_API_KEY", ""),
        LLM_BASE_URL=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
        LLM_MODEL=os.getenv("LLM_MODEL", "gpt-4o-mini"),
        LLM_TIMEOUT=float(os.getenv("LLM_TIMEOUT", "20")),
        LLM_TRUST_ENV=os.getenv('LLM_TRUST_ENV','true').lower() in ('1','true','yes','on'),
        LLM_CONNECT_TIMEOUT=float(os.getenv('LLM_CONNECT_TIMEOUT','15')),
        LLM_REASONING_EFFORT=os.getenv('LLM_REASONING_EFFORT',''),
        LLM_FALLBACK_SYSTEM_PROXY=os.getenv('LLM_FALLBACK_SYSTEM_PROXY','false').lower() in ('1','true','yes','on'),
        INBOX_SYNC_INTERVAL_SECONDS=max(30, int(os.getenv("INBOX_SYNC_INTERVAL_SECONDS", "60"))),
        MAIL_RECOVERY_DAYS=max(1,min(90,int(os.getenv('MAIL_RECOVERY_DAYS','14')))),
        MAIL_MAX_RAW_BYTES=max(1024,min(64*1024**2,int(os.getenv('MAIL_MAX_RAW_BYTES',str(32*1024**2))))),
        AUTO_REPLY_ALL_REGISTERED=os.getenv("AUTO_REPLY_ALL_REGISTERED", "true").lower() in ("1", "true", "yes", "on"),
        MAIL_STYLE_VARIATION=os.getenv("MAIL_STYLE_VARIATION", "true").lower() in ("1", "true", "yes", "on"),
        MAIL_AI_STYLE_GUARD=os.getenv("MAIL_AI_STYLE_GUARD", "true").lower() in ("1", "true", "yes", "on"),
        LLM_RETRIES=int(os.getenv("LLM_RETRIES", "5")),
        LLM_MAX_CANDIDATES=int(os.getenv("LLM_MAX_CANDIDATES", "100")),
        LLM_GENERATE_BODY=os.getenv("LLM_GENERATE_BODY", "true").lower() in ("1", "true", "yes", "on"),
        REPLY_PIPELINE_ENABLED=os.getenv('REPLY_PIPELINE_ENABLED','true').lower() in ('1','true','yes','on'),
        QUEUE_BACKEND=os.getenv("QUEUE_BACKEND", "thread"),
        REDIS_URL=os.getenv("REDIS_URL", "redis://redis:6379/0"),
        AUTO_REPLY_ENABLED=os.getenv("AUTO_REPLY_ENABLED", "false").lower() in ("1", "true", "yes", "on"),
        AUTO_REPLY_POLL_INTERVAL_SECONDS=int(os.getenv("AUTO_REPLY_POLL_INTERVAL_SECONDS", "10")),
        AUTO_REPLY_POLL_CONCURRENCY=int(os.getenv("AUTO_REPLY_POLL_CONCURRENCY", "4")),
        AUTO_REPLY_CLAIM_TIMEOUT_SECONDS=int(os.getenv("AUTO_REPLY_CLAIM_TIMEOUT_SECONDS", "600")),
        IMAP_HOST=os.getenv("IMAP_HOST", ""),
        IMAP_PORT=int(os.getenv("IMAP_PORT", "993")),
        IMAP_SECURITY=os.getenv("IMAP_SECURITY", "ssl"),
        START_WORKER=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_NAME=os.getenv('SESSION_COOKIE_NAME','session'),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv(
            "SESSION_COOKIE_SECURE",
            "false",
        ).lower() in ("1", "true", "yes", "on"),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
        KNOWLEDGE_MAX_CONTENT_LENGTH=10 * 1024 ** 3,
    )
    if test_config:
        if testing:
            app.config.update(DATABASE_URL="", START_WORKER=False, QUEUE_BACKEND="thread", RENTFLOW_MANAGES_MAIL=False)
            app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=0, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=0)
            app.config.update(MAIL_WORK_HOURS_ENABLED=False)
        app.config.update(test_config)
        # 测试默认不访问外部模型服务，避免测试依赖网络和真实 API Key。
        if app.config.get("TESTING") and "LLM_ENABLED" not in test_config:
            app.config["LLM_ENABLED"] = False
            app.config["LLM_GENERATE_BODY"] = False
        if app.config.get('TESTING') and 'REPLY_PIPELINE_ENABLED' not in test_config:
            app.config['REPLY_PIPELINE_ENABLED']=False
        if app.config.get("TESTING") and "FEISHU_WEBHOOK_URL" not in test_config:
            app.config["FEISHU_WEBHOOK_URL"] = ""

    if not app.config.get("TESTING"):
        app.config["DATABASE_URL"] = resolve_database_url(app.config)

    from .operating_mode import mode
    mode(app.config)
    if not app.config.get('TESTING') and app.config.get('RENTAL_AUTONOMOUS_ENABLED') and mode(app.config)=='live' and app.config.get('RENTAL_WORKFLOW')!='application':
        raise ValueError('全自动租赁运行必须使用RENTAL_WORKFLOW=application；旧工作流只用于明确关闭全自动后的兼容环境')
    db.init_app(app)

    with app.context():
        if not app.config.get("SKIP_INIT_DB"):
            db.init_db()
            if app.config.get('RENTAL_AUTONOMOUS_ENABLED') and app.config.get('RENTAL_OPERATING_MODE')!='recovery':
                from .rental_autonomy import migrate_system_handoffs
                migrate_system_handoffs(app,db.get_db());db.get_db().commit()

    if app.config.get("START_WORKER") and app.config.get("QUEUE_BACKEND") == "thread":
        worker = MailWorker(app)
        worker.start()
        app.extensions["mail_worker"] = worker
        atexit.register(worker.stop)

    return app
