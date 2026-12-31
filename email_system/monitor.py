"""Web 进程独立检查投递和依赖，状态变化时通知飞书。"""

import threading
from datetime import datetime, timedelta, timezone

from .runtime import current_runtime

from .db import get_db
from .notifier import notify_text
from .maintenance import run_daily_maintenance


def snapshot():
    """历史数量供展示，只有近期异常参与告警。"""
    config = current_runtime.config
    alerts = []
    result = {"alerts": alerts, "database": "postgresql" if config.get("DATABASE_URL") else "sqlite"}
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        db = get_db()
        from .launch_campaign import current
        campaign=current(db)
        if campaign and campaign['status']=='paused':alerts.append('本轮首封外联已自动暂停：'+campaign['pause_reason'])
        for key, table in (("queue", "mail_jobs"), ("auto_reply", "auto_reply_messages")):
            result[key] = {
                r["status"]: r["n"]
                for r in db.execute(f"SELECT status,COUNT(*) AS n FROM {table} GROUP BY status").fetchall()
            }
            if db.execute(
                f"""SELECT 1 FROM {table} WHERE status IN ('failed','uncertain')
                           AND failed_at>=? LIMIT 1""",
                (cutoff,),
            ).fetchone():
                alerts.append("近期邮件发送失败" if key == "queue" else "近期自动回复失败或待人工确认")
        if db.execute(
            """SELECT 1 FROM mail_jobs WHERE status='queued' AND scheduled_at<?
                         AND (scheduled_inquiry=0 OR EXISTS (
                             SELECT 1 FROM settings WHERE key='scheduled_inquiry_enabled' AND value='1'
                         ))
                         LIMIT 1""",
            (cutoff,),
        ).fetchone():
            alerts.append("发送队列积压超过15分钟")
        if config.get("QUEUE_BACKEND") == "celery":
            heartbeat = db.execute("SELECT value FROM settings WHERE key='dispatch_heartbeat'").fetchone()
            dispatch_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
            result["dispatch"] = "ok" if heartbeat and heartbeat["value"] >= dispatch_cutoff else "missing"
            if result["dispatch"] == "missing":
                alerts.append("未收到近期发送调度心跳，请检查 Worker 和 Beat")
        if db.execute(
            """SELECT 1 FROM auto_reply_poll_state WHERE last_error_at>=? LIMIT 1""", (cutoff,)
        ).fetchone():
            alerts.append("邮箱收件轮询异常")
        now_dt = datetime.now(timezone.utc)
        window_minutes = max(1, int(config.get("BOUNCE_RATE_WINDOW_MINUTES", 120)))
        threshold = float(config.get("BOUNCE_RATE_ALERT_THRESHOLD", 0.10))
        min_sent = max(1, int(config.get("BOUNCE_RATE_ALERT_MIN_SENT", 20)))
        since = (now_dt - timedelta(minutes=window_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        now_text = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        sent = db.execute(
            "SELECT COUNT(*) AS n FROM mail_jobs WHERE status='sent' AND sent_at>=? AND sent_at<=?",
            (since, now_text),
        ).fetchone()["n"]
        breakdown = {
            r["bounce_type"]: r["n"]
            for r in db.execute(
                """SELECT bounce_type, COUNT(*) AS n FROM mail_bounces
                   WHERE created_at>=? AND created_at<=? GROUP BY bounce_type""",
                (since, now_text),
            ).fetchall()
        }
        bounced = sum(breakdown.values())
        rate = (bounced / sent) if sent else 0.0
        result["bounce"] = {
            "window_minutes": window_minutes, "sent": sent, "bounced": bounced,
            "rate": round(rate, 4), "by_type": breakdown,
        }
        if sent >= min_sent and rate >= threshold:
            alerts.append(f"近期退信率过高（{rate * 100:.1f}%）")
        db.commit()
    except Exception:
        current_runtime.logger.exception("监控查询失败")
        alerts.append("数据库检查失败")
    if config.get("QUEUE_BACKEND") == "celery":
        try:
            import redis

            with redis.from_url(config["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2) as client:
                client.ping()
            result["redis"] = "ok"
        except (ImportError, ValueError, OSError, RuntimeError):
            result["redis"] = "error"
        except redis.exceptions.RedisError:
            result["redis"] = "error"
        if result["redis"] != "ok":
            alerts.append("Redis 不可用")
    result["status"] = "degraded" if alerts else "ok"
    return result


def check_alerts(app, previous):
    """相同异常只推送一次，恢复后发送解除通知。"""
    with app.context():
        if app.config.get('OUTREACH_DAILY_LIMIT_ENABLED'):
            from .launch_campaign import recover_from_monitor
            recover_from_monitor(app)
        current = tuple(snapshot()["alerts"])
        if current != previous:
            text = "MailPilot 告警：" + "，".join(current) if current else "MailPilot 监控已恢复"
            app.logger.warning(text)
            url = app.config.get("FEISHU_WEBHOOK_URL")
            if url:
                notify_text(
                    url, text, app.config["FEISHU_NOTIFY_TIMEOUT"], app.config["FEISHU_NOTIFY_RETRIES"]
                )
        return current


def start_monitor(app):
    """独立于 Celery，队列不可用时仍可报告。"""
    stop = threading.Event()

    def run():
        """每分钟检查一次，通知失败时下轮再试。"""
        previous = ()
        while not stop.wait(60):
            try:
                previous = check_alerts(app, previous)
            except Exception:
                app.logger.warning("监控或飞书告警失败，下轮重试")

    threading.Thread(target=run, name="mail-monitor", daemon=True).start()
    def maintain():
        while not stop.is_set():
            try:
                run_daily_maintenance(app)
            except Exception:
                app.logger.warning("自动备份或历史清理失败，将在下一轮重试")
            stop.wait(600)

    threading.Thread(target=maintain, name="mail-maintenance", daemon=True).start()
    return stop
