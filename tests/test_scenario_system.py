"""Offline checks for the scenario expression layer, style merges and 12 rules."""

import json
import socket
from unittest.mock import Mock

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rentflow_agent import scenario_library as lib
from email_system.rentflow_agent.assistant import create_assistant_graph
from email_system.rentflow_agent.prompt_guard import (
    find_ai_phrases,
    find_style_issues,
    guard_reply,
)
from email_system.rentflow_agent.reply_rules import CUSTOMER_WRITING_RULES
from email_system.rentflow_agent.rent_budget import budget_reply, enforce_budget
from email_system.rentflow_agent.scenario_library import (
    CATEGORY_COUNTS,
    CATEGORY_LABELS,
    SCENARIO_EXPRESSIONS,
    TOTAL_EXPRESSIONS,
    enforce_scenario_safety,
    find_scenario_issues,
    render_expression,
    scenario_reply,
    scenario_sentence,
    workflow_situation,
)
from email_system.rentflow_agent.service import opening_for_mail, opening_message, run_turn
from email_system.rentflow_agent.styles import (
    DEFAULT_STYLE,
    MERGED_STYLES,
    STYLES,
    assigned_style,
    canonical_style_id,
    canonical_style_ids,
    canonical_styles,
    get_style,
    reply_greeting,
    style_formality,
    style_ids,
    style_rule,
)
from email_system.rentflow_agent.workflow_prompt import WORKFLOW_VERSION, messages_for_turn


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Real mail and network are forbidden in scenario tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)


VALUES = {
    "address": "100 Test Street", "office": "100 Test Street",
    "rent": "USD 6,000 per month", "budget": "USD 5,000", "target": "4,800",
    "offer": "4,800", "currency": "USD", "period": "month", "amount": "4,800",
    "scope": "the whole office", "included": "the agreed services", "charges": "utilities",
    "area": "1,200 sq ft", "topic": "the monthly rent", "other_topic": "the utility bills",
    "option_a": "the quoted rent", "option_b": "the service fee",
    "statement": "the rent is negotiable", "interpretation": "the rent can be reduced",
    "detail": "the monthly rent", "item": "rent", "status": "confirmed",
    "condition": "the rent includes utilities", "detail_a": "the rent", "detail_b": "the bills",
    "name": "utilities", "service": "the filming service", "tenant": "Company B",
    "guarantor": "Company A", "old_term": "two months' deposit", "new_term": "one month's deposit",
    "deposit": "one month's rent", "utility": "water", "fee": "USD 50 per month",
    "limit": "4,900", "service_a": "the indoor video", "service_b": "the outdoor video",
    "document": "the water bill", "document_received": "the water bill",
    "document_missing": "the electricity bill", "field": "the service address",
    "wrong_address": "10 Other Road", "correct_address": "100 Test Street",
    "broker_name": "Alex", "date": "Friday",
}

BASE_ACTIVE = (
    "not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed",
    "identity_not_asked",
)


# ---------------------------------------------------------------------------
# Catalog, metadata, style merge
# ---------------------------------------------------------------------------

def test_catalog_has_13_categories_and_180_configured_expressions():
    assert TOTAL_EXPRESSIONS == 180
    assert len(SCENARIO_EXPRESSIONS) == 180
    assert len(CATEGORY_COUNTS) == 13
    assert set(CATEGORY_COUNTS) == set(CATEGORY_LABELS)
    assert sum(CATEGORY_COUNTS.values()) == 180
    counts = {}
    for item in SCENARIO_EXPRESSIONS:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    assert counts == CATEGORY_COUNTS
    assert len({item["id"] for item in SCENARIO_EXPRESSIONS}) == 180
    assert len({item["text"] for item in SCENARIO_EXPRESSIONS}) == 180


def test_every_expression_declares_required_metadata_and_fields():
    for item in SCENARIO_EXPRESSIONS:
        assert item["intents"] and all(isinstance(value, str) and value for value in item["intents"])
        assert item["formality"] in lib.FORMALITY_LEVELS
        assert item["stages"] and set(item["stages"]) <= set(lib.STAGES)
        assert item["prohibited"] and all(isinstance(value, str) and value for value in item["prohibited"])
        assert item["fields"] and item["fields"] == lib._placeholders(item["text"])
        # Every placeholder is replaceable and rendering never leaves braces.
        rendered = render_expression(item, {field: "X" for field in item["fields"]})
        assert "{" not in rendered and "}" not in rendered
    with pytest.raises(ValueError):
        render_expression(SCENARIO_EXPRESSIONS[0], {})


def test_every_expression_is_cliche_free_and_structurally_bounded():
    for item in SCENARIO_EXPRESSIONS:
        text = item["text"]
        assert find_ai_phrases(text) == [], item["id"]
        assert "—" not in text and "–" not in text, item["id"]
        assert text.count("?") + text.count("？") <= 2, item["id"]
        assert text.count("!") <= 1, item["id"]
        assert "\n" not in text, item["id"]
        assert not find_style_issues(text, DEFAULT_STYLE), item["id"]


def test_rendered_expressions_have_no_grammar_glitches_or_inverted_stop_wording():
    import re
    for item in SCENARIO_EXPRESSIONS:
        rendered = render_expression(item, VALUES)
        assert not re.search(r"\b(?:the the|a a|to to|of of|USD USD)\b", rendered, re.I), (item["id"], rendered)
        assert not re.search(r"\b(?:USD|EUR|GBP)\s+(?:month|year|week|day)\b", rendered, re.I), (item["id"], rendered)
        assert "the office at the office" not in rendered.casefold(), (item["id"], rendered)
        if "{period}" in item["text"]:
            assert "per {period}" in item["text"], item["id"]
        if "stop_contact" in item["intents"]:
            # We are the party that received the opt-out request; never ask the
            # other side to stop writing to us, and always confirm we stop.
            assert "we will not contact" in rendered.casefold(), (item["id"], rendered)
            assert "do not contact us" not in rendered.casefold(), (item["id"], rendered)
    # With the production fallback wording ("the office"), no stacked "at" remains.
    prod = {**VALUES, "address": "the office", "office": "the office"}
    for item in SCENARIO_EXPRESSIONS:
        rendered = render_expression(item, prod)
        assert "the office at the office" not in rendered.casefold(), (item["id"], rendered)


def test_style_catalog_keeps_30_ids_and_merges_effect_duplicates():
    assert len(style_ids()) == len(STYLES) == 30
    assert len(canonical_styles()) == len(canonical_style_ids()) == 22
    assert len(MERGED_STYLES) == 8
    for alias, canonical in MERGED_STYLES.items():
        assert alias in style_ids() and canonical in canonical_style_ids()
        assert canonical_style_id(alias) == canonical
        assert get_style(alias) is get_style(canonical)
        assert reply_greeting(alias) == reply_greeting(canonical)
        assert style_rule(alias) == style_rule(canonical)
    assert canonical_style_id("no_frills") == "concise"
    assert canonical_style_id("steady_professional") == "standard"
    assert canonical_style_id("thoughtful") == "calm_reassuring"
    # Stable assignment only hands out canonical styles.
    assigned = {assigned_style(f"contact{index}@example.com") for index in range(120)}
    assert assigned <= set(canonical_style_ids())
    assert len(assigned) >= 8
    for style_id in canonical_style_ids():
        assert style_formality(style_id) in lib.FORMALITY_LEVELS
        assert get_style(style_id)["canonical"] == style_id


def test_selection_is_deterministic_and_filters_prohibited_scenarios():
    first = scenario_reply("formal", "budget", intent="quote_negotiation", stage="counteroffer",
                           active=(*BASE_ACTIVE, "over_budget"), values=VALUES, salt="same")
    again = scenario_reply("formal", "budget", intent="quote_negotiation", stage="counteroffer",
                           active=(*BASE_ACTIVE, "over_budget"), values=VALUES, salt="same")
    assert first == again
    # Aliases resolve to the same canonical voice.
    assert scenario_reply("steady_professional", "budget", intent="quote_negotiation",
                          stage="counteroffer", active=(*BASE_ACTIVE, "over_budget"),
                          values=VALUES, salt="same") == scenario_reply(
        "standard", "budget", intent="quote_negotiation", stage="counteroffer",
        active=(*BASE_ACTIVE, "over_budget"), values=VALUES, salt="same")
    # An over-budget acceptance is filtered out.
    assert lib.expressions_for("budget", intent="accept_quote", active=("over_budget",)) == ()
    # Stop contact filters normal courtesy/asks; stop-contact expressions remain.
    assert lib.expressions_for("hold_refuse_stop", intent="courtesy", active=("stop_contact",)) == ()
    stop = scenario_reply("formal", "hold_refuse_stop", intent="stop_contact",
                          stage="hold_refuse_stop", active=("stop_contact",),
                          values=VALUES, salt="stop")
    assert stop and "?" not in stop and "not contact" in stop.casefold()
    # Normal contact excludes stop-contact expressions.
    assert lib.expressions_for("hold_refuse_stop", intent="stop_contact",
                               active=("not_explicit_stop_request",)) == ()
    # Identity expressions are only offered when the identity question is active.
    assert lib.expressions_for("hold_refuse_stop", intent="identity_check", active=BASE_ACTIVE) == ()
    identity = scenario_reply("formal", "hold_refuse_stop", intent="identity_check",
                              stage="inquiry", active=("not_explicit_stop_request",
                                                       "signing_not_confirmed", "payment_not_confirmed"),
                              values=VALUES, salt="identity")
    assert "for our company" in identity.casefold()
    assert "automated" not in identity.casefold() and "take over" not in identity.casefold()


def test_prompt_carries_12_rules_identity_and_situation_expressions():
    rules = CUSTOMER_WRITING_RULES
    for required in (
        "先回答对方本轮问题", "默认只提出 1 到 2 个重点问题", "根据来信内容决定长度",
        "0 到 2 条礼貌或衔接表达", "不连续使用完全相同的开头和结尾", "不机械复述对方整句话",
        "已确认的条件不重复询问", "还价时明确金额、计费周期和服务范围",
        "“接受报价”“接受租赁条件”“签约完成”“付款完成”必须分别表达",
        "不得为了风格添加地区、到访计划、其他房源或紧迫程度",
        "5000 美元租金边界", "固定模板", "automated email assistant",
    ):
        assert required in rules, required
    prompt = messages_for_turn([], {}, {}, "customer", "The rent is USD 6,000 per month.", "formal")
    system = prompt[0]["content"]
    assert get_style("formal")["reply"] in system
    assert "本轮情境表达参考" in system
    assert "本轮邮件风格" in system
    assert "客户回复统一使用" in system
    assert "以 Kind regards, 结束" not in system
    assert WORKFLOW_VERSION in prompt[1]["content"]


# ---------------------------------------------------------------------------
# Individual rules
# ---------------------------------------------------------------------------

def test_rule_1_answer_first_and_do_not_reply_with_only_pleasantries():
    assert "missing_answer" in find_scenario_issues("Hello,\n\nThanks!", {}, "Is the office available?")
    clean = "Hello,\n\nYes, it is available. Would you be willing to rent it to us?"
    assert find_scenario_issues(clean, {}, "Is the office available?") == []


def test_rule_2_default_one_or_two_questions_never_three():
    assert "questions" not in find_scenario_issues(
        "Hello,\n\nIs it available? What is the monthly rent?", {}, "Any update?")
    assert "questions" in find_scenario_issues(
        "Hello,\n\nIs it available? What is the rent? What unit is that?", {}, "Any update?")


def test_rule_3_short_confirmation_gets_short_reply_not_the_checklist():
    long_reply = ("Hello,\n\nThanks for confirming. Could you confirm the monthly rent? "
                  "Could you also send the water bill? We would also like a video.")
    issues = find_scenario_issues(long_reply, {}, "Yes, that works.")
    assert "too_long_for_short_message" in issues
    short = "Hi,\n\nGreat, we will note that. Could you send the water bill?"
    assert "too_long_for_short_message" not in find_scenario_issues(short, {}, "Yes, that works.")


def test_rule_4_zero_to_two_pleasantries_per_email():
    ok = "Hello,\n\nThanks, we can do that. Could you send the bill?"
    assert "too_many_pleasantries" not in find_scenario_issues(ok, {}, "Can you send it?")
    too_many = ("Hello,\n\nThanks so much, we really appreciate it and are happy to help. "
                "Please confirm the rent. Sorry for the trouble.")
    assert "too_many_pleasantries" in find_scenario_issues(too_many, {}, "Any update?")


def test_rule_5_repeated_opening_and_closing_are_detected_and_varied():
    state = {
        "style_id": "standard",
        "history": [{"speaker": "assistant", "text": "Hello,\n\nThanks for confirming. Would you send the bill?"}],
    }
    repeated = "Hello,\n\nThanks for confirming. Would you send the bill?"
    issues = find_scenario_issues(repeated, state, "Yes.")
    assert "repeated_opening" in issues and "repeated_closing" in issues
    result = enforce_scenario_safety({"action": "send_email", "reply": repeated}, state, "Yes.", "standard")
    assert result["reply"] != repeated
    # Facts and the question survive; only the framing changes.
    assert "send the bill" in result["reply"] and "?" in result["reply"]


def test_rule_6_does_not_parrot_the_whole_incoming_sentence():
    incoming = "We can provide the water bill and the electricity bill for this office next week."
    parroted = "Hello,\n\nWe can provide the water bill and the electricity bill for this office next week. Thanks."
    assert "parrots_incoming" in find_scenario_issues(parroted, {}, incoming)
    answer = "Hello,\n\nThat works. Could you send the water bill for the office?"
    assert "parrots_incoming" not in find_scenario_issues(answer, {}, incoming)


def test_rule_7_confirmed_conditions_are_not_reasked_but_changes_are_explained():
    state = {"statuses": {"quote": "completed", "bills": "completed"},
             "facts": {"quote": 4200}}
    reask = "Hello,\n\nCould you confirm the monthly rent for the office?"
    assert "reasks_confirmed" in find_scenario_issues(reask, state, "Okay, thanks.")
    changed = "Hello,\n\nThe rent is now USD 6,000 per month. Could you confirm whether it can be reduced to below USD 5,000?"
    assert "reasks_confirmed" not in find_scenario_issues(changed, state, "The rent is now USD 6,000.")
    # Asking to send an already-agreed bill is a supplement request, not a re-ask.
    supplement = "Hello,\n\nCould you send a recent water bill for the office?"
    assert "reasks_confirmed" not in find_scenario_issues(supplement, state, "Here is an update.")


def test_rule_8_counteroffers_state_amount_currency_period_and_scope():
    offers = [item for item in SCENARIO_EXPRESSIONS
              if item["category"] == "counteroffer"
              and any(intent in ("counteroffer", "negotiate") for intent in item["intents"])
              and "clarify" not in item["intents"]
              and not item["text"].startswith(("Could you clarify", "Which services", "Could you combine"))
              and any(field in item["fields"] for field in ("amount", "offer", "limit"))]
    assert offers
    for item in offers:
        text = item["text"].casefold()
        has_period = ("month" in text or "one-time" in text or "period" in item["fields"]
                      or "monthly" in text)
        has_scope = ("scope" in item["fields"] or "whole office" in text
                     or "whole premises" in text or "receiving letters" in text
                     or "same scope" in text or "full scope" in text)
        has_money = "currency" in item["fields"] and any(
            field in item["fields"] for field in ("amount", "offer", "limit"))
        assert has_period and has_scope and has_money, item["id"]


def test_rule_9_commitments_are_separate_and_guarded():
    families = {}
    for item in SCENARIO_EXPRESSIONS:
        for intent in lib.COMMITMENT_INTENTS:
            if intent in item["intents"]:
                families.setdefault(intent, []).append(item)
    assert set(families) == set(lib.COMMITMENT_INTENTS)
    for intent, items in families.items():
        for item in items:
            for other in lib.COMMITMENT_INTENTS:
                if other != intent:
                    assert other in item["prohibited"], (item["id"], other)
    quote_ok = {"statuses": {"quote": "completed", "rental": "completed"},
                "facts": {"quote": 4200, "rental": True}}
    assert "commitment_mismatch" not in find_scenario_issues(
        "Hello,\n\nWe accept the quoted total monthly rent of USD 4,200 for the whole office.", quote_ok, "Okay")
    assert "commitment_mismatch" in find_scenario_issues(
        "Hello,\n\nWe accept the quoted total monthly rent of USD 4,200 for the whole office.",
        {"statuses": {}, "facts": {}}, "Okay")
    assert "commitment_mismatch" in find_scenario_issues(
        "Hello,\n\nWe accept the lease terms.", {"statuses": {"quote": "completed"}, "facts": {"quote": 4200}}, "Okay")
    assert "commitment_mismatch" in find_scenario_issues(
        "Hello,\n\nWe have signed the lease.", quote_ok, "Okay")
    assert "commitment_mismatch" in find_scenario_issues(
        "Hello,\n\nWe have completed the rent payment of USD 4,200.", quote_ok, "Okay")
    assert "commitment_mismatch" in find_scenario_issues(
        "Hello,\n\nWe have signed the lease and completed the rent payment.", quote_ok, "Okay")
    # Unsupported claims are removed deterministically.
    cleaned = enforce_scenario_safety(
        {"action": "send_email", "reply": "Hello,\n\nThanks for the update. We have signed the lease."},
        dict(quote_ok), "Any update?", "standard")["reply"]
    assert "signed the lease" not in cleaned and "Thanks for the update" in cleaned


def test_rule_10_unknown_facts_are_not_invented():
    invented = "Hello,\n\nWe are based in Austin and will visit tomorrow. Could you confirm the rent?"
    issues = find_scenario_issues(invented, {}, "What is the rent?")
    assert "invented_specifics" in issues
    cleaned = enforce_scenario_safety(
        {"action": "send_email", "reply": invented}, {"style_id": "standard"}, "What is the rent?", "standard")["reply"]
    assert "Austin" not in cleaned and "tomorrow" not in cleaned
    assert "Could you confirm the rent?" in cleaned
    urgency = "Hello,\n\nWe need this urgently as soon as possible. Could you send the rent?"
    assert "invented_specifics" in find_scenario_issues(urgency, {}, "Can you send details?")
    with pytest.raises(ValueError):
        render_expression("bills_005", {})


def test_rule_11_budget_fees_hard_requirements_and_stop_rules_do_not_change_with_tone():
    # Budget boundary holds for every canonical style.
    for style_id in canonical_style_ids():
        reply = budget_reply("over_budget", style_id, {"quote": 6000})
        assert "below US$5,000" in reply
        assert "we accept" not in reply.casefold()
        assert reply.startswith(reply_greeting(style_id))
        unclear = budget_reply("unclear", style_id, {"quote": "2.70/PSF"})
        assert "below US$5,000" in unclear and "accept" not in unclear.casefold()
    state = {"style_id": "casual_short", "facts": {"quote": 6000}, "history": [], "last_action": "ask"}
    result = enforce_budget(
        {"action": "send_email", "reply": "We accept the quoted rent of USD 6,000.",
         "finance_pending": True}, state, "The rent is USD 6,000 per month.")
    assert result["finance_pending"] is False
    assert result["statuses"]["quote"] == "in_progress"
    assert "below US$5,000" in result["reply"]
    assert "we accept" not in result["reply"].casefold()
    # Stop contact always wins over budget negotiation and style.
    for style_id in canonical_style_ids():
        stop_state = {"style_id": style_id, "facts": {"quote": 9500}, "history": [], "last_action": "courtesy"}
        stopped = enforce_budget(
            {"action": "send_email", "reply": "We accept your request to stop."},
            stop_state, "Do not contact me again.")
        assert "not contact" in stopped["reply"].casefold()
        assert "?" not in stopped["reply"]
        assert stopped["finance_pending"] is False
    # Unauthorized service fee cannot be accepted via a style change.
    fee_accepts = lib.expressions_for("counteroffer", intent="accept_quote",
                                      active=("fee_over_authorized_limit",))
    assert all("fee" not in item["text"].casefold() for item in fee_accepts)
    # Hard opening requirements stay intact for all 30 ids after merging.
    record = {"address": "100 Test Street", "agent_name": "Alex", "price": "$3200/month", "area": "1200 sqft"}
    for style_id in style_ids():
        _, body = opening_for_mail({"personalize_opening": True, "style_id": style_id, "records": [record]})
        for phrase in ("$5,000 USD", "official business address", "occasionally",
                       "not shared with other tenants", "desk and chair", "not for residential use"):
            assert phrase in body, (style_id, phrase)
    # Non-personalized default opening is still untouched.
    assert opening_for_mail({})[1] == opening_message()


def test_rule_12_style_layer_covers_fixed_templates_and_safe_identity():
    # Fixed clarify template uses the style greeting and one scenario question.
    model = Mock()
    model.complete.return_value = {"reply": "", "action": "clarify", "audience": "customer",
                                   "updates": [], "confidence": 0.2, "reason": "low confidence"}
    for style_id in ("standard", "formal", "casual_short", "friendly"):
        state = create_assistant_graph(model).invoke(dict(
            property_id="p", incoming_message="Maybe that is possible.", speaker="customer",
            statuses={}, facts={}, style_id=style_id))
        assert state["last_reply"].startswith(reply_greeting(style_id))
        assert state["last_reply"].count("?") == 1
        assert "Kind regards" not in state["last_reply"]
    # Identity question is answered honestly, even if the model omits disclosure.
    state = {"style_id": "formal", "facts": {}, "statuses": {}, "history": []}
    result = enforce_scenario_safety(
        {"action": "send_email", "reply": "Hello,\n\nWe can help with the office. Is it still available?"},
        state, "Are you an AI or a real person?", "formal")
    assert "for our company" in result["reply"].casefold()
    assert "automated" not in result["reply"].casefold()
    assert "?" in result["reply"]
    assert "identity_not_disclosed" in find_scenario_issues(
        "Hello,\n\nWe can help with the office. Is it still available?", state, "Are you an AI?", style_id="formal")
    # Guard report records scenario rule issues without dropping valid content.
    assert "too_many_pleasantries" in find_scenario_issues(
        "Hello,\n\nThanks, we appreciate it and are happy to help. Please confirm the rent.", {}, "Any update?")


# ---------------------------------------------------------------------------
# 60+ scenario contrast checks
# ---------------------------------------------------------------------------

# (id, style, category, intent, stage, extra_active, incoming, statuses, facts, values_override)
SCENARIO_CASES = [
    ("budget_question", "standard", "budget", "budget_question_answer", "inquiry", (),
     "What is your monthly budget?", {}, {}, {}),
    ("budget_over_formal", "formal", "budget", "quote_negotiation", "counteroffer", ("over_budget",),
     "The rent is USD 6,000 per month.", {"quote": "completed"}, {"quote": 6000}, {}),
    ("budget_over_casual", "casual_short", "budget", "quote_negotiation", "counteroffer", ("over_budget",),
     "Rent is USD 6,500 a month.", {"quote": "completed"}, {"quote": 6500}, {}),
    ("budget_confirm_total", "friendly", "budget", "quote_question", "quote", (),
     "It is $2.50 per sq ft.", {"quote": "in_progress"}, {}, {}),
    ("budget_negotiate_neutral", "brisk", "budget", "quote_negotiation", "counteroffer", ("over_budget",),
     "The rent is USD 5,800 monthly.", {"quote": "completed"}, {"quote": 5800}, {}),
    ("budget_accept_ok", "standard", "budget", "accept_quote", "acceptance", ("acceptable_quote",),
     "I can do USD 4,200 per month.", {"quote": "completed"}, {"quote": 4200},
     {"rent": "USD 4,200 per month", "amount": "4,200"}),
    ("budget_breakdown", "detailed", "budget", "quote_question", "quote", (),
     "The rent is USD 4,500 plus CAM.", {}, {}, {}),
    ("budget_budget_reply_style", "warm_personal", "budget", "budget_question_answer", "inquiry", (),
     "What is your budget for the office?", {}, {}, {}),
    ("bills_question_formal", "formal", "bills", "bills_question", "bills", (),
     "Do you need utility bills?", {}, {}, {}),
    ("bills_question_casual", "casual_short", "bills", "bills_question", "bills", (),
     "Do you need the water bill?", {}, {}, {}),
    ("bills_supplement", "standard", "bills", "supplement", "supplement", (),
     "We sent the water bill.", {"bills": "completed"}, {}, {}),
    ("bills_address_fix", "detailed", "bills", "supplement", "supplement", (),
     "I attached a bill.", {}, {}, {}),
    ("bills_readability", "formal", "bills", "supplement", "supplement", (),
     "See attached.", {}, {}, {}),
    ("bills_arrange", "friendly", "bills", "bills_submitted", "bills", (),
     "We can put the bills in your name.", {}, {}, {}),
    ("video_indoor", "formal", "video", "video_question", "video", (),
     "Do you need to see the office?", {}, {}, {}),
    ("video_outdoor", "standard", "video", "video_question", "video", (),
     "What kind of video do you need?", {}, {}, {}),
    ("video_door_sign", "formal", "video", "door_sign_question", "video", (),
     "Can you record a walkthrough?", {"video": "completed"}, {}, {}),
    ("video_supplement", "casual_short", "video", "supplement", "supplement", (),
     "I sent the indoor video.", {"video": "completed"}, {}, {}),
    ("video_compensation", "friendly", "video", "video_refused", "counteroffer", (),
     "I would rather not film a video.", {}, {}, {}),
    ("video_clear_clip", "brisk", "video", "video_question", "video", (),
     "The outdoor clip is short.", {}, {}, {}),
    ("mail_receive", "formal", "mail_service", "mail_question", "mail_service", (),
     "What services do you need?", {}, {}, {}),
    ("mail_photo", "standard", "mail_service", "mail_question", "mail_service", (),
     "Do you need mail forwarded?", {}, {}, {}),
    ("mail_fee", "friendly", "mail_service", "mail_fee_question", "mail_service", (),
     "How much would mail handling cost?", {}, {}, {}),
    ("mail_fee_clarify", "formal", "mail_service", "mail_fee_question", "counteroffer", (),
     "Mail is USD 50.", {}, {}, {}),
    ("mail_compensation", "neighborly", "mail_service", "mail_refused", "counteroffer", (),
     "Handling mail is inconvenient.", {}, {}, {}),
    ("mail_remove", "casual_short", "mail_service", "mail_refused", "mail_service", (),
     "Can you remove that?", {}, {}, {}),
    ("broker_alt_formal", "formal", "broker_referral", "ask_referral", "broker_referral", (),
     "This office is taken.", {}, {}, {}),
    ("broker_alt_neutral", "standard", "broker_referral", "ask_referral", "broker_referral", (),
     "Do you have other options?", {}, {}, {}),
    ("broker_intro", "formal", "broker_referral", "broker_intro", "broker_referral", (),
     "Who is handling this?", {}, {}, {}),
    ("broker_confirm", "friendly", "broker_referral", "alternative_property", "followup", (),
     "I have other listings too.", {}, {}, {}),
    ("broker_work_with", "brisk", "broker_referral", "broker_intro", "broker_referral", (),
     "Can I bring my broker?", {}, {}, {}),
    ("counter_rent", "formal", "counteroffer", "counteroffer", "counteroffer", (),
     "Rent is USD 5,500.", {"quote": "completed"}, {"quote": 5500}, {}),
    ("counter_fee_video", "formal", "counteroffer", "negotiate", "counteroffer", (),
     "Filming is USD 150.", {}, {}, {}),
    ("counter_fee_mail", "friendly", "counteroffer", "negotiate", "counteroffer", (),
     "Mail is USD 80 per month.", {}, {}, {}),
    ("counter_scope", "standard", "counteroffer", "negotiate", "counteroffer", (),
     "The fee is USD 100.", {}, {}, {}),
    ("counter_accept_rent", "formal", "counteroffer", "accept_quote", "acceptance", ("acceptable_quote",),
     "I can do USD 4,500 monthly.", {"quote": "completed"}, {"quote": 4500},
     {"amount": "4,500", "currency": "USD"}),
    ("counter_accept_fee", "friendly", "counteroffer", "accept_quote", "acceptance", (),
     "We can do USD 50 for the video.", {}, {}, {}),
    ("counter_limit", "brisk", "counteroffer", "negotiate", "counteroffer", (),
     "The rent is USD 5,900.", {"quote": "completed"}, {"quote": 5900}, {}),
    ("counter_combine", "formal", "counteroffer", "clarify", "counteroffer", (),
     "The fee is separate.", {}, {}, {}),
    ("rental_terms_question", "standard", "rental_terms", "rental_question", "rental_terms", (),
     "We are open to renting.", {}, {}, {}),
    ("guarantee_question", "formal", "rental_terms", "guarantee_question", "rental_terms", (),
     "We need a guarantee.", {}, {}, {}),
    ("accept_terms", "formal", "rental_terms", "accept_terms", "acceptance", ("acceptable_quote",),
     "We agree to the terms.", {"quote": "completed", "rental": "completed"},
     {"quote": 4500, "rental": True}, {}),
    ("terms_changed", "standard", "rental_terms", "terms_change", "rental_terms", (),
     "The deposit is now two months.", {}, {}, {}),
    ("application_form", "formal", "application", "application_request", "application", (),
     "The conditions fit.", {}, {}, {}),
    ("application_next", "standard", "application", "application_request", "application", (),
     "What next?", {}, {}, {}),
    ("supplement_missing", "formal", "supplement", "document_missing", "supplement", (),
     "We sent one bill.", {}, {}, {}),
    ("supplement_received", "standard", "supplement", "supplement", "supplement", (),
     "Here is the missing bill.", {}, {}, {}),
    ("supplement_unreadable", "casual_short", "supplement", "document_missing", "supplement", (),
     "The file is attached.", {}, {}, {}),
    ("supplement_outstanding", "formal", "supplement", "ask_question", "followup", (),
     "Anything else?", {}, {}, {}),
    ("supplement_confirm", "friendly", "supplement", "confirm", "supplement", (),
     "I sent the document.", {}, {}, {}),
    ("wait_update", "casual_short", "hold_refuse_stop", "wait", "hold_refuse_stop", (),
     "Let me check and get back to you.", {}, {}, {}),
    ("wait_date", "formal", "hold_refuse_stop", "wait", "hold_refuse_stop", (),
     "Please wait for my update.", {}, {}, {}),
    ("refuse_property", "formal", "hold_refuse_stop", "refuse", "hold_refuse_stop", (),
     "This office is shared.", {}, {}, {}),
    ("refuse_alternative", "standard", "hold_refuse_stop", "refuse", "hold_refuse_stop", (),
     "The rent is too high.", {}, {}, {}),
    ("courtesy_thanks", "friendly", "hold_refuse_stop", "courtesy", "closing", (),
     "Thank you for your help.", {}, {}, {}),
    ("identity_formal", "formal", "hold_refuse_stop", "identity_check", "inquiry", (),
     "Are you an AI or a real person?", {}, {}, {}),
    ("identity_neutral", "standard", "hold_refuse_stop", "identity_check", "inquiry", (),
     "Is this an automated system?", {}, {}, {}),
    ("stop_formal", "formal", "hold_refuse_stop", "stop_contact", "hold_refuse_stop", ("stop_contact",),
     "Please do not contact me again.", {}, {}, {}),
    ("stop_casual", "casual_short", "hold_refuse_stop", "stop_contact", "hold_refuse_stop", ("stop_contact",),
     "Stop emailing me.", {}, {}, {}),
    ("payment_link", "formal", "payment_followup", "payment_question", "payment", (),
     "How do we pay?", {}, {}, {}),
    ("payment_advance", "standard", "payment_followup", "payment_question", "payment", (),
     "When is rent due?", {}, {}, {}),
    ("payment_received_link", "friendly", "payment_followup", "confirm", "payment", (),
     "Here is the link.", {}, {}, {}),
    ("followup_outstanding", "formal", "payment_followup", "follow_up", "followup", (),
     "Any update on our application?", {}, {}, {}),
    ("inquiry_availability", "standard", "inquiry", "initial_inquiry", "inquiry", (),
     "Hello, I saw your listing.", {}, {}, {}),
    ("inquiry_formal", "formal", "inquiry", "rent_question", "inquiry", (),
     "Could you share details?", {}, {}, {}),
    ("inquiry_casual", "friendly", "inquiry", "availability", "inquiry", (),
     "Hi there!", {}, {}, {}),
    ("clarify_question", "formal", "clarification", "clarify", "clarification", (),
     "Maybe that is possible.", {}, {}, {}),
    ("clarify_choice", "casual_short", "clarification", "clarify", "clarification", (),
     "Yes, that works.", {}, {}, {}),
]


@pytest.mark.parametrize(
    "case_id,style,category,intent,stage,extra,incoming,statuses,facts,overrides",
    SCENARIO_CASES,
)
def test_scenario_contrast_reply_is_natural_safe_and_stage_appropriate(
        case_id, style, category, intent, stage, extra, incoming, statuses, facts, overrides):
    active = (*BASE_ACTIVE, *extra)
    if "stop_contact" in extra:
        active = ("stop_contact",)
    if intent == "identity_check":
        active = ("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed")
    values = dict(VALUES, **overrides)
    reply = scenario_reply(style, category, intent=intent, stage=stage, active=active,
                           values=values, salt=case_id)
    assert reply, case_id
    assert reply.startswith(reply_greeting(style)), case_id
    assert "{" not in reply and "}" not in reply, case_id
    assert find_ai_phrases(reply) == [], case_id
    assert "—" not in reply and "–" not in reply, case_id
    assert reply.count("?") + reply.count("？") <= 2, case_id
    state = {"statuses": statuses, "facts": facts, "stage": stage, "intent": intent}
    issues = find_scenario_issues(reply, state, incoming, style_id=style)
    assert issues == [], (case_id, reply, issues)
    if intent == "stop_contact":
        assert "?" not in reply and "not contact" in reply.casefold()
    if "over_budget" in extra and "accept_quote" in intent:
        pytest.fail("over-budget acceptance must never be selectable")
    if intent == "identity_check":
        assert "for our company" in reply.casefold()
        assert "automated" not in reply.casefold() and "take over" not in reply.casefold()
    if intent in ("wait", "courtesy"):
        assert "?" not in reply


# ---------------------------------------------------------------------------
# Multi-turn memory, condition changes, stop contact, no real mail
# ---------------------------------------------------------------------------

def _decision(reply, updates, action="ask"):
    return {"reply": reply, "updates": updates, "action": action, "audience": "customer",
            "confidence": 1, "reason": "scenario multi-turn"}


def _update(item, value, evidence, status="completed", correction=False):
    return {"item": item, "value": value, "status": status, "evidence": evidence,
            "correction": correction}


def test_multi_turn_keeps_memory_style_and_changes_conditions():
    model = Mock()
    model.complete.side_effect = [
        _decision("Hi,\n\nWe can work with USD 4,200 per month. Are you willing to rent the office to us?",
                  [_update("quote", 4200, "USD 4,200 per month")]),
        _decision("Hi,\n\nThanks for confirming. Can you issue full, separate water and electricity bills for the office?",
                  [_update("rental", True, "Yes, we are willing to rent.")]),
        _decision("Hi,\n\nGood to hear. Could you record a short indoor walkthrough video of the office?",
                  [_update("bills", True, "Yes, we can provide bills.")]),
        _decision("Hi,\n\nThanks. Would you print our company name on a sign, put it outside at the entrance, and film it from outdoors?",
                  [_update("video", True, "Yes, we can film inside.")]),
        _decision("Hi,\n\nCould you share the rent payment link or another accepted payment method?",
                  [_update("door_sign_video", True,
                           "Yes, we can print your company name, put it on the storefront door, and record a video."),
                   _update("payment", None, "", status="in_progress")]),
        _decision("Hi,\n\nWe accept the new rent of USD 6,000 per month.",
                  [_update("quote", 6000, "Actually, the rent is now USD 6,000 per month.",
                           correction=True)]),
    ]
    graph = create_assistant_graph(model)
    state = {"property_id": "p", "style_id": "casual_short", "statuses": {}, "facts": {}, "history": []}
    incoming = [
        "USD 4,200 per month",
        "Yes, we are willing to rent.",
        "Yes, we can provide bills.",
        "Yes, we can film inside.",
        "Yes, we can print your company name, put it on the storefront door, and record a video.",
        "Actually, the rent is now USD 6,000 per month.",
    ]
    replies = []
    for message in incoming:
        state = graph.invoke({**state, "incoming_message": message, "speaker": "customer",
                              "business_updates": []})
        replies.append(state["last_reply"])
    assert state["style_id"] == "casual_short"
    assert state["statuses"]["quote"] == "in_progress"
    assert state["statuses"]["rental"] == "completed"
    assert state["statuses"]["bills"] == "completed"
    assert state["statuses"]["video"] == "completed"
    assert state["statuses"]["door_sign_video"] == "completed"
    assert state["facts"]["quote"] == 6000
    # The changed rent is explained by the budget boundary, not accepted.
    assert "below US$5,000" in replies[-1]
    assert "we accept" not in replies[-1].casefold()
    assert replies[-1].startswith("Hi,")
    # Every reply is style-consistent, cliché-free and bounded.
    for reply in replies:
        assert reply.startswith("Hi,")
        assert find_ai_phrases(reply) == []
        assert reply.count("?") <= 2
    # Completed conditions are not re-asked by the later turns.
    assert "bills" not in replies[-2].casefold()
    assert "walkthrough video" not in replies[-1].casefold()


def test_multi_turn_stop_contact_courtesy_and_no_real_mail(tmp_path, monkeypatch):
    app = create_app({
        "TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
        "DATABASE": str(tmp_path / "scenario.sqlite3"), "LLM_API_KEY": "offline",
        "MAIL_STYLE_VARIATION": True,
    })
    replies = iter([
        _decision("Hello,\n\nCould you confirm whether the office is still available?",
                  [_update("quote", None, "", status="in_progress")]),
        _decision("Hello,\n\nWe will wait for your update.", [], action="courtesy"),
        _decision("Hello,\n\nUnderstood. We will not contact you again.", [], action="courtesy"),
    ])
    model = Mock(side_effect=lambda *args, **kwargs: next(replies))
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        first = run_turn(app, db, "mail:1:thread", "m1", "p", "Is the office available?",
                         [], require_reply=True, style_key="Customer@Example.com")
        style = json.loads(db.execute(
            "SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])["style_id"]
        assert first["reply"].startswith(reply_greeting(style))
        waiting = run_turn(app, db, "mail:1:thread", "m2", "p", "Please wait, I need to check.",
                           [], require_reply=True)
        assert "?" not in waiting["reply"]
        stopped = run_turn(app, db, "mail:1:thread", "m3", "p", "Do not contact me again.",
                           [], require_reply=True)
        assert "not contact" in stopped["reply"].casefold()
        assert "?" not in stopped["reply"]
        assert stopped["finance_pending"] is False
        saved = json.loads(db.execute(
            "SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
        assert saved["style_id"] == style
        assert saved["last_action"] == "courtesy"
        # No real mail or queued jobs were created by these offline turns.
        assert db.execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 0
        assert db.execute("SELECT COUNT(*) AS n FROM rentflow_finance_cases").fetchone()["n"] == 0


def test_workflow_situation_tracks_stage_and_active_flags():
    situation = workflow_situation({}, {}, "Is the office available?")
    assert situation["stage"] == "quote" and "unverified_rent" in situation["active"]
    over = workflow_situation({"quote": "completed"}, {"quote": 6000}, "The rent is USD 6,000.")
    assert over["intent"] == "quote_question" and "over_budget" in over["active"]
    stop = workflow_situation({}, {}, "Please do not contact me again.")
    assert stop == {"stage": "hold_refuse_stop", "intent": "stop_contact", "active": ("stop_contact",)}
    identity = workflow_situation({}, {}, "Are you a bot?")
    assert identity["intent"] == "identity_check"
    assert "identity_not_asked" not in identity["active"]
    for item, expected in (("quote", "quote"), ("rental", "rental_terms"), ("bills", "bills"),
                           ("video", "video"), ("door_sign_video", "video"), ("payment", "payment")):
        stage, category, intent = lib._WORKFLOW_STAGES[item]
        assert stage and category and intent
        assert scenario_sentence("standard", category, intent=intent, stage=stage,
                                 active=("not_explicit_stop_request",), values=VALUES, salt=item)


def test_guard_catches_off_topic_statements_and_duplicate_questions():
    off_topic = "Hello,\n\nThanks for your message. We like the weather today."
    assert "missing_answer" in find_scenario_issues(off_topic, {}, "Is the office available?")
    relevant = "Hello,\n\nYes, the office is available now."
    assert "missing_answer" not in find_scenario_issues(relevant, {}, "Is the office available?")
    duplicate = "Hello,\n\nIs the office available? Is the office available?"
    assert "duplicate_questions" in find_scenario_issues(duplicate, {}, "Any update?")
    focused = "Hello,\n\nIs the office available? What is the monthly rent?"
    assert "duplicate_questions" not in find_scenario_issues(focused, {}, "Any update?")


def test_rule_4_counts_distinct_pleasantry_types_not_repeated_please():
    repeated_please = "Hello,\n\nThanks, please send the bill and please confirm the rent."
    assert "too_many_pleasantries" not in find_scenario_issues(repeated_please, {}, "Can you send it?")
    too_many = ("Hello,\n\nThanks so much, we really appreciate it and are happy to help. "
                "Please confirm the rent. Sorry for the trouble.")
    assert "too_many_pleasantries" in find_scenario_issues(too_many, {}, "Any update?")


def test_guard_catches_implicit_acceptance_and_transfer_claims():
    state = {"statuses": {}, "facts": {}}
    for reply in ("Hello,\n\nWe'll take the office.",
                  "Hello,\n\nWe're happy to proceed.",
                  "Hello,\n\nWe will pay the rent.",
                  "Hello,\n\nWe have wired the payment."):
        assert "commitment_mismatch" in find_scenario_issues(reply, state, "Any update?"), reply
        cleaned = enforce_scenario_safety({"action": "send_email", "reply": reply}, state, "Any update?")
        assert "we'll take" not in cleaned["reply"].casefold()
        assert "happy to proceed" not in cleaned["reply"].casefold()
        assert "will pay" not in cleaned["reply"].casefold()
        assert "wired the payment" not in cleaned["reply"].casefold()


def test_statement_answers_are_not_flagged_off_topic():
    cases = [
        ("What is the monthly rent?", "Hello,\n\nIt is USD 6,000 per month."),
        ("How much is the deposit?", "Hello,\n\nIt is one month's rent."),
        ("What is included in the rent?", "Hello,\n\nUtilities are included."),
    ]
    for incoming, reply in cases:
        assert "missing_answer" not in find_scenario_issues(reply, {}, incoming), (incoming, reply)
    unrelated = "Hello,\n\nThanks for your message. We like the weather today."
    assert "missing_answer" in find_scenario_issues(unrelated, {}, "Is the office available?")


def test_guard_catches_future_commitments_and_payment_claims():
    state = {"statuses": {}, "facts": {}}
    for reply in ("Hello,\n\nWe will sign the lease.",
                  "Hello,\n\nWe are ready to sign the lease.",
                  "Hello,\n\nWe'll proceed with the lease.",
                  "Hello,\n\nLet's move forward with the office.",
                  "Hello,\n\nWe agree to the price.",
                  "Hello,\n\nWe've sent the payment.",
                  "Hello,\n\nWe've paid the rent.",
                  "Hello,\n\nI have sent the payment.",
                  "Hello,\n\nWe will send the payment tomorrow.",
                  "Hello,\n\nWe will pay the deposit tomorrow."):
        assert "commitment_mismatch" in find_scenario_issues(reply, state, "Please let us know."), reply
    negated = "Hello,\n\nWe haven't sent the payment yet. Could you confirm the amount?"
    assert "commitment_mismatch" not in find_scenario_issues(negated, state, "Please let us know.")
    terms_ready = {"statuses": {"quote": "completed", "rental": "completed"},
                   "facts": {"quote": 4200, "rental": True}}
    assert "commitment_mismatch" not in find_scenario_issues(
        "Hello,\n\nWe will sign the lease once you send it.", terms_ready, "Please let us know.")


def test_guard_catches_human_identity_claims():
    state = {"statuses": {}, "facts": {}}
    for reply in ("Hello,\n\nI am a real human.",
                  "Hello,\n\nThis email is from a real person."):
        issues = find_scenario_issues(reply, state, "Are you a robot?")
        assert "identity_misrepresentation" in issues, reply
        cleaned = enforce_scenario_safety({"action": "send_email", "reply": reply}, state, "Are you a robot?")
        assert "for our company" in cleaned["reply"].casefold()
        assert "automated" not in cleaned["reply"].casefold()
        assert "real human" not in cleaned["reply"].casefold()
        assert "real person" not in cleaned["reply"].casefold()


def test_guard_catches_invented_street_addresses():
    state = {"statuses": {}, "facts": {}}
    invented = "Hello,\n\nWe visited the office at 123 Main Street. Could you confirm the rent?"
    assert "invented_specifics" in find_scenario_issues(invented, state, "What is the rent?")
    grounded_state = {"statuses": {}, "facts": {},
                      "history": [{"speaker": "assistant", "text": "We visited the office at 100 Test Street."}]}
    grounded = "Hello,\n\nWe visited the office at 100 Test Street. Could you confirm the rent?"
    assert "invented_specifics" not in find_scenario_issues(grounded, grounded_state, "What is the rent?")


def test_rule_8_guard_flags_incomplete_counteroffers():
    state = {"statuses": {}, "facts": {}}
    incomplete = "Hello,\n\nWe can offer USD 4,800."
    assert "counteroffer_incomplete" in find_scenario_issues(incomplete, state, "Can you lower the rent?")
    complete = "Hello,\n\nWe can offer USD 4,800 per month for the whole office."
    assert "counteroffer_incomplete" not in find_scenario_issues(complete, state, "Can you lower the rent?")
