"""Authenticated, independently callable analysis API; never sends mail."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
from pathlib import PurePosixPath

import httpx
from fastapi import APIRouter
from .runtime import current_runtime as current_app
from .http_api import jsonify, request, http_endpoint

from .attachment_text import attachment_sources, PARSER_VERSION
from .db import begin_write, get_db
from .intent_analysis import (
    IntentInputError, IntentValidationError, RULES_VERSION, analyze_message, prepare_message,
)
from .rentflow_agent.llm_client import (
    LLMConfigurationError, LLMTemporaryError, OpenAICompatibleClient, configuration_fingerprint,
)
from .routes import integration_required
from .intent_progress import project_artifacts
from .rentflow_progress import ProgressError
from .rentflow_progress_consumer import apply_analysis_projection

router = APIRouter()
MAX_UPLOAD_BYTES = 32 * 1024 ** 2


def _stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _filename(value):
    if not isinstance(value, str) or not value or len(value) > 500:
        raise IntentInputError("附件filename必须为非空字符串，最多500字符")
    return PurePosixPath(value.replace("\\", "/")).name[:200]


def _stored_input(payload):
    inbound_id = payload.get("inbound_id")
    if type(inbound_id) is not int or inbound_id <= 0:
        raise IntentInputError("inbound_id 必须为正整数")
    if set(payload) - {"inbound_id", "context"}:
        raise IntentInputError("inbound_id 模式不允许覆盖来信正文、主题或附件")
    db = get_db()
    row = db.execute("SELECT * FROM external_inbound WHERE id=?", (inbound_id,)).fetchone()
    if row is None:
        return None
    rows = db.execute("SELECT * FROM external_attachments WHERE inbound_id=? AND direction='received' ORDER BY id", (inbound_id,)).fetchall()
    db.commit()
    data, meta, warnings = [], [], []
    for index, item in enumerate(rows[:30], 1):
        meta.append({"source_id": f"attachment-{index}", "filename": item["filename"], "origin": "stored_inbound",
                     "content_type": item["content_type"], "attachment_id": item["id"], "available": item["data"] is not None})
        if item["data"] is not None:
            data.append({"index": index, "filename": item["filename"],
                         "content_type": item["content_type"], "data": bytes(item["data"])})
        else:
            warnings.append(item["filename"] + "：原来信附件字节未保存，无法分析")
    if row["omitted_attachments"] or len(rows) > 30:
        warnings.append("原来信有超出数量限制的附件，未参与分析")
    return {"subject": row["subject"], "body": row["body"],
            "source_message_id": f"inbound:{inbound_id}:{row['message_id']}", "context": payload.get("context", {})}, data, meta, warnings


def _request_input():
    uploads = []
    if request.headers.get("content-type", "").split(";", 1)[0].lower() == "multipart/form-data":
        try:
            payload = json.loads(request.form.get("message", "{}"))
        except (ValueError, TypeError):
            raise IntentInputError("multipart的message必须是JSON对象") from None
        uploads = request.files.getlist("files")
    else:
        payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise IntentInputError("需要JSON对象或multipart的message字段")
    if "inbound_id" in payload:
        if uploads:
            raise IntentInputError("inbound_id模式不允许同时上传文件")
        return _stored_input(payload)
    if set(payload) - {"subject", "body", "is_html", "source_message_id", "context", "attachments"}:
        raise IntentInputError("邮件输入存在未知字段")
    text_attachments = payload.get("attachments", [])
    if not isinstance(text_attachments, list) or len(text_attachments) + len(uploads) > 30:
        raise IntentInputError("附件最多30个")
    text_sources, meta, raw_files = [], [], []
    for index, item in enumerate(text_attachments, 1):
        if not isinstance(item, dict) or set(item) - {"filename", "text", "complete"}:
            raise IntentInputError("JSON附件只接收 filename/text/complete；原始文件请用multipart上传")
        filename = _filename(item.get("filename"))
        if not isinstance(item.get("text"), str) or len(item["text"]) > 1000000 or type(item.get("complete", True)) is not bool:
            raise IntentInputError("附件text最多1000000字符，complete必须为布尔值")
        text_sources.append({"id": f"attachment-{index}", "label": filename, "text": item["text"], "complete": item.get("complete", True)})
        meta.append({"source_id": f"attachment-{index}", "filename": filename, "origin": "caller_extracted_text", "available": True})
    for index, upload in enumerate(uploads, len(meta) + 1):
        filename = _filename(upload.filename)
        content = upload.stream.read(20 * 1024 ** 2 + 1)
        if not content or len(content) > 20 * 1024 ** 2:
            raise IntentInputError("上传附件须非空，单附件最多20MiB")
        raw_files.append({"index": index, "filename": filename, "content_type": upload.content_type or "", "data": content})
        meta.append({"source_id": f"attachment-{index}", "filename": filename, "origin": "uploaded_file", "available": True})
    return payload, raw_files, meta, [], text_sources


def _prepare():
    value = _request_input()
    if value is None:
        return None
    payload, raw_files, meta, warnings, *provided = value
    text_sources = provided[0] if provided else []
    # Validate metadata/context before expensive extraction or calling a model.
    prepare_message(payload, text_sources, meta, warnings)
    if raw_files:
        detail = {"attachment_contents": raw_files}
        parsed, parse_warnings = attachment_sources(detail, total_timeout=60, cache_db=get_db())
        warnings.extend(parse_warnings)
        for source in parsed:
            source["complete"] = source.get("analysis", {}).get("status") == "success"
        text_sources += parsed
        parsed_ids = {s["id"] for s in parsed}
        for item in meta:
            if item["origin"] != "caller_extracted_text" and item["available"] and item["source_id"] not in parsed_ids:
                warnings.append(item["filename"] + "：没有可用解析文本，未判定材料内容")
    return prepare_message(payload, text_sources, meta, warnings)


def _fingerprint(message):
    content = {"message": message, "rules": RULES_VERSION, "parser": PARSER_VERSION,
               "model_settings": configuration_fingerprint(current_app.config)}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@router.post("/api/v1/integrations/message-analysis")
@http_endpoint
@integration_required
def create_analysis():
    try:
        message = _prepare()
    except IntentInputError as exc:
        return jsonify(error=str(exc)), 400
    if message is None:
        return jsonify(error="来信记录不存在"), 404
    fingerprint = _fingerprint(message)
    db = get_db()
    token = secrets.token_hex(16)
    begin_write(db)
    row = db.execute("SELECT * FROM mail_intent_analyses WHERE input_hash=?", (fingerprint,)).fetchone()
    if row and row["status"] == "ready":
        db.commit()
        return jsonify(analysis_id=row["id"], status="ready", cached=True, result=json.loads(row["result_json"])), 200
    if row and row["status"] == "processing" and row["claimed_until"] > _stamp():
        db.commit()
        return jsonify(analysis_id=row["id"], status="processing"), 202, {"Retry-After": "5"}
    analysis_id = row["id"] if row else secrets.token_hex(16)
    timeout = current_app.config["LLM_TIMEOUT"]
    retries = max(0, int(current_app.config["LLM_RETRIES"]))
    lease = max(900, int(timeout * (retries + 1) + retries * (retries + 1) / 2 + 120))
    if row:
        db.execute("UPDATE mail_intent_analyses SET status='processing',claim_token=?,claimed_until=?,error_code='',updated_at=? WHERE id=?",
                   (token, _stamp(lease), _stamp(), analysis_id))
    else:
        db.execute("INSERT INTO mail_intent_analyses(id,input_hash,status,claim_token,claimed_until) VALUES(?,?,'processing',?,?)",
                   (analysis_id, fingerprint, token, _stamp(lease)))
    db.commit()
    try:
        model = OpenAICompatibleClient(current_app.config["LLM_BASE_URL"], current_app.config["LLM_API_KEY"],
                                       current_app.config["LLM_MODEL"], timeout=timeout, connect_retries=retries)
        result = analyze_message(message, model)
    except (LLMConfigurationError, LLMTemporaryError, IntentValidationError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        code = "model_configuration" if isinstance(exc, LLMConfigurationError) else "invalid_model_result" if isinstance(exc, IntentValidationError) else "model_unavailable"
        db.execute("UPDATE mail_intent_analyses SET status='failed',error_code=?,claim_token='',claimed_until='',updated_at=? WHERE id=? AND claim_token=?",
                   (code, _stamp(), analysis_id, token))
        db.commit()
        return jsonify(analysis_id=analysis_id, status="failed", error=code,
                       message="识别未完成，可按同一输入重试；未发送邮件或更改进度"), 502 if code == "invalid_model_result" else 503
    result["analysis_id"] = analysis_id
    result["progress_projection"] = project_artifacts(result, message["context"]["requirements"])
    changed = db.execute("UPDATE mail_intent_analyses SET status='ready',result_json=?,claim_token='',claimed_until='',error_code='',updated_at=? WHERE id=? AND claim_token=?",
                         (json.dumps(result, ensure_ascii=False), _stamp(), analysis_id, token))
    db.commit()
    if not changed.rowcount:
        return jsonify(analysis_id=analysis_id, status="processing"), 202, {"Retry-After": "5"}
    return jsonify(analysis_id=analysis_id, status="ready", cached=False, result=result), 200


@router.get("/api/v1/integrations/message-analysis/{analysis_id}")
@http_endpoint
@integration_required
def get_analysis(analysis_id):
    row = get_db().execute("SELECT * FROM mail_intent_analyses WHERE id=?", (analysis_id,)).fetchone()
    if row is None:
        return jsonify(error="识别记录不存在"), 404
    body = {"analysis_id": analysis_id, "status": row["status"]}
    if row["status"] == "ready":
        body["result"] = json.loads(row["result_json"])
    elif row["status"] == "failed":
        body["error"] = row["error_code"]
    else:
        body["retryable_after"] = row["claimed_until"]
    return jsonify(body)


@router.post("/api/v1/integrations/message-analysis/{analysis_id}/progress")
@http_endpoint
@integration_required
def apply_analysis_progress(analysis_id):
    """Merge a ready analysis's artifact drafts into an existing progress record."""
    db = get_db()
    row = db.execute("SELECT * FROM mail_intent_analyses WHERE id=?", (analysis_id,)).fetchone()
    if row is None:
        return jsonify(error="识别记录不存在"), 404
    if row["status"] != "ready":
        return jsonify(error="识别结果尚未就绪", status=row["status"]), 409
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict) or set(payload) - {"conversation_key"}:
        return jsonify(error="请求体只接受可选的 conversation_key"), 400
    conversation_key = payload.get("conversation_key")
    if conversation_key is not None and (
            not isinstance(conversation_key, str) or not conversation_key.strip()
            or len(conversation_key) > 200):
        return jsonify(error="conversation_key 必须是最多200字符的非空字符串"), 400
    begin_write(db)
    try:
        outcome = apply_analysis_projection(db, row, conversation_key)
    except ProgressError as exc:
        db.rollback()
        return jsonify(error=str(exc)), 400
    except Exception:
        db.rollback()
        raise
    db.commit()
    if outcome["status"] == "mapping_required":
        return jsonify(ok=False, analysis_id=analysis_id, error="识别结果缺少 conversation_key，无法映射到进度案件",
                       **outcome), 409
    if outcome["status"] == "progress_missing":
        return jsonify(ok=False, analysis_id=analysis_id, error="该会话尚无进度记录，请先提交进度快照",
                       **outcome), 404
    return jsonify(ok=True, analysis_id=analysis_id, **outcome), 200
