"""Offline checks for style coverage across the standalone rental application flow."""

import socket

import pytest

from email_system.rental_autonomy import outgoing_text
from email_system.rental_dialogue import process_turn
from email_system.rental_requirements import (
    BUDGET_USD,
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
    assert standard.startswith("Hello Alex,") and standard.endswith("Kind regards,")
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
        assert "team can take over" in body.casefold()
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
    assert "another available independent commercial office" in out["reply"]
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
    assert standard.startswith("Hello,") and "Kind regards," in standard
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
