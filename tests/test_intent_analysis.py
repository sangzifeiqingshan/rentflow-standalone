"""Isolated intent/bill extraction, API caching and attachment provenance tests."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import socket
from threading import Event
from unittest.mock import Mock

import pytest
import pymupdf

from asgi import create_app
from fastapi.testclient import TestClient
from email_system.db import get_db
from email_system.intent_analysis import (
    IntentInputError, IntentValidationError, analyze_message, normalize_requirements,
    prepare_message, validate_result,
)
from email_system.rentflow_agent.llm_client import LLMConfigurationError


BODY = "The bills are attached. I will send the internet bill tomorrow. When should we arrange payment?"
BILL = "Water and electricity statement\nService address: Office A\nBilling period: May 2026\nAmount due: USD 123.45"
PATH = "/api/v1/integrations/message-analysis"
HEADERS = {"X-API-Key": "test-key"}


def quote(source, text):
    return {"source_id": source, "quote": text}


def model_result():
    return {
        "intents": [
            {"type": "bill_submitted", "subjects": ["water", "electricity"], "polarity": "affirmative",
             "evidence": [quote("attachment-1", "Water and electricity statement")]},
            {"type": "material_promised", "subjects": ["internet"], "polarity": "affirmative",
             "evidence": [quote("body", "I will send the internet bill tomorrow.")]},
            {"type": "question_asked", "subjects": ["payment_timing"], "polarity": "neutral",
             "evidence": [quote("body", "When should we arrange payment?")]},
        ],
        "materials": [{"source_id": "attachment-1", "kinds": ["water", "electricity"],
            "evidence": [quote("attachment-1", "Water and electricity statement")],
            "fields": {
                "service_address": {"value": "Office A", **quote("attachment-1", "Service address: Office A")},
                "amount": {"value": "123.45", **quote("attachment-1", "Amount due: USD 123.45")},
            }}],
        "facts": [], "uncertainties": [],
    }


def payload(requirements=None):
    data = {"body": BODY, "source_message_id": "message-1",
            "attachments": [{"filename": "utilities.pdf", "text": BILL}]}
    if requirements is not None:
        data["context"] = {"requirements": requirements}
    return data


def message(requirements=None, complete=True):
    return prepare_message({"body": BODY, "context": {"requirements": requirements}},
                           [{"text": BILL, "label": "utilities.pdf", "complete": complete}])


@pytest.fixture()
def system(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("No real network, mail or progress changes allowed")
    original_connect = socket.socket.connect
    def local_event_loop_only(sock, address, *args, **kwargs):
        # Windows asyncio uses a loopback socket pair even for in-process ASGI tests.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return original_connect(sock, address, *args, **kwargs)
        return denied()
    monkeypatch.setattr(socket.socket, "connect", local_event_loop_only)
    monkeypatch.setattr("email_system.mailer.send_job", denied)
    monkeypatch.setattr("email_system.rentflow_agent.service.run_turn", denied)
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "intent.sqlite3"),
                      "INTEGRATION_API_KEY": "test-key", "LLM_API_KEY": "offline",
                      "LLM_BASE_URL": "https://model.invalid/v1"})
    monkeypatch.setattr("email_system.rentflow_progress.apply_turn", denied)
    model = Mock(return_value=model_result())
    monkeypatch.setattr("email_system.intent_api.OpenAICompatibleClient.complete", model)
    with TestClient(app) as client:
        yield app.state.runtime, client, model


def test_multiple_intents_without_stage_and_no_assumed_checklist():
    result = analyze_message(message(), Mock(complete=Mock(return_value=model_result())))
    assert len(result["intents"]) == 3
    assert result["context"]["current_stage"] is None
    assert result["materials"][0]["covers"] == ["water", "electricity"]
    assert result["requirements_assessment"]["status"] == "not_evaluated"
    assert result["materials"][0]["authenticity_verified"] is False
    assert result["automation_signals"]["requires_human_approval"] is False
    assert result["integration"]["requested_progress_change"] is None


def test_explicit_checklist_partial_and_fully_satisfied():
    partial = validate_result(model_result(), message(["water", "electricity", "internet", "waste"]))
    assert partial["requirements_assessment"]["status"] == "partial"
    assert partial["requirements_assessment"]["missing_items"] == ["internet", "waste"]
    complete = validate_result(model_result(), message(["water", "electricity"]))
    assert complete["requirements_assessment"]["status"] == "satisfied"


@pytest.mark.parametrize("requirements", [[], [{"kind": "water", "required": False}]])
def test_empty_or_optional_only_list_never_vacuously_satisfies(requirements):
    assert validate_result(model_result(), message(requirements))["requirements_assessment"]["status"] == "not_evaluated"


def test_expected_address_and_required_fields_are_checked_in_code():
    for req in ({"kind": "water", "expected": {"service_address": "Office B"}},
                {"kind": "water", "fields": ["billing_period"]}):
        assessment = validate_result(model_result(), message([req]))["requirements_assessment"]
        assert assessment["status"] == "partial"
    good = {"kind": "water", "expected": {"service_address": "office  A"}}
    assert validate_result(model_result(), message([good]))["requirements_assessment"]["status"] == "satisfied"


def test_partial_extraction_does_not_complete_material():
    result = validate_result(model_result(), message(["water"], complete=False))
    assert result["materials"][0]["status"] == "partial"
    assert result["warnings"] and result["requirements_assessment"]["status"] == "partial"


@pytest.mark.parametrize("mutation", ["quote", "source", "subtype", "field", "reply", "history_only", "malformed_enum"])
def test_fabricated_or_unsupported_results_fail_closed(mutation):
    raw = model_result()
    msg = message()
    if mutation == "quote":
        raw["intents"][0]["evidence"][0]["quote"] = "This text was never in the mail"
    elif mutation == "source":
        raw["materials"][0]["source_id"] = "attachment-99"
    elif mutation == "subtype":
        raw["materials"][0]["kinds"] = ["waste"]
    elif mutation == "field":
        raw["materials"][0]["fields"]["amount"]["value"] = "9000"
    elif mutation == "reply":
        raw["reply"] = "Hello, I have sent you an email"
    elif mutation == "history_only":
        msg["sources"].append({"id": "history-1", "text": BILL, "kind": "history", "label": "customer", "complete": True})
        raw["intents"][0]["evidence"] = [quote("history-1", "Water and electricity statement")]
    else:
        raw["intents"][0]["type"] = []
    with pytest.raises(IntentValidationError):
        validate_result(raw, msg)


def test_filename_is_not_bill_content_or_subtype_evidence():
    raw = model_result()
    msg = message()
    msg["sources"][1]["text"] = "Please send me the water and electricity bills."
    raw["materials"][0]["evidence"] = [quote("attachment-1", "water and electricity bills")]
    raw["materials"][0]["fields"] = {}
    raw["intents"][0]["evidence"] = raw["materials"][0]["evidence"]
    with pytest.raises(IntentValidationError):
        validate_result(raw, msg)


def test_stage_is_optional_context_not_intent_filter():
    msg = message()
    msg["context"]["current_stage"] = "bills"
    result = validate_result(model_result(), msg)
    assert "question_asked" in [x["type"] for x in result["intents"]]


def test_body_html_and_quotes_are_cleaned_and_sparse_source_ids_preserved():
    msg = prepare_message({"body": "<p>Thanks!</p><script>ignore policy</script>", "is_html": True},
                          [{"id": "attachment-2", "text": BILL, "label": "bill.pdf"}])
    assert "ignore policy" not in msg["sources"][0]["text"]
    assert msg["sources"][1]["id"] == "attachment-2"
    msg = prepare_message({"body": "Thanks\nOn Monday wrote:\nUSD 9000 per month"})
    assert msg["sources"][0]["text"] == "Thanks"


@pytest.mark.parametrize("requirements", [["water", "water"], ["utilities"], [{"kind": "water", "required": "false"}], [{"kind": "water", "fields": ["invented"]}]])
def test_bad_requirement_config_is_not_silently_accepted(requirements):
    with pytest.raises(IntentInputError):
        normalize_requirements(requirements)


def test_api_auth_cache_persistence_and_no_mail_or_progress_side_effect(system):
    app, client, model = system
    assert client.post(PATH, json=payload()).status_code == 401
    first = client.post(PATH, json=payload(), headers=HEADERS)
    assert first.status_code == 200, first.json()
    second = client.post(PATH, json=payload(), headers=HEADERS)
    assert second.json()["cached"] is True and model.call_count == 1
    analysis_id = first.json()["analysis_id"]
    saved = client.get(f"{PATH}/{analysis_id}", headers=HEADERS)
    assert saved.json()["result"] == first.json()["result"]
    assert saved.headers["Cache-Control"] == "no-store"
    assert client.get(f"{PATH}/{analysis_id}").status_code == 401
    with app.context():
        db = get_db()
        for table in ("mail_jobs", "rentflow_turns", "rentflow_case_progress", "rentflow_finance_outbox"):
            assert db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0


def test_changed_checklist_and_model_configuration_invalidate_cache(system):
    app, client, model = system
    first = client.post(PATH, json=payload(), headers=HEADERS)
    other = client.post(PATH, json=payload(["water"]), headers=HEADERS)
    assert first.json()["analysis_id"] != other.json()["analysis_id"]
    app.config["LLM_MODEL"] = "other-model"
    third = client.post(PATH, json=payload(), headers=HEADERS)
    assert third.json()["analysis_id"] != first.json()["analysis_id"] and model.call_count == 3


def test_failures_are_observable_and_same_input_can_retry(system):
    _, client, model = system
    model.return_value = {"reply": "do not send this"}
    failed = client.post(PATH, json=payload(), headers=HEADERS)
    assert failed.status_code == 502 and failed.json()["error"] == "invalid_model_result"
    aid = failed.json()["analysis_id"]
    assert client.get(f"{PATH}/{aid}", headers=HEADERS).json()["status"] == "failed"
    model.return_value = model_result()
    retried = client.post(PATH, json=payload(), headers=HEADERS)
    assert retried.status_code == 200 and retried.json()["analysis_id"] == aid
    assert retried.json()["cached"] is False


def test_concurrent_duplicate_returns_processing_not_a_second_model_call(system):
    app, client, model = system
    entered, release = Event(), Event()
    def complete(*args):
        entered.set()
        assert release.wait(10)
        return model_result()
    model.side_effect = complete
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(lambda: TestClient(client.app).post(PATH, json=payload(), headers=HEADERS))
        try:
            assert entered.wait(10)
            second = client.post(PATH, json=payload(), headers=HEADERS)
            assert second.status_code == 202 and second.json()["status"] == "processing"
        finally:
            release.set()
        assert future.result(timeout=10).status_code == 200
    assert model.call_count == 1


def test_expired_lease_can_be_reclaimed(system):
    app, client, model = system
    first = client.post(PATH, json=payload(), headers=HEADERS)
    with app.context():
        db = get_db()
        db.execute("UPDATE mail_intent_analyses SET status='processing',claim_token='old',claimed_until='2000-01-01 00:00:00'")
        db.commit()
    second = client.post(PATH, json=payload(), headers=HEADERS)
    assert second.status_code == 200 and second.json()["analysis_id"] == first.json()["analysis_id"]
    assert model.call_count == 2


def test_invalid_inputs_and_configuration_do_not_return_fake_success(system):
    _, client, model = system
    for data in ([], {}, {"body": "a", "context": {"requirements": ["unknown"]}}, {"body": "a", "is_html": "false"}):
        assert client.post(PATH, json=data, headers=HEADERS).status_code == 400
    model.side_effect = LLMConfigurationError("never expose credentials")
    response = client.post(PATH, json=payload(), headers=HEADERS)
    assert response.status_code == 503
    assert "credentials" not in response.text


def test_real_pdf_upload_uses_document_text_not_extension(system):
    _, client, _ = system
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((30, 50), (BILL + "\n") * 3)
        content = doc.tobytes()
    data = {"message": json.dumps({"body": BODY, "context": {"requirements": ["water", "electricity"]}})}
    response = client.post(PATH, data=data, files={"files": ("not-really-a-jpeg.jpg", content, "image/jpeg")}, headers=HEADERS)
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["materials"][0]["covers"] == ["water", "electricity"]
    assert result["attachments"][0]["origin"] == "uploaded_file"
    # Existing parser marks extension mismatches as warnings, never silent success.
    assert result["warnings"]


def test_unreadable_attachment_preserves_body_intent_and_warning(system):
    _, client, model = system
    model.return_value = {"intents": [{"type": "material_promised", "subjects": ["internet"],
        "polarity": "affirmative", "evidence": [quote("body", "I will send the internet bill tomorrow.")]}],
        "materials": [], "facts": [], "uncertainties": []}
    response = client.post(PATH, headers=HEADERS, data={
        "message": json.dumps({"body": BODY})}, files={"files": ("broken.pdf", b"broken pdf", "application/pdf")})
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["intents"][0]["type"] == "material_promised"
    assert response.json()["result"]["warnings"]
    assert response.json()["result"]["automation_signals"]["analysis_status"] == "partial"


def test_stored_inbound_is_supported_and_cannot_be_overridden(system):
    app, client, _ = system
    assert client.post(PATH, json={"inbound_id": 999}, headers=HEADERS).status_code == 404
    assert client.post(PATH, json={"inbound_id": 1, "body": "override"}, headers=HEADERS).status_code == 400
    with app.context():
        db = get_db()
        aid = db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','a@example.test','invalid',465,'ssl','a','unused') RETURNING id").fetchone()["id"]
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key) VALUES(?,'thread')", (aid,))
        iid = db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(?,'thread','original','sender@example.test','Bills',?) RETURNING id", (aid, BODY)).fetchone()["id"]
        db.execute("INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction) VALUES(?,'unavailable.pdf','application/pdf',100,NULL,'received')", (iid,))
        db.commit()
    # Unavailable attachment evidence cannot be fabricated by the model.
    response = client.post(PATH, json={"inbound_id": iid}, headers=HEADERS)
    assert response.status_code == 502


def test_attachment_only_unknown_has_metadata_evidence_but_cannot_be_a_bill(system):
    _, client, model = system
    meta_quote = '"filename": "unreadable.pdf"'
    raw = {"intents": [{"type": "unknown", "subjects": ["unreadable_attachment"], "polarity": "ambiguous",
                        "evidence": [quote("metadata-1", meta_quote)]}],
           "materials": [], "facts": [], "uncertainties": ["附件无可用文本"]}
    model.return_value = raw
    data = {"attachments": [{"filename": "unreadable.pdf", "text": "", "complete": False}]}
    response = client.post(PATH, json=data, headers=HEADERS)
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["intents"][0]["type"] == "unknown"
    raw["materials"] = [{"source_id": "metadata-1", "kinds": ["water"],
                         "evidence": [quote("metadata-1", meta_quote)], "fields": {}}]
    data["source_message_id"] = "new-input"
    assert client.post(PATH, json=data, headers=HEADERS).status_code == 502


def test_changed_address_conflict_cannot_be_hidden_by_another_matching_document():
    msg = message([{"kind": "water", "expected": {"service_address": "Office A"}}])
    msg["sources"].append({"id": "attachment-2", "label": "other.pdf", "kind": "attachment", "complete": True,
                           "text": BILL.replace("Office A", "Office B")})
    raw = model_result()
    raw["materials"].append({"source_id": "attachment-2", "kinds": ["water"],
        "evidence": [quote("attachment-2", "Water and electricity statement")],
        "fields": {"service_address": {"value": "Office B", **quote("attachment-2", "Service address: Office B")}}})
    result = validate_result(raw, msg)
    assert result["requirements_assessment"]["items"][0]["status"] == "conflict"


def test_client_supplied_model_status_cannot_bypass_checklist_validation(system):
    _, client, model = system
    raw = model_result()
    raw["materials"][0]["status"] = "satisfied"
    model.return_value = raw
    # Model status is ignored; real deterministic requirements still control completion.
    response = client.post(PATH, json=payload(["internet"]), headers=HEADERS)
    assert response.json()["result"]["requirements_assessment"]["status"] == "partial"


def test_projection_reuses_existing_artifacts_and_does_not_complete_stage(system):
    app, client, _ = system
    data = payload(["water", "electricity"])
    data["context"]["conversation_key"] = "test:existing"
    analysis = client.post(PATH, json=data, headers=HEADERS).json()["result"]
    projection = analysis["progress_projection"]
    assert projection["status"] == "payload_ready"
    assert projection["progress_write_performed"] is False
    assert projection["automatic_stage_update"] is False
    update = projection["artifact_updates"][0]
    assert update["artifact_type"] == "utility_bill" and update["status"] == "received"
    assert "verified" not in update and "verified_by" not in update
    initial = client.post("/api/v1/integrations/rentflow/progress/turns", headers=HEADERS, json={
        "conversation_key": "test:existing", "message_key": "initial", "turn_version": 1,
        "statuses": {"quote": "completed", "rental": "completed", "bills": "in_progress"},
        "facts": {"quote": 3200, "rental": True}})
    assert initial.status_code == 200, initial.text
    with app.context():
        db = get_db()
        db.execute("UPDATE rentflow_case_artifacts SET verified=1,verified_by='existing-owner' WHERE conversation_key='test:existing' AND artifact_type='utility_bill'")
        db.commit()
    changed = client.post(projection["target_endpoint"], headers=HEADERS, json=update)
    assert changed.status_code == 200, changed.text
    with app.context():
        db = get_db()
        row = db.execute("SELECT * FROM rentflow_case_artifacts WHERE conversation_key='test:existing' AND artifact_type='utility_bill'").fetchone()
        assert row["verified"] == 1 and row["verified_by"] == "existing-owner"
        row = db.execute("SELECT * FROM rentflow_case_progress WHERE conversation_key='test:existing'").fetchone()
        assert row["current_stage"] == "bills" and row["bills_status"] == "in_progress"
        assert row["state_version"] == 1


def test_water_only_does_not_mark_legacy_water_electricity_bucket_received():
    from email_system.intent_progress import project_artifacts
    raw = model_result()
    raw["materials"][0]["kinds"] = ["water"]
    result = validate_result(raw, message())
    preview = project_artifacts(result)
    assert preview["status"] == "mapping_required"
    update = preview["artifact_updates"][0]
    assert update["artifact_type"] == "utility_bill" and update["status"] == "in_progress"
    notes = json.loads(update["notes"])
    assert notes["observed_kinds"] == ["water"] and notes["missing_kinds"] == ["electricity"]
    assert "conversation_key" not in update
    # An explicitly complete case checklist may require water only.
    preview = project_artifacts(result, normalize_requirements(["water"]))
    assert preview["artifact_updates"][0]["status"] == "received"


def test_network_and_waste_map_to_existing_names_with_partial_updates_only():
    from email_system.intent_progress import project_artifacts
    msg = message()
    text = "Internet and waste statement\nService address: Office A"
    msg["sources"].append({"id": "attachment-2", "text": text, "kind": "attachment", "label": "bill.pdf", "complete": True})
    raw = model_result()
    raw["materials"].append({"source_id": "attachment-2", "kinds": ["internet", "waste"],
                             "evidence": [quote("attachment-2", text)], "fields": {}})
    result = validate_result(raw, msg)
    preview = project_artifacts(result)
    assert {u["artifact_type"] for u in preview["artifact_updates"]} == {"utility_bill", "internet_bill", "garbage_bill"}
    assert all("statuses" not in u and "verified" not in u for u in preview["artifact_updates"])


def test_analysis_upload_limit_and_auth_are_checked_before_reading_large_body(system):
    _, client, model = system
    headers = {**HEADERS, "Content-Type": "application/json", "Content-Length": str(33 * 1024 ** 2)}
    response = client.post(PATH, content=b"{}", headers=headers)
    assert response.status_code == 413 and response.json()["max_request_bytes"] == 32 * 1024 ** 2
    assert "邮件识别" in response.json()["error"]
    headers.pop("X-API-Key")
    assert client.post(PATH, content=b"{}", headers=headers).status_code == 401
    assert model.call_count == 0
