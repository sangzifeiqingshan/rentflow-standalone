"""Extract attachment sources with process timeouts and visible failure reports."""

import json
import subprocess
import sys
import time
import hashlib

MAX_ATTACHMENTS = 30
PARSER_VERSION = 'content-aware-pages-v1'


def attachment_sources(detail, total_timeout=None, cache_db=None, retry_failed=False):
    """Return source documents and warnings for all attachments supplied by IMAP."""
    sources, warnings = [], []
    attachments = detail.get("attachment_contents", [])
    reports = detail['attachment_analysis'] = []
    deadline = time.monotonic() + total_timeout if total_timeout is not None else None
    for attachment in attachments[:MAX_ATTACHMENTS]:
        label = attachment["filename"]
        source_id = f"attachment-{attachment['index']}"
        data = attachment["data"]
        if deadline is not None and time.monotonic() >= deadline:
            warnings.append("附件解析达到本轮时间上限，剩余附件未解析，请下载核对")
            break
        if len(data) > 20 * 1024**2:
            warnings.append(label + "：单个附件超过20 MB，未解析")
            reports.append({'filename': label, 'detected_type': 'unknown', 'method': 'unknown', 'status': 'failed', 'pages': []})
            continue
        mime = attachment.get('content_type', '')
        digest = hashlib.sha256((PARSER_VERSION + '\n' + label + '\n' + mime).encode() + b'\0' + data).hexdigest()
        parsed = None
        if cache_db is not None:
            cached = cache_db.execute('SELECT result_json FROM attachment_parse_cache WHERE content_hash=?', (digest,)).fetchone()
            cache_db.commit()
            if cached:
                candidate = json.loads(cached['result_json'])
                if not retry_failed or candidate.get('status') == 'success':
                    parsed = candidate
        try:
            if parsed is None:
                result = subprocess.run(
                    [sys.executable, "-m", "email_system.attachment_parser", label, mime],
                    input=data, capture_output=True,
                    timeout=min(120, max(0.1, deadline - time.monotonic())) if deadline is not None else 120, check=True,
                )
                parsed = json.loads(result.stdout)
                if cache_db is not None:
                    cache_db.execute('INSERT INTO attachment_parse_cache(content_hash,result_json) VALUES(?,?) ON CONFLICT(content_hash) DO UPDATE SET result_json=excluded.result_json',
                                     (digest, json.dumps(parsed, ensure_ascii=False)))
                    cache_db.commit()
            text = parsed["text"]
            warnings.extend(label + "：" + message for message in parsed["warnings"])
            analysis = {key: parsed.get(key) for key in ('detected_type', 'method', 'status', 'pages', 'total_pages')}
            reports.append({'filename': label, **analysis})
            if text:
                sources.append({"id": source_id, "label": label, "text": text, 'analysis': analysis})
        except (subprocess.SubprocessError, OSError, ValueError, KeyError):
            warnings.append(label + "：解析失败或超时，请下载核对")
            reports.append({'filename': label, 'detected_type': 'unknown', 'method': 'unknown', 'status': 'failed', 'pages': []})
    if len(attachments) > MAX_ATTACHMENTS:
        warnings.append("附件超过30个，仅解析前30个")
    if detail.get("attachments") and not attachments:
        warnings.append("附件内容未读取，附件未参与整理")
    return sources, list(dict.fromkeys(warnings))
