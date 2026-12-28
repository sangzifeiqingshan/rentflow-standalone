"""Offline checks for style coverage across the standalone rental application flow."""

import re
import socket
from pathlib import Path

import pytest

from email_system.rental_autonomy import outgoing_text
from email_system.rental_dialogue import process_turn
from email_system.rental_requirements import (
    BUDGET_USD,
    QUESTIONS,
    VERSION,
    opening,
    plan,
    reply_for,
)
from email_system.rentflow_agent.prompt_guard import find_ai_phrases
from email_system.rentflow_agent.scenario_library import SCENARIO_EXPRESSIONS
from email_system.rentflow_agent.styles import (
    DEFAULT_STYLE,
    MERGED_STYLES,
    canonical_style_id,
    canonical_style_ids,
    get_style,
    reply_greeting,
    style_ids,
)
from test_rental_application import complete_state


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Real mail and network are forbidden in scenario tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)


REQUIRED_OPENING_WORDS = ("commercial", "shared", "water", "electricity", "monthly",
                          "one-month deposit", "flexible on lease length")


def test_opening_varies_by_style_and_keeps_requirements():
    record = {"address": "Example Office", "agent_name": "Alex"}
    standard = opening(record)
    assert standard == opening(record, DEFAULT_STYLE)
    assert standard.startswith("Hello Alex,") and "Kind regards" not in standard
    assert all(word in standard for word in REQUIRED_OPENING_WORDS)
    bodies = {}
    for style_id in style_ids():
        body = opening(record, style_id)
        assert all(word in body for word in REQUIRED_OPENING_WORDS), style_id
        assert body.startswith(get_style(style_id)["greeting"].format(name="Alex")), style_id
        assert body == opening(record, canonical_style_id(style_id))
        assert find_ai_phrases(body) == []
        bodies[style_id] = body
    assert len({bodies[style_id] for style_id in canonical_style_ids()}) >= 12
    assert len(style_ids()) == 30 and len(MERGED_STYLES) == 8
    # Contact-only brokers still get the requirement ask and never an invented listing.
    contact_only = opening({"agent_name": "Example Broker"}, "formal")
    assert "have or represent any suitable spaces" in contact_only
    assert "independent commercial office" in contact_only
    assert "your listing" not in contact_only


def test_reply_for_keeps_budget_identity_and_commitment_boundaries_across_styles():
    state = complete_state()
    state["facts"]["monthly_rent"]["value"]["amount"] = 6000
    state["facts"]["monthly_rent"]["evidence"] = "The rent is USD 6000 per month."
    decision = plan(state)
    assert decision["status"] == "collecting" and "monthly_rent" in decision["missing"]
    standard = reply_for(state, decision)
    assert "no more than USD 5,000" in standard
    for style_id in canonical_style_ids():
        styled = dict(state, style_id=style_id)
        body = reply_for(styled, decision)
        assert body.startswith(reply_greeting(style_id)), style_id
        assert "5,000" in body, (style_id, body)
        assert "we accept" not in body.casefold(), (style_id, body)
        assert find_ai_phrases(body) == []
    # Ready/review replies keep the explicit no-booking/no-payment disclaimer.
    ready = dict(state, style_id="formal")
    ready["facts"]["monthly_rent"]["value"]["amount"] = 4500
    ready["facts"]["monthly_rent"]["evidence"] = "The rent is USD 4500 per month."
    body = reply_for(ready, plan(ready))
    assert body.startswith(reply_greeting("formal"))
    assert "does not confirm a booking" in body and "signed lease" in body
    assert "payment" in body
    # Not-suitable replies vary by style but still refuse.
    bad = complete_state()
    bad["facts"]["shared_office"]["value"] = True
    bad["facts"]["shared_office"]["evidence"] = "It is a shared office."
    standard_refusal = reply_for(bad, plan(bad))
    assert "do not meet our current requirements" in standard_refusal
    for style_id in canonical_style_ids():
        styled = dict(bad, style_id=style_id)
        refusal = reply_for(styled, plan(styled))
        assert refusal.startswith(reply_greeting(style_id)), style_id
        assert "?" not in refusal
        assert find_ai_phrases(refusal) == []


def test_policy_answers_keep_honest_identity_and_budget_for_all_styles():
    for style_id in canonical_style_ids():
        state = {"workflow_version": VERSION, "facts": {}, "conflicts": {}, "intent": "business",
                 "style_id": style_id, "questions": ["Is this an AI or a real person?", "What is your budget?"]}
        decision = {"status": "collecting", "missing": ["monthly_rent"], "review_reasons": [],
                    "next_fields": ["monthly_rent"], "negotiation_fields": []}
        body = reply_for(state, decision)
        assert body.startswith(reply_greeting(style_id))
        assert "automated assistant" in body.casefold()
        assert "take over" not in body.casefold()
        assert "5,000" in body
        assert "we will not pretend to be a human" in body.casefold() or "automated assistant" in body.casefold()
        assert find_ai_phrases(body) == []


def test_dialogue_keeps_style_for_wait_refusal_and_other_turns():
    wait = "Please wait while I check."
    standard_state, _, standard_out = process_turn(
        {}, {"intent": "wait", "updates": [], "questions": []}, {"current": wait}, "m1", "P")
    assert standard_out["reply"].startswith("Hello,")
    formal_previous = {"style_id": "formal"}
    formal_state, _, formal_out = process_turn(
        formal_previous, {"intent": "wait", "updates": [], "questions": []}, {"current": wait}, "m1", "P")
    assert formal_out["reply"].startswith(reply_greeting("formal"))
    assert formal_state["style_id"] == "formal"
    assert "wait" in formal_out["reply"].casefold() or "pause" in formal_out["reply"].casefold()
    # A shared-office refusal uses the style greeting and closing and asks nothing.
    shared = "It is a shared office."
    raw = {"intent": "business", "updates": [{
        "field": "shared_office", "value": True, "source_id": "current",
        "evidence": shared, "correction": False}], "questions": []}
    state, _, out = process_turn({"style_id": "friendly"}, raw, {"current": shared}, "m2", "P")
    assert state["style_id"] == "friendly"
    assert out["reply"].startswith(reply_greeting("friendly"))
    assert "?" in out["reply"]
    assert any(word in out["reply"].casefold() for word in ("another", "alternative", "other"))
    assert "Kind regards" not in out["reply"]
    assert out["active_plan"]["status"] == "not_suitable"
    # The next turn keeps the same stored style.
    _, _, again = process_turn(state, {"intent": "courtesy", "updates": [], "questions": []},
                               {"current": "Thank you."}, "m3", "P")
    assert again["reply"].startswith(reply_greeting("friendly"))


def test_autonomy_outgoing_text_uses_style_layer_for_fixed_application_question():
    decision = {"automation": {"questions": [
        "The stated office conditions fit our requirements. Please send the lease application form, "
        "submission instructions and the list of required company documents."]}}
    standard = outgoing_text({}, decision, "default")
    assert standard.startswith("Hello,") and "Kind regards," not in standard
    assert "application form" in standard
    bodies = set()
    for style_id in canonical_style_ids():
        text = outgoing_text({"style_id": style_id}, decision, "default")
        assert text.startswith(reply_greeting(style_id)), style_id
        assert any(word in text.casefold() for word in ("application", "lease", "document")), (style_id, text)
        assert find_ai_phrases(text) == []
        bodies.add(text)
    assert len(bodies) >= 6


def test_library_has_full_scope_in_standalone_copy():
    assert len(SCENARIO_EXPRESSIONS) == 180
    assert {item["category"] for item in SCENARIO_EXPRESSIONS} == {
        "inquiry", "clarification", "budget", "rental_terms", "bills", "video",
        "mail_service", "counteroffer", "application", "supplement", "broker_referral",
        "hold_refuse_stop", "payment_followup",
    }
    assert BUDGET_USD == 5000


BAD_OUTPUT = re.compile(
    r"the current rate|4,800|the agreed date|the requested scope|the listed area|"
    r"the quoted fee|the the\b|USD month|\{|\}|Kind regards|Thanks for the details",
    re.I,
)


def _rent_state(style_id, amount=6000):
    return {"style_id": style_id, "facts": {
        "monthly_rent": {"value": {"amount": amount, "currency": "USD", "period": "month"},
                         "evidence": f"USD {amount} per month", "source_id": "current",
                         "message_key": "m1"}},
        "intent": "business"}


def test_collecting_questions_are_field_accurate_clean_and_deduplicated():
    for style_id in canonical_style_ids():
        state = {"style_id": style_id, "facts": {}, "intent": "business"}
        first = reply_for(state, {"status": "collecting",
                                  "next_fields": ["rental_available", "commercial_address"]})
        assert first.startswith(reply_greeting(style_id))
        assert "available" in first.casefold() and "commercial" in first.casefold(), (style_id, first)
        assert not BAD_OUTPUT.search(first), (style_id, first)
        assert find_ai_phrases(first) == []
        questions = [line.strip() for line in first.splitlines() if line.strip().endswith("?")]
        assert 1 <= len(questions) <= 2 and len(questions) == len(set(questions)), (style_id, first)
        for field in QUESTIONS:
            body = reply_for(state, {"status": "collecting", "next_fields": [field]})
            assert body.startswith(reply_greeting(style_id)), (style_id, field)
            assert not BAD_OUTPUT.search(body), (style_id, field, body)
            asked = [line.strip() for line in body.splitlines() if line.strip().endswith("?")]
            assert len(asked) <= 2 and len(asked) == len(set(asked)), (style_id, field, body)


def test_all_status_replies_avoid_placeholder_leaks_and_signoff():
    for style_id in canonical_style_ids():
        state = {"style_id": style_id, "facts": {}, "intent": "business"}
        for status in ("not_suitable", "ready_for_application", "review_required"):
            body = reply_for(state, {"status": status, "next_fields": []})
            assert body.startswith(reply_greeting(style_id))
            assert not BAD_OUTPUT.search(body), (style_id, status, body)
            assert find_ai_phrases(body) == []
        for intent in ("wait", "courtesy"):
            body = reply_for(dict(state, intent=intent), {"status": "collecting", "next_fields": []})
            assert body.startswith(reply_greeting(style_id))
            assert not BAD_OUTPUT.search(body), (style_id, intent, body)
        over = reply_for(_rent_state(style_id), {"status": "collecting", "next_fields": ["monthly_rent"]})
        assert "5,000" in over and not BAD_OUTPUT.search(over), (style_id, over)
        for negotiation in ("walkthrough_video", "mail_receiving"):
            body = reply_for(state, {"status": "collecting", "next_fields": [negotiation],
                                     "negotiation_fields": [negotiation]})
            assert not BAD_OUTPUT.search(body), (style_id, negotiation, body)
        for field in ("monthly_rent", "independent_water_bill"):
            body = reply_for(state, {"status": "collecting", "next_fields": [field], "conflict": True})
            assert not BAD_OUTPUT.search(body), (style_id, field, body)


def test_default_autonomous_questions_are_styled_and_keep_business_content(monkeypatch):
    monkeypatch.setenv("RENTAL_AUTONOMOUS_ENABLED", "true")
    questions = [
        "Thank you for the update. We will wait for the requested update and follow up at the appropriate time.",
        "Please clarify the conflicting or incomplete details for this exact office before we proceed with the application.",
        "We handle rental enquiries through this automated email assistant. Please send the terms, questions or application instructions here so we can continue in writing.",
        "Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.",
        "Can you arrange a legitimate waste collection bill for this specific premises, or recommend another office meeting this requirement?",
        "Can you arrange a legitimate internet service bill for this specific premises, or recommend another office meeting this requirement?",
        "Could you recommend another suitable independent office whose provider can supply all required videos and letter-handling services?",
        "Could you accept a one-month deposit and rent paid monthly, instead of the proposed advance payment terms?",
        "Could we agree on USD 50 total for all indoor, outdoor and outdoor company-name sign filming, charged once?",
        "Could we agree on USD 50 per month covering receiving company letters and photographing/sending them, with no additional per-letter charges?",
        "What application information is required before you can confirm these conditions? Please send the form and document checklist; the independent office and separate bills remain required.",
        "These terms do not yet meet our requirements. Do you have another independent commercial office with separate water and electricity bills within our budget?",
        "Could you waive the additional application, broker or administrative charges mentioned, or offer an alternative without these charges? Our filming and letter-handling budgets do not authorize other fees. Please itemize any remaining mandatory charges.",
        "The stated office conditions fit our requirements. Please send the lease application form, submission instructions and the list of required company documents. Please also send the draft lease and any applicable service agreement.",
        "Please confirm receipt of our application information and provide the draft lease and next processing steps.",
        "We have recorded the signing service confirmation for this office. Please confirm the remaining payment and handover steps and provide any outstanding office documents or videos.",
        "Please process our rental application using the following authorized company information:\nSynthetic Authorized Tenant LLC\nPlease confirm receipt and advise of any required attachments or next steps.",
        "We can proceed on the quoted service charges: USD 80 total, charged once, for the agreed filming and outdoor company-name signage scope. This is not confirmation of a signed lease or a completed payment.",
    ]
    state = _rent_state("formal")
    for question in questions:
        decision = {"automation": {"questions": [question]}}
        bodies = {}
        for style_id in canonical_style_ids():
            text = outgoing_text(dict(state, style_id=style_id), decision, "default")
            assert text.startswith(reply_greeting(style_id)), (style_id, question)
            assert not BAD_OUTPUT.search(text), (style_id, question, text)
            assert find_ai_phrases(text) == [], (style_id, question, text)
            bodies[style_id] = text
        assert len(set(bodies.values())) >= 6, question
    fit = outgoing_text({"style_id": "formal"}, {"automation": {"questions": [
        "The stated office conditions fit our requirements. Please send the lease application form, "
        "submission instructions and the list of required company documents."]}}, "default")
    assert "document" in fit.casefold() and "application" in fit.casefold()
    profile = outgoing_text({"style_id": "casual_short"}, {"automation": {"questions": [
        "Please process our rental application using the following authorized company information:\n"
        "Synthetic Authorized Tenant LLC\nPlease confirm receipt and advise of any required attachments or next steps."]}}, "default")
    assert "Synthetic Authorized Tenant LLC" in profile
    charges = outgoing_text({"style_id": "formal"}, {"automation": {"questions": [
        "We can proceed on the quoted service charges: USD 80 total, charged once, for the agreed filming scope. "
        "This is not confirmation of a signed lease or a completed payment."]}}, "default")
    assert "not confirmation of a signed lease or a completed payment" in charges


def test_rule_7_changed_condition_is_explained_in_every_style(monkeypatch):
    monkeypatch.setenv("RENTAL_AUTONOMOUS_ENABLED", "true")
    previous = {"workflow_version": VERSION, "facts": {
        "monthly_rent": {"value": {"amount": 4200, "currency": "USD", "period": "month"},
                         "evidence": "USD 4200 per month", "source_id": "current", "message_key": "m1"},
        "rental_available": {"value": True, "evidence": "Available.", "source_id": "current", "message_key": "m1"}}}
    raw = {"intent": "business", "updates": [{
        "field": "monthly_rent", "value": {"amount": 6000, "currency": "USD", "period": "month"},
        "source_id": "current", "evidence": "Actually, the rent is now USD 6,000 per month.",
        "correction": True}], "questions": []}
    for style_id in canonical_style_ids():
        _, _, out = process_turn(dict(previous, style_id=style_id), raw,
                                 {"current": "Actually, the rent is now USD 6,000 per month."}, "m1", "P")
        reply = out["reply"]
        assert reply.startswith(reply_greeting(style_id))
        assert "4,200" in reply and "6,000" in reply, (style_id, reply)
        assert "we accept" not in reply.casefold()
        assert "Kind regards" not in reply


def test_consecutive_collecting_replies_do_not_reuse_same_opening(monkeypatch):
    for mode in ("false", "true"):
        monkeypatch.setenv("RENTAL_AUTONOMOUS_ENABLED", mode)
        for style_id in ("standard", "formal", "casual_short", "friendly"):
            previous = {"workflow_version": VERSION, "style_id": style_id, "facts": {}}
            state1, _, first = process_turn(previous, {"intent": "business", "updates": [], "questions": []},
                                            {"current": "Hello, I saw your office listing online."}, "m1", "P")
            current = "Yes, the office is available and this is a commercial address."
            raw = {"intent": "business", "updates": [
                {"field": "rental_available", "value": True, "source_id": "current",
                 "evidence": "the office is available", "correction": False},
                {"field": "commercial_address", "value": True, "source_id": "current",
                 "evidence": "this is a commercial address", "correction": False}], "questions": []}
            _, _, second = process_turn(state1, raw, {"current": current}, "m2", "P")

            def first_body_line(text):
                blocks = [block.strip() for block in text.split("\n\n") if block.strip()]
                return blocks[1] if len(blocks) > 1 else ""

            assert "Thanks for the details." not in first["reply"]
            assert "Thanks for the details." not in second["reply"]
            assert "Kind regards" not in first["reply"] and "Kind regards" not in second["reply"]
            assert first_body_line(first["reply"]) != first_body_line(second["reply"]), (mode, style_id)


def test_dialogue_edge_branches_are_style_aware(monkeypatch):
    monkeypatch.setenv("RENTAL_AUTONOMOUS_ENABLED", "false")

    def replies(style_id):
        base = {"workflow_version": VERSION, "style_id": style_id, "facts": {}}
        waiting = process_turn(base, {"intent": "business", "updates": [], "questions": [],
                                      "conversation_intent": "no_options"},
                               {"current": "Sorry, no office is available at the moment."}, "w", "P")[2]["reply"]
        shared = process_turn(base, {"intent": "business", "updates": [{
            "field": "shared_office", "value": True, "source_id": "current",
            "evidence": "It is a shared office.", "correction": False}], "questions": []},
            {"current": "It is a shared office."}, "s", "P")[2]["reply"]
        clarify = process_turn(base, {"intent": "business", "updates": [{
            "field": "monthly_rent", "value": {"amount": 3000, "currency": "USD", "period": "month"},
            "source_id": "current", "evidence": "USD 3000 per month"}], "questions": []},
            {"current": "The rent is around 3000."}, "c", "P")[2]["reply"]
        viewing = process_turn(base, {"intent": "business", "updates": [], "questions": [],
            "opportunities": [{"kind": "viewing", "source_id": "current",
                               "evidence": "You are welcome to visit on Friday at 3pm.",
                               "description": "You are welcome to visit on Friday at 3pm."}]},
            {"current": "Yes, the office is available. You are welcome to visit on Friday at 3pm."}, "v", "P")[2]["reply"]
        scope = process_turn({"workflow_version": VERSION, "style_id": style_id, "facts": {
            "rental_available": {"value": True, "evidence": "available", "source_id": "current", "message_key": "m1"}}},
            {"intent": "business", "updates": [], "questions": []},
            {"current": "We have two offices: Suite A is 3000 USD per month, Suite B is 3500 USD per month."},
            "o", "P")[2]["reply"]
        return {"waiting": waiting, "shared": shared, "clarify": clarify, "viewing": viewing, "scope": scope}

    formal, casual, standard = replies("formal"), replies("casual_short"), replies("standard")
    for key in formal:
        assert formal[key] != casual[key], key
        for text in (formal[key], casual[key], standard[key]):
            assert "Kind regards" not in text
            assert "Thanks for the information" not in text
    assert "Which specific office" in standard["scope"]


def test_catalog_templates_render_cleanly_with_production_defaults():
    from email_system.rentflow_agent.scenario_library import expression, render_expression
    terms = render_expression(expression("rental_terms_010"), {
        "address": "the office", "old_term": "the previous terms", "new_term": "the updated terms"})
    assert "the updated the updated" not in terms and "We can work with the new terms." in terms
    mail = render_expression(expression("mail_service_006"), {"fee": "the quoted fee", "office": "the office"})
    assert mail == "Does the quoted fee cover both receiving letters and sending photos for the office?"
    guarantee = expression("rental_terms_006")
    assert "option_a" not in guarantee["fields"]
    assert "Which guarantee option works better" not in guarantee["text"]


def test_report_samples_are_from_production_and_free_of_stale_errors():
    report = (Path(__file__).resolve().parents[1] / "docs" / "scenario_style_report.md").read_text(encoding="utf-8")
    for bad in ("the the monthly rent", "4,800 USD month", "Please do not contact us again",
                "the quoted fee of the quoted fee", "the current rate"):
        assert bad not in report
    assert "Thanks!" in report
    assert "Could you confirm the rent for the office in USD per month" in report


def test_policy_answers_are_style_aware_and_keep_required_facts():
    questions = [
        ("What city or neighborhood are you looking in?", "not confirmed a preferred city"),
        ("How many square feet do you need?", "not confirmed a precise size"),
        ("What is the proposed use?", "exact business activity"),
        ("How long is the lease term?", "flexible on lease length"),
        ("Do you need videos?", "not indoors"),
        ("Can we negotiate a filming fee?", "negotiating compensation"),
        ("What is your company address?", "Company-specific legal details"),
        ("Can you visit tomorrow at 10?", "not confirmed its availability"),
    ]
    for style_id in canonical_style_ids():
        for question, phrase in questions:
            state = {"style_id": style_id, "facts": {}, "intent": "business", "questions": [question]}
            body = reply_for(state, {"status": "collecting", "next_fields": ["monthly_rent"]})
            assert phrase in body, (style_id, question, body)
            assert not BAD_OUTPUT.search(body), (style_id, question, body)
            assert find_ai_phrases(body) == [], (style_id, question, body)
    formal = reply_for({"style_id": "formal", "facts": {}, "intent": "business",
                        "questions": ["What is the proposed use?"]},
                       {"status": "collecting", "next_fields": ["monthly_rent"]})
    casual = reply_for({"style_id": "casual_short", "facts": {}, "intent": "business",
                        "questions": ["What is the proposed use?"]},
                       {"status": "collecting", "next_fields": ["monthly_rent"]})
    assert "will not invent those details" in formal
    assert "make those details up" in casual
    assert formal != casual
