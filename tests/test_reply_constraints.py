"""Offline model decisions; every network connection is forbidden."""

import socket
from unittest.mock import Mock

import pytest

from email_system.rentflow_agent.assistant import create_assistant_graph
from email_system.rentflow_agent.service import _require_customer_reply
from email_system.rentflow_agent.reply_rules import clean_customer_reply


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Network access forbidden in simulated email tests")
    monkeypatch.setattr(socket.socket, "connect", denied)


def response(reply, updates=None, action="ask"):
    return dict(reply=reply, updates=updates or [], action=action, audience="customer",
                confidence=1, reason="simulation")


def test_english_prompt_and_signoff_cleanup():
    model = Mock()
    model.complete.return_value = response("Hello,\n\nCould you confirm the floor area?\n\nBest regards,")
    state = create_assistant_graph(model).invoke(dict(
        property_id="simulation", incoming_message="What else do you need?", speaker="customer"))
    assert state["last_reply"].endswith("floor area?")
    prompt = model.complete.call_args.args[0][0]["content"]
    assert "客户回复统一使用" in prompt
    assert "先回答本轮问题" in prompt
    assert "以 Kind regards, 结束" not in prompt


def test_quote_policy_and_item_alias_remain_compatible():
    model = Mock()
    model.complete.return_value = response("Hello,\n\nThe rent works for us.\n\nKind regards,", [{
        "item": "quote status", "status": "completed", "value": 9500,
        "evidence": "$9500 per month", "correction": False}])
    state = create_assistant_graph(model).invoke(dict(
        property_id="simulation", incoming_message="$9500 per month", speaker="customer"))
    assert state["statuses"]["quote"] == "in_progress"
    assert "rent works for us" not in state["last_reply"]
    assert state["facts"]["quote"] == 9500
    assert "property_approval" not in state["statuses"]
    assert "regards" not in state["last_reply"].lower()


def test_first_question_allows_null_evidence_but_completion_still_requires_evidence():
    model = Mock()
    update = dict(item="bills", status="in_progress", value=None, evidence=None, correction=False)
    model.complete.return_value = response("Hello,\n\nCan you provide the bills?", [update])
    graph = create_assistant_graph(model)
    state = graph.invoke(dict(property_id="simulation", incoming_message="What do you need?", speaker="customer"))
    assert state["statuses"]["bills"] == "in_progress"
    model.complete.return_value = response("Hello,\n\nConfirmed.", [dict(update, status="completed", value=True)])
    state = graph.invoke(dict(property_id="simulation", incoming_message="What do you need?", speaker="customer"))
    assert state["statuses"].get("bills") != "completed"


def test_supplementary_reply_uses_same_rules():
    model = Mock()
    model.complete.return_value = {"reply": "Hello,\n\nThank you for the update.\n\nSincerely,"}
    state = {"facts": {}, "history": []}
    result = _require_customer_reply(model, {"action": "none"}, state, "谢谢", [])
    assert result["reply"] == "Hello,\n\nThank you for the update."
    assert "Always respond in English" in model.complete.call_args.args[0][0]["content"]
    assert state["last_reply"] == result["reply"]


def test_signoff_cleanup_preserves_body():
    assert clean_customer_reply("Hello,\n\nWe regard this as suitable.") == "Hello,\n\nWe regard this as suitable."
    assert clean_customer_reply("Hello,\n\nThanks.\n\n此致\n敬礼") == "Hello,\n\nThanks."


def test_human_preference_can_receive_one_conditional_rental_question():
    model = Mock()
    model.complete.return_value = response(
        "Hello,\n\nUnderstood. If you’re open to continuing by email, is the office space still available?")
    state = create_assistant_graph(model).invoke(dict(
        property_id="simulation", speaker="customer",
        incoming_message="We do not negotiate with AI bots. Please have a human contact me."))
    assert state["last_action"] == "ask"
    assert "still available?" in state["last_reply"]
    assert not state["handoff"]
    assert all(value == "pending" for value in state["statuses"].values())


def test_explicit_stop_gets_no_business_question():
    model = Mock()
    model.complete.return_value = response("Hello,\n\nUnderstood. We will stop contacting you.", action="courtesy")
    state = create_assistant_graph(model).invoke(dict(
        property_id="simulation", speaker="customer", incoming_message="Do not contact me again. Unsubscribe."))
    assert state["last_action"] == "courtesy"
    assert "?" not in state["last_reply"]
    assert all(value == "pending" for value in state["statuses"].values())
