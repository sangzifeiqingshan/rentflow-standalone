"""Outgoing style variety: wording only, business rules and states unchanged."""

import json
import socket
from unittest.mock import Mock

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rentflow_agent.service import opening_for_mail, opening_message, run_turn
from email_system.rentflow_agent.styles import (
    DEFAULT_STYLE, STYLES, assigned_style, get_style, reply_greeting, style_for_key, style_ids, style_rule,
)
from email_system.rentflow_agent.workflow_prompt import WORKFLOW_VERSION


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Real mail and network forbidden")

    monkeypatch.setattr(socket.socket, "connect", blocked)


@pytest.fixture()
def app(tmp_path):
    return create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                       "DATABASE": str(tmp_path / "styles.sqlite3"), "LLM_API_KEY": "offline"})


def decision(reply="Hello,\n\nIs the office still available?\n"):
    return {"reply": reply, "updates": [], "action": "ask", "audience": "customer",
            "confidence": 1, "reason": "style simulation"}


def test_style_catalog_is_complete_and_unique():
    ids = style_ids()
    assert len(ids) == len(STYLES) == 30
    assert DEFAULT_STYLE in ids
    assert len(set(ids)) == len(ids)
    for style in STYLES:
        assert style["reply"].strip() and style["closing"].strip()
        assert "{name}" in style["greeting"] and style["greeting_plain"].strip()
        interjections = style["interjections"]
        assert isinstance(interjections, tuple) and len(interjections) >= 2
        assert all(item.strip() for item in interjections)
        assert len(set(interjections)) == len(interjections)


def test_unknown_and_missing_style_falls_back_to_default():
    assert get_style(None)["id"] == DEFAULT_STYLE
    assert get_style("no-such-style")["id"] == DEFAULT_STYLE


def test_style_for_key_is_stable_and_spreads_across_styles():
    assert style_for_key("") == style_for_key(None) == DEFAULT_STYLE
    assert style_for_key("Office@Example.com ") == style_for_key("office@example.com")
    sample = {style_for_key(f"customer{index}@example.com") for index in range(60)}
    assert len(sample) >= 5
    assert sample <= set(style_ids())


def test_style_variation_switch_forces_standard():
    assert assigned_style("customer@example.com") in style_ids()
    assert assigned_style("customer@example.com", {"MAIL_STYLE_VARIATION": False}) == DEFAULT_STYLE
    assert style_rule(DEFAULT_STYLE).count("本轮邮件风格") == 1


def test_prompt_carries_style_and_business_rules():
    from email_system.rentflow_agent.workflow_prompt import messages_for_turn

    prompt = messages_for_turn([], {}, {}, "customer", "Is it available?", "formal")
    system = prompt[0]["content"]
    assert get_style("formal")["reply"] in system
    assert "客户邮件表达约束" in system
    assert "本轮邮件风格" in system
    assert "客户回复统一使用" in system
    assert "以 Kind regards, 结束" not in system
    assert WORKFLOW_VERSION in prompt[1]["content"]


def test_run_turn_keeps_one_style_per_conversation(app, monkeypatch):
    model = Mock(return_value=decision())
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        run_turn(app, db, "mail:1:thread", "message-1", "p", "Is it available?", [],
                 require_reply=True, style_key="Customer@Example.com")
        first = json.loads(db.execute(
            "SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
        # A later turn without a style key must reuse the stored style.
        run_turn(app, db, "mail:1:thread", "message-2", "p", "Any update?", [], require_reply=True)
        second = json.loads(db.execute(
            "SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
    assert first["style_id"] == style_for_key("customer@example.com")
    assert second["style_id"] == first["style_id"]
    assert first["style_id"] in style_ids()


def test_run_turn_honors_disabled_style_variation(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "styles-off.sqlite3"), "LLM_API_KEY": "offline",
                      "MAIL_STYLE_VARIATION": False})
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete",
                        Mock(return_value=decision()))
    with app.context():
        db = get_db()
        run_turn(app, db, "mail:1:thread", "message-1", "p", "Is it available?", [],
                 require_reply=True, style_key="customer@example.com")
        saved = json.loads(db.execute(
            "SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1").fetchone()["state_json"])
    assert saved["style_id"] == DEFAULT_STYLE


def test_run_turn_records_the_guard_report_and_trims_the_reply(app, monkeypatch):
    model = Mock(return_value=decision(
        reply="Hello,\n\nThanks for reaching out. Is the office still available?"))
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        result = run_turn(app, db, "mail:1:thread", "message-1", "p", "Is it available?", [],
                          require_reply=True, style_key="customer@example.com")
    assert result["ai_style"]["hits"] == ["thanks for reaching out"]
    assert result["ai_style"]["rewritten"] is False
    assert result["ai_style"]["stripped"] == ["Thanks for reaching out."]
    greeting = reply_greeting(style_for_key("customer@example.com"))
    assert result["reply"] == greeting + "\n\nIs the office still available?"


def test_clean_reply_records_an_empty_guard_report(app, monkeypatch):
    model = Mock(return_value=decision())
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        result = run_turn(app, db, "mail:1:thread", "message-1", "p", "Is it available?", [],
                          require_reply=True, style_key="customer@example.com")
    assert result["ai_style"]["enabled"] is True
    assert result["ai_style"]["hits"] == [] and result["ai_style"]["issues"] == []
    assert result["ai_style"]["rewritten"] is False


def test_run_turn_honors_disabled_guard(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "guard-off.sqlite3"), "LLM_API_KEY": "offline",
                      "MAIL_AI_STYLE_GUARD": False})
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete",
                        Mock(return_value=decision(
                            reply="Hello,\n\nThanks for reaching out. Is the office still available?")))
    with app.context():
        db = get_db()
        result = run_turn(app, db, "mail:1:thread", "message-1", "p", "Is it available?", [],
                          require_reply=True, style_key="customer@example.com")
    assert "ai_style" not in result
    assert "Thanks for reaching out" in result["reply"]


OPENING_RECORD = {"address": "100 Test Street", "agent_name": "Alex",
                  "price": "$3200/month", "area": "1200 sqft"}


def test_standard_opening_is_unchanged_for_default_recipients():
    assert opening_message() == opening_for_mail({})[1]
    subject, body = opening_for_mail({"personalize_opening": True, "style_id": DEFAULT_STYLE,
                                      "records": [OPENING_RECORD]})
    assert subject == "Rental inquiry: 100 Test Street"
    assert body.startswith("Hello Alex,") and body.endswith("Thanks!")
    assert "$5,000 USD" in body
    # Recipient-based styles stay deterministic and always resolve to a known style.
    other = {"personalize_opening": True, "email": "agent@example.com", "records": [OPENING_RECORD]}
    assert opening_for_mail(other)[1] == opening_for_mail(dict(other))[1]
    assert assigned_style(other["email"]) in style_ids()


@pytest.mark.parametrize("style", [style["id"] for style in STYLES])
def test_every_opening_style_keeps_requirements_and_variables(style):
    snapshot = {"personalize_opening": True, "style_id": style, "email": "agent@example.com",
                "records": [OPENING_RECORD]}
    subject, body = opening_for_mail(snapshot)
    assert "100 Test Street" in subject
    assert "$5,000 USD" in body
    assert "official business address" in body
    assert "not shared with other tenants" in body
    assert "desk and chair" in body
    assert "not for residential use" in body
    assert "Alex" in body and "$3200" in body and "1200 sqft" in body
    assert get_style(style)["lead"] in body
    assert body.startswith(get_style(style)["greeting"].split("{name}")[0].strip())
    assert body.endswith(get_style(style)["closing"])
    assert "Kind regards" not in body


def test_reply_greeting_is_style_specific():
    from email_system.rentflow_agent.prompt_guard import find_ai_phrases
    from email_system.rentflow_agent.styles import reply_greeting

    assert reply_greeting("casual_short") == "Hi,"
    assert reply_greeting("friendly") == "Hi there,"
    assert reply_greeting("concise") == "Hi,"
    assert reply_greeting("direct_question") == "Hi,"
    assert reply_greeting("formal") == "Dear Sir or Madam,"
    assert reply_greeting("plain_spoken") == "Hey,"
    assert reply_greeting("playful_light") == "Hey there,"
    assert reply_greeting("team_voice") == "Hello there,"
    assert reply_greeting("warm_personal") == "Hi there,"
    assert reply_greeting(None) == "Hello,"
    assert reply_greeting("no-such-style") == "Hello,"
    assert "问候语用 Hi," in style_rule("casual_short")
    greetings = {reply_greeting(style["id"]) for style in STYLES}
    assert {"Hello,", "Hi,", "Hi there,", "Hey,", "Hey there,", "Hello there,"} <= greetings
    assert len(greetings) >= 6
    for greeting in greetings:
        assert greeting.endswith(",") and find_ai_phrases(greeting) == []
    for style in STYLES:
        assert reply_greeting(style["id"]) in style_rule(style["id"])


def test_every_style_has_its_own_human_interjections():
    from email_system.rentflow_agent.prompt_guard import find_ai_phrases
    from email_system.rentflow_agent.styles import canonical_style_ids, style_interjections

    all_items = []
    for style in STYLES:
        items = style_interjections(style["id"])
        assert items == get_style(style["id"])["interjections"]
        assert len(items) >= 2
        for item in items:
            assert find_ai_phrases(item) == [], (style["id"], item)
            assert item in style_rule(style["id"])
            assert "语气词" in style_rule(style["id"])
        all_items.extend(items)
    canonical_items = []
    for style_id in canonical_style_ids():
        canonical_items.extend(style_interjections(style_id))
    assert len(set(canonical_items)) >= 40
    assert len(set(all_items)) >= 40
    assert style_interjections("no-such-style") == get_style(DEFAULT_STYLE)["interjections"]


def test_every_style_words_requirements_its_own_way():
    from email_system.rentflow_agent.nodes.price import REQUIREMENT_PARAGRAPHS, opening_requirements
    from email_system.rentflow_agent.styles import canonical_style_ids, canonical_style_id

    paragraphs = {style["id"]: opening_requirements(style["id"]) for style in STYLES}
    assert set(paragraphs) == set(style_ids())
    canonical = canonical_style_ids()
    assert len(set(paragraphs.values())) == len(canonical) == 22
    for style_id, paragraph in paragraphs.items():
        assert paragraph == paragraphs[canonical_style_id(style_id)]
    assert opening_requirements() == REQUIREMENT_PARAGRAPHS[DEFAULT_STYLE]
    assert opening_requirements("no-such-style") == REQUIREMENT_PARAGRAPHS[DEFAULT_STYLE]
    for phrase in ("$5,000 USD", "official business address", "occasionally",
                   "not shared with other tenants", "desk and chair", "not for residential use"):
        for style_id, paragraph in paragraphs.items():
            assert phrase in paragraph, (style_id, phrase)


def test_every_style_has_its_own_lead_line():
    from email_system.rentflow_agent.prompt_guard import find_ai_phrases
    from email_system.rentflow_agent.styles import canonical_style_ids

    leads = {style["id"]: get_style(style["id"])["lead"] for style in STYLES}
    assert all(lead.strip() for lead in leads.values())
    assert len({leads[style_id] for style_id in canonical_style_ids()}) == len(canonical_style_ids())
    for style_id, lead in leads.items():
        assert find_ai_phrases(lead) == [], style_id


def test_style_variant_is_deterministic_and_falls_back():
    from email_system.rentflow_agent.styles import style_variant

    variants = ("a", "b", "c")
    assert style_variant("standard", variants, "x") == style_variant("standard", variants, "x")
    assert style_variant("standard", variants) in variants
    assert style_variant("no-such-style", variants) == style_variant(None, variants)
    assert style_variant("standard", ("only",), "x") == "only"
    assert style_variant("standard", ()) == ""


def test_canned_clarify_reply_uses_the_style_greeting():
    from email_system.rentflow_agent.assistant import create_assistant_graph

    model = Mock()
    model.complete.return_value = {"reply": "", "action": "clarify", "audience": "customer",
                                   "updates": [], "confidence": 0.2, "reason": "low confidence"}
    state = create_assistant_graph(model).invoke(dict(
        property_id="p", incoming_message="Maybe later.", speaker="customer", statuses={}, facts={},
        style_id="casual_short"))
    assert state["last_reply"].startswith("Hi,")
    assert "Kind regards" not in state["last_reply"]
    assert state["last_reply"].count("?") == 1


def test_door_sign_variants_keep_required_phrases_and_one_question():
    from email_system.rentflow_agent.assistant import DOOR_SIGN_QUESTIONS

    assert len(set(DOOR_SIGN_QUESTIONS)) == len(DOOR_SIGN_QUESTIONS)
    for question in DOOR_SIGN_QUESTIONS:
        assert "print our company name" in question
        assert "storefront door" in question
        assert "record a short video" in question
        assert question.count("?") == 1


def test_opening_subject_varies_by_style_and_keeps_the_address():
    from email_system.rentflow_agent.prompt_guard import find_ai_phrases

    subjects = {style: opening_for_mail({"personalize_opening": True, "style_id": style,
                                         "records": [OPENING_RECORD]})[0] for style in style_ids()}
    assert len(set(subjects.values())) >= 4
    for subject in subjects.values():
        assert "100 Test Street" in subject
        assert "\n" not in subject and "\r" not in subject
        assert find_ai_phrases(subject) == []
    # The default style keeps the canonical subject; only the other styles vary.
    assert subjects[DEFAULT_STYLE] == "Rental inquiry: 100 Test Street"
    assert opening_for_mail({"records": [OPENING_RECORD]})[0] == "Rental inquiry: 100 Test Street"


def test_personalized_opening_asks_vary_by_style():
    record = {"address": "100 Test Street", "agent_name": "Alex", "price": "$3200/month",
              "area": "1200 sqft"}
    asks = {}
    for style in style_ids():
        body = opening_for_mail({"personalize_opening": True, "style_id": style,
                                 "records": [record]})[1]
        asks[style] = body.split("\n\n")[-2]
    assert len(set(asks.values())) >= 4
    for text in asks.values():
        assert "$3200" in text and "1200 sqft" in text and "what the rent includes" in text
