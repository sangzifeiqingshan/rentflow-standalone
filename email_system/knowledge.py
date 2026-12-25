"""Knowledge-file parsing, lookup, import, and template rendering."""

import html
import io
from itertools import chain
import json
import csv
import hashlib
import re
import time
import requests
from datetime import datetime, timezone
import urllib.error
import urllib.request
from email.utils import parseaddr
from pathlib import Path

from .runtime import current_runtime
from openpyxl import load_workbook
from .db import begin_write


FIELD_ALIASES = {
    "code": {"编码", "房源编码", "code"},
    "sequence_no": {"序号", "编号", "no", "id"},
    "address": {"地址", "房源地址", "address"},
    "price": {"价格", "租金", "售价", "price"},
    "area": {"面积/人数", "面积", "人数", "area", "size"},
    "agent_name": {"中介姓名", "中介", "联系人", "经纪人", "agent"},
    "phone": {"电话", "联系电话", "手机号", "phone"},
    "property_url": {"网址", "房源网址", "链接", "url"},
    "emails": {"邮箱", "电子邮箱", "email", "emails"},
    "source_name": {"数据源", "来源", "source"},
}

_LISTING_FIELDS = ("code", "address", "price", "area", "agent_name", "phone", "property_url")

PLACEHOLDERS = {
    "{{邮箱}}": "email",
    "{{编码}}": "code",
    "{{地址}}": "address",
    "{{价格}}": "price",
    "{{面积}}": "area",
    "{{中介姓名}}": "agent_name",
    "{{电话}}": "phone",
    "{{房源网址}}": "property_url",
    "{{数据源}}": "source_name",
}

# 允许模板直接使用数据库字段名，便于导入不同来源的知识库。
# 例如 {{address}}、{{price}}、{{agent_name}} 与中文变量等价。
TEMPLATE_FIELD_NAMES = {
    "email": "email",
    "code": "code",
    "address": "address",
    "price": "price",
    "area": "area",
    "agent_name": "agent_name",
    "phone": "phone",
    "property_url": "property_url",
    "source_name": "source_name",
}


def _llm_json_request(request):
    """请求大模型 JSON 接口，网络异常时有限重试，失败交由调用方回退。"""
    retries = max(0, int(current_runtime.config["LLM_RETRIES"]))
    last_error = None
    for attempt in range(retries + 1):
        try:
            response = requests.post(
                request.full_url,
                data=request.data,
                headers={**dict(request.header_items()), "Connection": "close"},
                timeout=current_runtime.config["LLM_TIMEOUT"],
            )
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, OSError, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"大模型接口重试 {retries} 次后仍不可用：{last_error}") from last_error


def normalize_email(value):
    """清理并标准化一个邮箱地址。"""
    email = parseaddr(str(value).strip())[1].lower()
    return email if email and "@" in email and "\r" not in email and "\n" not in email else ""


def split_emails(value):
    """把一个单元格中的多个邮箱拆分成去重列表。"""
    pieces = re.split(r"\s*(?:/|;|,|\n)\s*", str(value or "").strip())
    return list(dict.fromkeys(email for part in pieces if (email := normalize_email(part))))


def _text(value):
    """把 Excel 单元格值转换为干净文本。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _column_map(header):
    """根据中文或英文别名建立知识库字段到列号的映射。"""
    normalized = {_text(value).lower(): index for index, value in enumerate(header) if _text(value)}
    result = {}
    for field, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if alias.lower() in normalized:
                result[field] = normalized[alias.lower()]
                break
    if "emails" not in result and not any(field in result for field in _LISTING_FIELDS):
        raise ValueError("没有找到邮箱或房源字段，请确认第一行是字段标题")
    return result


def _listing_row(row, columns, filename, sheet, row_number):
    """Keep listing details even when its contact has no usable email."""
    def cell(field):
        index = columns.get(field)
        return row[index] if index is not None and index < len(row) else ""

    details = {field: _text(cell(field)) for field in (*_LISTING_FIELDS, "sequence_no", "source_name")}
    emails = split_emails(cell("emails"))
    if not emails and not any(details[field] for field in _LISTING_FIELDS):
        return None
    return {**details, "emails": emails, "source_file": filename, "source_sheet": sheet, "source_row": row_number}


def parse_workbook(file_object, filename):
    """解析 XLSX 的所有工作表并返回知识库记录。"""
    try:
        workbook = load_workbook(file_object, read_only=True, data_only=True, keep_links=False)
    except Exception as exc:
        raise ValueError("无法读取 Excel 文件，请上传有效的 .xlsx 文件") from exc

    records = []
    skipped = 0
    try:
        for sheet in workbook.worksheets:
            rows = sheet.iter_rows(values_only=True)
            header = next(rows, None)
            if not header:
                continue
            try:
                columns = _column_map(header)
            except ValueError:
                continue
            for row_number, row in enumerate(rows, start=2):
                record = _listing_row(row, columns, filename, sheet.title, row_number)
                if record is None:
                    skipped += 1
                    continue
                records.append(record)
    finally:
        workbook.close()
    if not records:
        raise ValueError("文件中没有找到可导入的房源或邮箱记录")
    return records, skipped


def parse_knowledge_file(file_object, filename):
    """按扩展名解析 XLSX、CSV 或 JSON 知识库文件。"""
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        return parse_workbook(file_object, filename)
    if suffix == ".csv":
        records, skipped = [], 0
        stream = io.TextIOWrapper(file_object, encoding="utf-8-sig", newline="")
        try:
            rows = csv.DictReader(stream)
            first = next(rows, None)
            if first is None:
                raise ValueError(f"CSV 文件没有数据：{filename}")
            headers = list(first)
            columns = _column_map(headers)
            for row_number, row in enumerate(chain((first,), rows), start=2):
                values = [row.get(header, "") for header in headers]
                record = _listing_row(values, columns, filename, "CSV", row_number)
                if record is None:
                    skipped += 1
                    continue
                records.append(record)
        except (csv.Error, UnicodeError, OSError) as exc:
            raise ValueError(f"无法读取 CSV 文件：{filename}") from exc
        finally:
            stream.detach()
        if not records:
            raise ValueError(f"文件中没有找到可导入的房源或邮箱记录：{filename}")
        return records, skipped
    if suffix == ".json":
        try:
            payload = json.loads(file_object.read().decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"无法读取 JSON 文件：{filename}") from exc
        items = payload.get("records", payload) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise ValueError(f"JSON 文件必须是记录数组：{filename}")
        records = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_emails = item.get("emails", item.get("email", ""))
            emails = raw_emails if isinstance(raw_emails, list) else split_emails(raw_emails)
            emails = list(dict.fromkeys(email for email in (normalize_email(value) for value in emails) if email))
            if emails or any(_text(item.get(field)) for field in _LISTING_FIELDS):
                records.append({**item, "source_file": filename, "source_sheet": "JSON", "emails": emails})
        if not records:
            raise ValueError(f"文件中没有找到可导入的房源或邮箱记录：{filename}")
        return records, len(items) - len(records)
    raise ValueError(f"不支持的文件格式：{filename}。请使用 .xlsx、.csv 或 .json")


def _insert_records(database, records):
    """把标准化记录写入数据库并建立邮箱索引。

    一个房源可以对应多个邮箱（同一单元格里用 / ; , 换行分隔），
    也可以由多行分别给出不同邮箱：同一房源的多条记录会合并到同一条房源记录上，
    邮箱全部保留，同一邮箱重复出现不会产生多条索引。
    """
    by_hash = {}
    for row in database.execute("SELECT id,content_hash FROM knowledge_records").fetchall():
        record = database.execute("SELECT * FROM knowledge_records WHERE id=?", (row["id"],)).fetchone()
        # 旧版本把邮箱集合也计入哈希；这里按当前规则重算，保证已入库的房源能合并到新行上。
        record_hash = _record_hash(dict(record), [])
        by_hash.setdefault(record_hash, row["id"])
    email_count = 0
    inserted_count = 0
    for record in records:
        emails = list(dict.fromkeys(email for email in (normalize_email(value) for value in record.get("emails", [])) if email))
        record_hash = _record_hash(record, emails)
        record_id = by_hash.get(record_hash)
        if record_id is None:
            cursor = database.execute(
                """INSERT INTO knowledge_records
                   (source_file,source_sheet,source_row,code,sequence_no,address,price,area,
                    agent_name,phone,property_url,source_name,content_hash)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                tuple(int(record.get(key) or 0) if key == "source_row" else record.get(key, "") for key in (
                    "source_file", "source_sheet", "source_row", "code", "sequence_no", "address",
                    "price", "area", "agent_name", "phone", "property_url", "source_name"
                )) + (record_hash,),
            )
            record_id = cursor.fetchone()["id"]
            by_hash[record_hash] = record_id
            inserted_count += 1
        for email in emails:
            # 同一个邮箱重复出现在同一房源下只保留一条索引。
            if database.execute(
                "INSERT OR IGNORE INTO knowledge_emails(record_id,email) VALUES(?,?)",
                (record_id, email),
            ).rowcount:
                email_count += 1
    return inserted_count, email_count


def _record_hash(record, emails):
    """按业务字段生成稳定哈希，忽略来源文件和行号等导入元数据。

    邮箱集合不参与哈希：一个房源可以分多行分别给出不同邮箱（多个邮箱对应一个房源），
    这些行应合并到同一条房源记录上，邮箱全部保留，而不是变成多条重复房源。
    """
    values = {
        key: str(record.get(key, "") or "").strip()
        for key in ("code", "sequence_no", "address", "price", "area", "agent_name",
                    "phone", "property_url", "source_name")
    }
    # emails 仍然写进哈希输入，保持为空列表，这样旧的哈希值可以被重算命中。
    values["emails"] = []
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def backup_knowledge(database):
    """将当前知识库导出为导入前备份文件。"""
    backup_dir = Path(current_runtime.instance_path) / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    rows = database.execute(
        """SELECT r.*, GROUP_CONCAT(e.email) AS emails
           FROM knowledge_records r LEFT JOIN knowledge_emails e ON e.record_id=r.id
           GROUP BY r.id ORDER BY r.id"""
    ).fetchall()
    if not rows:
        return None
    backup_path = backup_dir / f"knowledge-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    backup_path.write_text(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2), encoding="utf-8")
    return backup_path


def import_knowledge(database, records, mode="replace", *, transaction_owned=False):
    """追加或覆盖知识库；调用方可持有事务以原子保存幂等结果。"""
    if mode not in ("replace", "append"):
        raise ValueError("导入模式必须是 replace 或 append")
    if not transaction_owned:
        begin_write(database)
    try:
        backup_path = backup_knowledge(database)
        if mode == "replace":
            database.execute("DELETE FROM knowledge_emails")
            database.execute("DELETE FROM knowledge_records")
        record_count, email_count = _insert_records(database, records)
        current = database.execute("SELECT value FROM settings WHERE key='knowledge_version'").fetchone()
        version = int(current["value"]) + 1 if current and str(current["value"]).isdigit() else 1
        database.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('knowledge_version', ?)", (str(version),))
        if not transaction_owned:
            database.commit()
    except Exception:
        if not transaction_owned:
            database.rollback()
        raise
    return record_count, email_count, str(backup_path)


def replace_knowledge(database, records):
    """兼容旧调用的覆盖导入封装。"""
    record_count, email_count, _backup_path = import_knowledge(database, records, "replace")
    return record_count, email_count


def seed_if_empty(database):
    """仅在首次初始化时加载内置示例知识库。"""
    # 只允许首次初始化时写入示例数据；用户主动清空知识库后不能再次自动恢复。
    if database.execute("SELECT 1 FROM settings WHERE key='knowledge_seeded'").fetchone():
        return
    if database.execute("SELECT 1 FROM knowledge_records LIMIT 1").fetchone():
        database.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('knowledge_seeded', '1')")
        database.commit()
        return
    seed_path = Path(current_runtime.config.get("KNOWLEDGE_SEED_PATH") or
                     Path(current_runtime.root_path) / "data" / "knowledge_seed.json")
    if not seed_path.exists():
        return
    records = json.loads(seed_path.read_text(encoding="utf-8"))
    replace_knowledge(database, records)
    database.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('knowledge_seeded', '1')")
    database.commit()


UNREGISTERED_SENDER = "来件邮箱未收录在知识库，已跳过自动回复"


def has_registered_email(database, value):
    """Check the live knowledge-base email index without model matching or snapshots."""
    email = normalize_email(value)
    from .rental_requirements import enabled
    if enabled():
        from .rental_contacts import registered
        return bool(email and registered(database, email))
    return bool(email and database.execute(
        "SELECT 1 FROM knowledge_emails e WHERE e.email=? COLLATE NOCASE LIMIT 1", (email,),
    ).fetchone())


def lookup(database, emails):
    """Match emails exactly first, then optionally use the configured LLM fallback."""
    result = {}
    for raw_email in emails:
        email = normalize_email(raw_email)
        if not email:
            continue
        from .rental_requirements import enabled
        effective = email
        if enabled():
            from .rental_contacts import canonical
            effective = canonical(database, email)
        rows = database.execute(
            """SELECT r.* FROM knowledge_records r
               JOIN knowledge_emails e ON e.record_id=r.id
               WHERE e.email=? COLLATE NOCASE ORDER BY r.id""",
            (effective,),
        ).fetchall()
        result[email] = [dict(row) for row in rows]
        if not rows and enabled() and has_registered_email(database, email):
            contact = database.execute('SELECT * FROM rental_contacts WHERE email=?', (effective,)).fetchone()
            result[email] = [{'id':0,'code':'CONTACT:'+effective,'address':'','price':'','area':'',
                'agent_name':contact['label'] if contact else '', 'emails':[email],
                'timezone':contact['timezone'] if contact else '', 'source_name':'联系人'}]
    missing = [email for email, records in result.items() if not records]
    if missing and not current_runtime.config.get("RENTFLOW_MANAGES_MAIL"):
        result.update(_llm_lookup(database, missing))
    return result


def _llm_lookup(database, emails):
    """调用 OpenAI 兼容模型为未精确匹配邮箱选择记录。"""
    if not current_runtime.config.get("LLM_ENABLED") or not current_runtime.config.get("LLM_API_KEY"):
        return {}
    candidates = database.execute(
        """SELECT r.*, GROUP_CONCAT(e.email) AS emails
           FROM knowledge_records r JOIN knowledge_emails e ON e.record_id=r.id
           GROUP BY r.id ORDER BY r.id LIMIT ?""",
        (current_runtime.config.get("LLM_MAX_CANDIDATES", 100),),
    ).fetchall()
    if not candidates:
        return {}
    fields = ("id", "emails", "address", "price", "area", "agent_name", "phone", "property_url", "source_name")
    candidate_data = [{field: row[field] or "" for field in fields} for row in candidates]
    prompt = {
        "unmatched_emails": emails,
        "knowledge_records": candidate_data,
        "instruction": "为每个邮箱选择最相关的知识库记录。只能使用记录 id；无法确定时返回空数组。返回 JSON：{\"matches\":{\"邮箱\":[记录id]}}",
    }
    body = json.dumps({
        "model": current_runtime.config["LLM_MODEL"],
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "你是严格的知识库匹配器，只能根据提供的数据返回 JSON。"},
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    }).encode("utf-8")
    request = urllib.request.Request(
        current_runtime.config["LLM_BASE_URL"] + "/chat/completions",
        data=body,
        headers={"Authorization": "Bearer " + current_runtime.config["LLM_API_KEY"], "Content-Type": "application/json"},
        method="POST",
    )
    try:
        payload = _llm_json_request(request)
        content = payload["choices"][0]["message"]["content"]
        matches = json.loads(content).get("matches", {})
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        current_runtime.logger.warning("LLM 知识库匹配失败：%s", exc)
        return {}
    by_id = {row["id"]: dict(row) for row in candidates}
    result = {}
    for email in emails:
        ids = matches.get(email, [])
        result[email] = [by_id[int(record_id)] for record_id in ids if str(record_id).isdigit() and int(record_id) in by_id]
    return result


_MODEL_MAIL_CLOSING_RULE = "根据来信和正文自然收尾，避免使用“此致敬礼”或分行书写的“此致”“敬礼”。"
_TRAILING_MAIL_CLOSING = re.compile(
    r"(?:^|(?<=[。！？.!?])|\n)[ \t]*"
    r"(?:此致[\s，,：:！!。]*敬礼|此致|敬礼)"
    r"[\s。.!！]*\Z"
)


def _strip_formal_mail_closing(body):
    """Remove a ceremonial sign-off while preserving the model's other wording."""
    body = body.rstrip()
    while match := _TRAILING_MAIL_CLOSING.search(body):
        body = body[:match.start()].rstrip()
    return body


def generate_email_body(email_address, records, fallback):
    """根据收件人的房屋记录生成首封邮件正文，失败时返回模板回退内容。"""
    if (not current_runtime.config.get("LLM_ENABLED") or
            not current_runtime.config.get("LLM_GENERATE_BODY") or
            not current_runtime.config.get("LLM_API_KEY")):
        return fallback
    prompt = {
        "recipient": email_address,
        "property_records": [{field: record.get(field, "") for field in (
            "address", "price", "area", "agent_name", "phone", "property_url", "source_name"
        )} for record in records],
        "instruction": "用中文写一封简洁、礼貌、真实的首次房源咨询邮件。必须包含称呼、地址、价格、面积，并询问房源是否仍可租赁。不要编造没有提供的信息，不要使用 HTML，不要输出主题，只输出正文。",
    }
    payload = json.dumps({
        "model": current_runtime.config["LLM_MODEL"],
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": "你是房地产租赁咨询邮件助手。" + _MODEL_MAIL_CLOSING_RULE},
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    }).encode("utf-8")
    request = urllib.request.Request(
        current_runtime.config["LLM_BASE_URL"] + "/chat/completions",
        data=payload,
        headers={"Authorization": "Bearer " + current_runtime.config["LLM_API_KEY"], "Content-Type": "application/json"},
        method="POST",
    )
    try:
        content = _llm_json_request(request)["choices"][0]["message"]["content"].strip()
        return _strip_formal_mail_closing(content) or fallback
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        current_runtime.logger.warning("首封邮件正文生成失败，使用模板：%s", exc)
        return fallback


def _property_summary(records, is_html):
    """把一组房源记录格式化为纯文本或 HTML 摘要。"""
    if is_html:
        blocks = []
        for record in records:
            url = html.escape(record.get("property_url", ""), quote=True)
            url_line = f'<a href="{url}">{url}</a>' if url else ""
            fields = [record.get("address", ""), record.get("price", ""), record.get("area", ""),
                      record.get("agent_name", ""), record.get("phone", ""), url_line]
            blocks.append("<br>".join(html.escape(str(value)) if index < 5 else value
                                      for index, value in enumerate(fields) if value))
        return "<br><br>".join(blocks)
    blocks = []
    for record in records:
        lines = [f"地址：{record.get('address', '')}", f"价格：{record.get('price', '')}",
                 f"面积：{record.get('area', '')}", f"中介：{record.get('agent_name', '')}",
                 f"电话：{record.get('phone', '')}", f"网址：{record.get('property_url', '')}"]
        blocks.append("\n".join(line for line in lines if line.split("：", 1)[1]))
    return "\n\n".join(blocks)


def render_personalized(text, email, records, is_html=False):
    """用邮箱对应的知识库字段渲染主题或正文模板。"""
    primary = records[0] if records else {}
    values = {field: str(primary.get(field, "")) for field in primary}
    values["email"] = email
    values["房源信息"] = _property_summary(records, is_html)

    # 同时支持中文字段名和数据库字段名；未知变量原样保留，方便发现模板拼写问题。
    for placeholder, field in PLACEHOLDERS.items():
        value = values.get(field, "")
        if placeholder == "{{房源信息}}":
            continue
        rendered_value = html.escape(value) if is_html else value
        text = text.replace(placeholder, rendered_value)
    for field in TEMPLATE_FIELD_NAMES:
        value = values.get(field, "")
        rendered_value = html.escape(value) if is_html else value
        text = text.replace("{{" + field + "}}", rendered_value)
    return text.replace("{{房源信息}}", values["房源信息"])
