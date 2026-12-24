"""Resolve an optional PostgreSQL host override without changing credentials."""

import ipaddress
import re
from urllib.parse import parse_qsl, urlsplit, urlunsplit


def resolve_database_url(config):
    original = config.get("DATABASE_URL", "")
    enabled = str(config.get("DATABASE_REMOTE_ENABLED", False)).strip().lower()
    if enabled not in ("1", "true", "yes", "on"):
        return original

    target = urlsplit(original)
    if target.scheme not in ("postgres", "postgresql"):
        raise ValueError("启用远程数据库前，DATABASE_URL 必须配置 PostgreSQL 连接信息")
    if any(key.lower() in {"host", "hostaddr", "port", "service"}
           for key, _value in parse_qsl(target.query)):
        raise ValueError("远程数据库模式不支持 DATABASE_URL 查询参数中的 host、hostaddr、port 或 service")

    host = str(config.get("DATABASE_REMOTE_HOST", "")).strip()
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        if not host or not re.fullmatch(r"[A-Za-z0-9_.-]+", host):
            raise ValueError("DATABASE_REMOTE_HOST 必须是主机名或 IP 地址") from None
    else:
        host = f"[{address}]" if address.version == 6 else str(address)

    try:
        port = int(str(config.get("DATABASE_REMOTE_PORT", "5432")))
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("DATABASE_REMOTE_PORT 必须是 1 到 65535 之间的整数") from None

    # Preserve the original URL-encoded username/password and all non-host options.
    auth = target.netloc.rsplit("@", 1)[0] + "@" if "@" in target.netloc else ""
    return urlunsplit((target.scheme, f"{auth}{host}:{port}", target.path,
                       target.query, target.fragment))
