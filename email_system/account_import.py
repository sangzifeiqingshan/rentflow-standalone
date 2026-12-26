"""Parse mailbox import files and validate access without sending mail."""

import csv
import imaplib
import io
import re
from contextlib import suppress
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from xml.etree.ElementTree import ParseError

from .auto_reply import open_imap_connection
from .mailer import PermanentDeliveryError, test_account
from .security import decrypt_secret

MAX_IMPORT_ACCOUNTS = 200
MAX_FILE_BYTES = 1024 * 1024
_FIELDS = {
    "email_address": {"email_address", "email", "邮箱", "邮箱地址", "邮件地址", "邮箱账号"},
    "password": {"password", "密码", "授权码", "邮箱密码", "smtp授权码", "smtp授权码/密码"},
    # Mailcow exports often include both the web-login password and the
    # IMAP/SMTP client authorization code.  Prefer the latter for this app.
    "auth_code": {"imap/smtp授权码", "imapsmtp授权码", "imap/smtp授权码/密码"},
    "label": {"label", "备注", "邮箱备注"},
    "display_name": {"display_name", "显示名", "发件人显示名"},
    "mail_host": {"mail_host", "mailcow_host", "服务器", "邮箱服务器", "mailcow服务器"},
    "smtp_host": {"smtp_host", "smtp服务器", "smtp主机", "mailcowsmtp服务器", "发件smtp", "发件smtp服务器", "发信smtp", "发信smtp服务器"},
    "smtp_port": {"smtp_port", "smtp端口"},
    "security": {"security", "smtp_security", "smtp加密", "smtp加密方式"},
    "imap_host": {"imap_host", "imap服务器", "imap主机", "mailcowimap服务器", "收件imap", "收件imap服务器", "收信imap", "收信imap服务器"},
    "imap_port": {"imap_port", "imap端口"},
    "imap_security": {"imap_security", "imap加密", "imap加密方式"},
}
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I)
_EMAIL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(.+)", re.I)
_SERVER_VALUE = re.compile(
    r"^\s*(?P<host>[^\s:/]+(?:\.[^\s:/]+)+)\s*(?::\s*(?P<port>\d{1,5}))?"
    r"\s*(?:[（(]\s*(?P<security>[^）)]*)\s*[）)])?\s*$",
    re.I,
)


def _split_server_value(value):
    """Split ``host:port (SSL/TLS)`` values used by common Excel exports."""
    text = str(value or "").strip()
    match = _SERVER_VALUE.fullmatch(text)
    if not match:
        return text, "", ""
    return match.group("host"), match.group("port") or "", match.group("security") or ""


def _connection_settings(row):
    """Resolve servers and TLS settings using only this row's configuration."""
    shared, shared_port, shared_security = _split_server_value(row.get("mail_host", ""))
    smtp, smtp_value_port, smtp_value_security = _split_server_value(row.get("smtp_host", ""))
    imap, imap_value_port, imap_value_security = _split_server_value(row.get("imap_host", ""))
    smtp = smtp.lower() or shared.lower()
    imap = imap.lower() or shared.lower() or smtp
    values = {}
    for protocol, host, security_field, defaults in (
        ("smtp", smtp, "security", {"starttls": 587, "ssl": 465}),
        ("imap", imap, "imap_security", {"ssl": 993, "starttls": 143}),
    ):
        if len(host) > 253 or not _HOST.fullmatch(host):
            raise ValueError(f"文件中缺少有效的 {protocol.upper()} 服务器")
        embedded_port = smtp_value_port if protocol == "smtp" else imap_value_port
        embedded_security = smtp_value_security if protocol == "smtp" else imap_value_security
        port = str(row.get(f"{protocol}_port", "")).strip() or embedded_port
        if not port and shared_port:
            port = shared_port
        if port and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
            raise ValueError(f"{protocol.upper()} 端口必须在 1 到 65535 之间")
        number = int(port) if port else None
        security = str(row.get(security_field, "")).strip().lower() or embedded_security.lower()
        if not security and shared_security and (protocol == "smtp" and not smtp_value_security or protocol == "imap" and not imap_value_security):
            security = shared_security.lower()
        if security in ("ssl/tls", "smtps", "imaps"):
            security = "ssl"
        if not security:
            security = next((mode for mode, default in defaults.items() if default == number), next(iter(defaults)))
        if security not in defaults:
            raise ValueError(f"{protocol.upper()} 加密方式需为 SSL/TLS 或 STARTTLS")
        values.update({f"{protocol}_host": host, f"{protocol}_port": number or defaults[security],
                       security_field: security})
    return values


def _import_rows(rows,allow_incomplete=False):
    """Identify credential columns and report invalid rows without exposing values."""
    header = next(rows, ())
    indexes = {}
    for index, value in enumerate(header):
        name = "".join(str(value or "").casefold().split())
        for field, names in _FIELDS.items():
            if name in names:
                if field in indexes:
                    raise ValueError("文件里有重复的邮箱配置列。")
                indexes[field] = index
    if "email_address" not in indexes or not ({"password", "auth_code"} & indexes.keys()):
        raise ValueError("第一行需要有「邮箱地址」以及「密码」或「IMAP/SMTP授权码」列。")

    results = []
    for line, row in enumerate(rows, start=2):
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if len(results) == MAX_IMPORT_ACCOUNTS:
            raise ValueError(f"单次最多导入 {MAX_IMPORT_ACCOUNTS} 个邮箱，请拆分文件。")
        values = {key: row[index] if index < len(row) and row[index] is not None else ""
                  for key, index in indexes.items()}
        # Client authorization codes are the credentials required by SMTP/IMAP;
        # when both columns exist, never accidentally use the web-login password.
        if "auth_code" in values and str(values["auth_code"]).strip():
            values["password"] = values["auth_code"]
        address = str(values["email_address"]).strip().lower()
        password = values["password"]
        match = _EMAIL.fullmatch(address)
        result = {"line": line, "email_address": "", "status": "", "password": None, "settings": None}
        if not match or len(address) > 254 or not _HOST.fullmatch(match[1]):
            result["status"] = "邮箱地址无效"
        else:
            result["email_address"] = address
            if not isinstance(password, str) or not password.strip() or len(password) > 1024 or re.search(r"[\r\n\x00]", password):
                result["status"] = "密码为空或格式无效。Excel 密码列请使用文本格式"
            else:
                try:
                    settings = _connection_settings(values)
                except ValueError as exc:
                    if allow_incomplete:
                        result.update(password=password,settings={},config_issue=str(exc),
                            config_values={k:str(v)[:1000] for k,v in values.items() if k in {'mail_host','smtp_host','smtp_port','security','imap_host','imap_port','imap_security'}},
                            label=str(values.get('label') or address)[:100],display_name=str(values.get('display_name') or '')[:100])
                    else:result["status"] = str(exc)
                else:
                    result.update(password=password, settings=settings,
                                  label=str(values.get("label") or "").strip()[:100] or address,
                                  display_name=str(values.get("display_name") or "").strip()[:100])
        results.append(result)
    if not results:
        raise ValueError("文件中没有发现可导入的邮箱行。")
    return results


def parse_account_file(upload,allow_incomplete=False):
    """Read a bounded CSV or the first worksheet of an XLSX import."""
    content = upload.stream.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("导入文件不能超过 1 MB。")
    suffix = Path(upload.filename).suffix.lower()
    try:
        if suffix == ".csv":
            try:
                decoded = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                decoded = content.decode("gb18030")
            return _import_rows(csv.reader(io.StringIO(decoded), strict=True),allow_incomplete)
        if suffix == ".xlsx":
            with ZipFile(io.BytesIO(content)) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > 16 * MAX_FILE_BYTES:
                    raise ValueError("Excel 文件展开后过大，请删除无关内容。")
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
            try:
                sheet = workbook.worksheets[0]
                if (sheet.max_row or 0) > 1000 or (sheet.max_column or 0) > 32:
                    raise ValueError("请移除 Excel 中多余的行或列后重试。")
                return _import_rows(sheet.iter_rows(max_col=32, max_row=1000, values_only=True),allow_incomplete)
            finally:
                workbook.close()
    except (BadZipFile, InvalidFileException, ParseError, KeyError, IndexError, csv.Error, UnicodeError) as exc:
        raise ValueError("文件无法读取，请重新保存为 CSV 或 XLSX。") from exc
    raise ValueError("请选择 CSV 或 XLSX 文件。")


def check_account(app, account):
    """Test SMTP authentication and IMAP inbox access without reading or sending messages."""
    with app.context():
        results = {}
        try:
            test_account(account, timeout=5)
        except PermanentDeliveryError:
            results["smtp"] = "登录被拒绝"
        except (OSError, RuntimeError, ValueError):
            results["smtp"] = "连接或登录失败"
        else:
            results["smtp"] = ""

        client = None
        try:
            client = open_imap_connection(app, account, timeout=5, allow_fallback=False)
            client.login(account["username"], decrypt_secret(account["encrypted_password"]))
            results["imap"] = "" if client.select("INBOX", readonly=True)[0] == "OK" else "收件箱无法打开"
        except imaplib.IMAP4.abort:
            results["imap"] = "连接中断"
        except imaplib.IMAP4.error:
            results["imap"] = "登录或收件箱访问被拒绝"
        except (OSError, RuntimeError, ValueError):
            results["imap"] = "连接或登录失败"
        finally:
            if client is not None:
                with suppress(imaplib.IMAP4.error, OSError):
                    client.logout()
        return results
