"""Offline tests for the AI-style guard; every network connection is forbidden."""

import socket
from unittest.mock import Mock

import pytest

from email_system.rentflow_agent.prompt_guard import (
    AI_BOILERPLATE_PHRASES,
    audit,
    find_ai_phrases,
    guard_enabled,
    guard_reply,
    strip_boilerplate_sentences,
)
from email_system.rentflow_agent.reply_rules import CUSTOMER_WRITING_RULES

BOILERPLATE = (
    "Hello,\n\nI hope this email finds you well. I wanted to reach out regarding the office. "
    "Moreover, please do not hesitate to let us know if you need anything."
)
CLEAN = "Hello,\n\nThanks, we can cover the bills in our company name. Would a short video work too?"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Network access forbidden in simulated email tests")
    monkeypatch.setattr(socket.socket, "connect", denied)


def test_find_ai_phrases_flags_boilerplate():
    hits = find_ai_phrases(BOILERPLATE)
    assert "i hope this email finds you well" in hits
    assert "i wanted to reach out" in hits
    assert "please do not hesitate to" in hits


def test_find_ai_phrases_ignores_plain_text():
    assert find_ai_phrases(CLEAN) == []
    assert find_ai_phrases("We can ensure the sign is included.") == []


def test_strip_removes_pure_filler_but_keeps_content():
    text = (
        "Hello,\n\n"
        "Thanks for the update. I hope this helps.\n\n"
        "Is the space still available? We can pay $5,000 per month."
    )
    cleaned, removed = strip_boilerplate_sentences(text)
    assert "I hope this helps." in removed
    assert "Is the space still available?" in cleaned
    assert "$5,000 per month" in cleaned
    assert "Thanks for the update." in cleaned


def test_strip_keeps_sentence_with_business_residual():
    text = "Hello,\n\nPlease do not hesitate to ask if the rent works for you."
    cleaned, removed = strip_boilerplate_sentences(text)
    assert removed == []
    assert "if the rent works for you" in cleaned


def test_strip_drops_dangling_connector_fragments():
    text = ("Hello,\n\nThanks for reaching out about the office. We can pay $3200 per month. "
            "I'd be happy to help with the rent question. Is the space still available?")
    cleaned, removed = strip_boilerplate_sentences(text)
    assert "Thanks for reaching out about the office." in cleaned
    assert "I'd be happy to help with the rent question." in cleaned
    assert "About the office." not in cleaned and "Help with the rent question." not in cleaned
    assert "We can pay $3200 per month." in cleaned
    assert "Is the space still available?" in cleaned


def test_strip_keeps_a_connector_fragment_that_carries_a_number():
    cleaned, removed = strip_boilerplate_sentences(
        "Hello,\n\nThanks for reaching out about the 4271 sqft space.")
    assert removed == []
    assert "Thanks for reaching out about the 4271 sqft space." in cleaned
    cleaned, removed = strip_boilerplate_sentences("Hello,\n\nAbout the video, we can wait.")
    assert removed == [] and "About the video" in cleaned


def test_strip_keeps_greeting_comma():
    cleaned, removed = strip_boilerplate_sentences("Hello,\n\nI hope this helps.")
    assert cleaned.strip() == "Hello,"
    assert removed


def test_strip_does_not_leave_orphan_chinese_punctuation():
    cleaned, removed = strip_boilerplate_sentences("你好。\n\n期待您的回复。")
    assert cleaned.strip() == "你好。"
    assert removed
    cleaned, removed = strip_boilerplate_sentences("你好。\n\n如有任何问题欢迎随时联系。")
    assert cleaned.strip() == "你好。"
    assert removed


def test_strip_keeps_chinese_sentence_with_content():
    text = "你好。\n\n期待您的回复，关于租金每月 $3200 是否可以接受？"
    cleaned, removed = strip_boilerplate_sentences(text)
    assert removed == []
    assert "$3200" in cleaned


def test_audit_reports_signals():
    report = audit(BOILERPLATE)
    assert report["hits"]
    assert report["sentences"] >= 3
    assert report["questions"] == 0
    assert audit(CLEAN)["hits"] == []
    assert audit(CLEAN)["questions"] == 1


def test_guard_reply_leaves_clean_text_untouched():
    model = Mock()
    reply, report = guard_reply(model, CLEAN, "Is it available?", {"style_id": "standard"})
    assert reply == CLEAN
    assert report["hits"] == []
    assert report["rewritten"] is False
    assert not model.complete.called


def test_guard_reply_rewrites_when_model_returns_clean_text():
    model = Mock()
    draft = "Hello,\n\nI hope this helps. Could you confirm the monthly rent?"
    model.complete.return_value = {"reply": "Hello,\n\nCould you confirm the monthly rent?"}
    reply, report = guard_reply(model, draft, "Any update?", {})
    assert reply == model.complete.return_value["reply"]
    assert report["rewritten"] is True


def test_guard_reply_falls_back_to_strip_when_rewrite_fails():
    model = Mock()
    model.complete.side_effect = RuntimeError("model down")
    reply, report = guard_reply(model, BOILERPLATE, "Any update?", {"style_id": "standard"})
    assert report["rewritten"] is False
    assert report["stripped"]
    assert "regarding the office" in reply
    assert "I hope this email finds you well." not in reply


def test_guard_reply_falls_back_when_rewrite_still_boilerplate():
    model = Mock()
    model.complete.return_value = {"reply": "Hello,\n\nI hope this helps."}
    reply, report = guard_reply(model, BOILERPLATE, "Any update?", {"style_id": "standard"})
    assert report["rewritten"] is False
    assert report["stripped"]
    assert "regarding the office" in reply


def test_guard_fallback_leaves_no_connector_fragments():
    model = Mock()
    model.complete.side_effect = RuntimeError("model down")
    draft = ("Hello,\n\nThanks for reaching out about the office. "
             "I'd be happy to help with the rent question. Is the space still available?")
    reply, report = guard_reply(model, draft, "Yes, we can.", {"style_id": "standard"}, "standard")
    assert report["rewritten"] is False
    assert report["stripped"] == []
    assert "Thanks for reaching out about the office." in reply
    assert "About the office." not in reply and "Help with the rent question." not in reply
    assert reply.startswith("Hello,")
    assert "Is the space still available?" in reply
    assert report["final_hits"]


def test_guard_enabled_reads_config_then_environment(monkeypatch):
    assert guard_enabled({"MAIL_AI_STYLE_GUARD": False}) is False
    assert guard_enabled({"MAIL_AI_STYLE_GUARD": True}) is True
    monkeypatch.setenv("MAIL_AI_STYLE_GUARD", "false")
    assert guard_enabled({}) is False


def test_writing_rules_keep_old_assertions_and_add_persona_and_blacklist():
    rules = CUSTOMER_WRITING_RULES.casefold()
    assert "客户回复统一使用" in CUSTOMER_WRITING_RULES
    assert "先回答本轮问题" in CUSTOMER_WRITING_RULES
    assert "i hope this email finds you well" in rules
    assert "please do not hesitate to" in rules
    assert "i look forward to hearing from you" in rules
    assert "行政/运营负责人" in CUSTOMER_WRITING_RULES
    assert "Would a short walkthrough video work too?" in CUSTOMER_WRITING_RULES
    assert "更像真人" in CUSTOMER_WRITING_RULES
    assert "语气词" in CUSTOMER_WRITING_RULES


def test_key_phrases_shared_between_prompt_and_guard():
    rules = CUSTOMER_WRITING_RULES.casefold()
    for phrase in ("i hope this email finds you well", "moreover", "furthermore",
                   "please do not hesitate to", "i look forward to hearing from you",
                   "certainly!", "as an ai", "thanks for reaching out", "touch base",
                   "circle back", "hope this helps"):
        assert phrase in AI_BOILERPLATE_PHRASES
        assert phrase in rules
    assert "希望对您有帮助" in AI_BOILERPLATE_PHRASES
    assert "希望对您有帮助" in CUSTOMER_WRITING_RULES


def test_new_boilerplate_phrases_are_detected_and_trimmed():
    assert "thanks for reaching out" in find_ai_phrases("Hello,\n\nThanks for reaching out.")
    assert "touch base" in find_ai_phrases("Let's touch base next week.")
    assert "希望对您有帮助" in find_ai_phrases("希望对您有帮助。")
    cleaned, removed = strip_boilerplate_sentences("Hello,\n\nHope this helps.")
    assert cleaned.strip() == "Hello,"
    assert removed


def test_style_library_leads_and_closings_are_cliche_free():
    from email_system.rentflow_agent.styles import STYLES
    for style in STYLES:
        assert find_ai_phrases(style["lead"]) == [], style["id"]
        assert find_ai_phrases(style["closing"]) == [], style["id"]
        # A style rule that suggests a blacklisted phrase would coach the model into it.
        assert find_ai_phrases(style["reply"]) == [], style["id"]
        for item in style["interjections"]:
            assert find_ai_phrases(item) == [], (style["id"], item)


def test_near_variant_phrases_are_flagged_and_mirrored_in_the_rules():
    rules = CUSTOMER_WRITING_RULES.casefold()
    variants = ("would be glad to", "we'd be glad to", "excited about", "hope to hear from you",
                "a little context first", "as a quick note", "just wanted to", "thanks in advance",
                "if you have any questions")
    for phrase in variants:
        assert phrase in AI_BOILERPLATE_PHRASES, phrase
        assert phrase in rules, phrase
    assert find_ai_phrases("We would be glad to help. We are excited about the space.") == [
        "would be glad to", "excited about"]
    assert find_ai_phrases("Hope to hear from you soon. Thanks in advance!") == [
        "hope to hear from you", "thanks in advance"]
    assert find_ai_phrases("Just wanted to check in if you have any questions.") == [
        "just wanted to", "if you have any questions"]


def test_second_boilerplate_batch_is_flagged_and_mirrored_in_the_rules():
    rules = CUSTOMER_WRITING_RULES.casefold()
    batch = ("i appreciate your patience", "thank you for your patience",
             "thank you for your understanding", "i completely understand",
             "please find attached", "rest assured", "in order to", "as per", "kindly",
             "i'd be delighted to", "we are thrilled", "no problem at all", "sure thing",
             "thank you for taking the time", "at your convenience", "if you need anything else",
             "feel free to contact me", "i appreciate you reaching out", "hope all is well",
             "i hope you are well", "i hope you're well",
             "i hope you're having a great day", "have a great day")
    for phrase in batch:
        assert phrase in AI_BOILERPLATE_PHRASES, phrase
        assert phrase in rules, phrase
    assert find_ai_phrases("I hope you are well. Please find attached the bills.") == [
        "please find attached", "i hope you are well"]
    assert find_ai_phrases("Kindly rest assured we can help.") == ["rest assured", "kindly"]


def test_moreover_counts_only_at_sentence_start():
    assert find_ai_phrases("Hello,\n\nMoreover, the rent works for us.") == ["moreover"]
    assert find_ai_phrases("Hello,\n\nFurthermore the lease starts in May.") == ["furthermore"]
    assert find_ai_phrases("Hello,\n\nWe accept $3200, and moreover the lease starts in May.") == []
    cleaned, removed = strip_boilerplate_sentences(
        "Hello,\n\nMoreover, the rent is $3200 per month. The space works for us, and moreover it is close.")
    assert "Moreover, the rent is $3200 per month." in cleaned
    assert "the rent is $3200 per month." in cleaned
    assert "The space works for us, and moreover it is close." in cleaned
    assert find_ai_phrases(cleaned) == ['moreover']


def test_guard_note_summarizes_a_report_for_the_log_ui():
    from email_system.rentflow_agent.prompt_guard import guard_note

    assert guard_note(None) == ""
    assert guard_note({"hits": [], "issues": [], "stripped": [], "rewritten": False,
                       "final_hits": [], "final_issues": []}) == "去 AI 味护栏：未发现问题"
    assert guard_note({"hits": ["moreover"], "issues": [], "stripped": [], "rewritten": True,
                       "final_hits": [], "final_issues": []}) == "去 AI 味护栏：已让模型改写（原稿命中套话 1 处）"
    assert guard_note({"hits": ["touch base"], "issues": ["list"], "stripped": ["a", "b"],
                       "rewritten": False, "final_hits": [], "final_issues": []}) == (
        "去 AI 味护栏：已删除纯客套句（原稿命中套话 1 处，结构问题 1 项，删除 2 句）")
    assert guard_note({"hits": ["touch base"], "issues": [], "stripped": [], "rewritten": False,
                       "final_hits": ["touch base"], "final_issues": []}) == (
        "去 AI 味护栏：发现问题但保留原稿（原稿命中套话 1 处，清理后仍有残留）")


def test_openings_are_not_bulleted_lists():
    from email_system.rentflow_agent.service import opening_for_mail, opening_message
    record = {"address": "100 Test Street", "agent_name": "Alex", "price": "$3200/month",
              "area": "1200 sqft"}
    bodies = [opening_message(),
              opening_for_mail({"personalize_opening": True, "records": [record]})[1]]
    for body in bodies:
        assert "Our main criteria" not in body
        assert audit(body)["has_list"] is False
        assert find_ai_phrases(body) == []


def test_next_questions_are_cliche_free_single_asks():
    from email_system.rentflow_agent.progress import NEXT_QUESTIONS
    for variants in NEXT_QUESTIONS.values():
        for question in variants:
            assert find_ai_phrases(question) == []
            assert question.endswith("?")


# A reply with no blacklisted phrase at all, but three structural breaches.
STRUCTURED = (
    "Hello,\n\n"
    "Here is where we stand — the space fits our needs. But we still need three things:\n"
    "- the monthly rent\n"
    "- what the rent includes\n"
    "- whether bills can go in our company name\n\n"
    "Can you confirm what's included?\n\n"
    "Would a video work too?\n\n"
    "Is the space still available?\n"
)


def test_structural_issues_are_reported_without_any_phrase():
    from email_system.rentflow_agent.prompt_guard import find_style_issues
    assert find_ai_phrases(STRUCTURED) == []
    assert find_style_issues(STRUCTURED, "standard") == ["list", "dash", "questions"]
    assert find_style_issues("Hello,\n\nIs it available? Thanks!", "standard") == []
    assert find_style_issues("Hello,\n\nIs it available? What unit is that?", "standard") == []
    # Three questions is one too many, and a style that asks for detail may write longer.
    assert find_style_issues("Hello,\n\nIs it available? What unit? What rent?", "standard") == ["questions"]
    long_sentence = "Hello,\n\n" + " ".join(["word"] * 41) + "."
    assert find_style_issues(long_sentence, "standard") == ["long_sentence"]
    assert find_style_issues(long_sentence, "detailed") == []
    assert find_style_issues("Hello,\n\nGreat! Thanks!", "standard") == ["exclamations"]


def test_structural_issue_triggers_the_guard_rewrite():
    model = Mock()
    model.complete.return_value = {"reply": "Hello,\n\nCan you confirm what the rent includes?"}
    reply, report = guard_reply(model, STRUCTURED, "Any update?", {"style_id": "standard"}, "standard")
    assert model.complete.called
    assert report["issues"] == ["list", "dash", "questions"]
    assert report["rewritten"] is False
    assert "questions" in report["final_issues"]
    assert "Would a video work too?" in reply
    assert "Is the space still available?" in reply
    assert reply.startswith("Hello,")


def test_structural_fallback_flattens_lists_and_dashes():
    model = Mock()
    model.complete.side_effect = RuntimeError("model down")
    reply, report = guard_reply(model, STRUCTURED, "Any update?", {"style_id": "standard"}, "standard")
    assert report["rewritten"] is False
    assert "list" not in report["final_issues"]
    assert "dash" not in report["final_issues"]
    assert "\n- " not in reply
    assert "—" not in reply
    assert "the monthly rent" in reply and "what the rent includes" in reply


def test_clean_structure_flattens_a_bulleted_list():
    from email_system.rentflow_agent.prompt_guard import clean_structure
    cleaned = clean_structure(
        "Hello,\n\nWe still need three things:\n- the monthly rent\n- what the rent includes\n- the bills")
    assert "\n- " not in cleaned
    assert "the monthly rent, what the rent includes and the bills" in cleaned


def test_clean_structure_softens_sentence_dashes_but_keeps_ranges():
    from email_system.rentflow_agent.prompt_guard import clean_structure
    assert clean_structure("The space fits — and it is close.") == "The space fits, and it is close."
    assert clean_structure("Zip 91301–2605 works for us.") == "Zip 91301–2605 works for us."


def test_clean_structure_keeps_only_the_last_exclamation():
    from email_system.rentflow_agent.prompt_guard import clean_structure
    assert clean_structure("Great! The space fits! Thanks!") == "Great. The space fits. Thanks!"


def test_long_but_required_business_ask_is_left_alone():
    draft = ("Hello,\n\nWould you be willing to print our company name, put it on the storefront "
             "door, and record a short video that clearly shows both the printed name and the entrance?")
    assert len(draft.split("\n\n")[1].split()) >= 30
    model = Mock()
    model.complete.side_effect = AssertionError("a legitimate ask must not trigger a rewrite")
    reply, report = guard_reply(model, draft, "Yes, we can.", {"style_id": "direct_question"},
                                "direct_question")
    assert reply == draft
    assert report["hits"] == [] and report["issues"] == []


def test_guard_rejects_a_rewrite_that_loses_a_fact_or_the_question():
    draft = ("Hello,\n\nThanks for reaching out about the space. Rent is $3200 per month and the "
             "office is available now. Could you confirm what the rent includes?")
    assert find_ai_phrases(draft)
    model = Mock()
    model.complete.return_value = {"reply": "Hello,\n\nFinance only."}
    reply, report = guard_reply(model, draft, "Any update?", {"style_id": "standard"}, "standard")
    assert report["rewritten"] is False
    assert "number 3200" in report["lost_facts"]
    assert "question" in report["lost_facts"]
    assert "3200" in reply and "?" in reply

    # Keeping numbers and a question alone is not enough to certify the meaning.
    model.complete.return_value = {"reply": ("Hello,\n\nThe rent is $3,200 a month and the office is "
                                             "available now. What does the rent include?")}
    reply, report = guard_reply(model, draft, "Any update?", {"style_id": "standard"}, "standard")
    assert report["rewritten"] is False
    assert 'substantive wording changed' in report["lost_facts"]
    assert "$3200" in reply
    assert "Could you confirm what the rent includes?" in reply


def test_rewrite_prompt_no_longer_forces_hello_and_one_question():
    from email_system.rentflow_agent import prompt_guard
    assert "start with Hello," not in prompt_guard._REWRITE_SYSTEM
    assert "at most one question" not in prompt_guard._REWRITE_SYSTEM
    assert "at most two questions" in prompt_guard._REWRITE_SYSTEM
    assert "keep the greeting line" in prompt_guard._REWRITE_SYSTEM


def test_guard_rewrite_keeps_the_style_greeting():
    model = Mock()
    draft = "Hi,\n\nThanks for reaching out about the space. Moreover can you confirm the rent?"
    model.complete.return_value = {"reply": "Hello,\n\nCan you confirm the rent for the space?"}
    reply, report = guard_reply(model, draft, "Is it available?", {"style_id": "casual_short"},
                                "casual_short")
    assert report["greeting"] == "Hi,"
    assert report["rewritten"] is False
    assert reply.startswith("Hi,")
    assert "Hello," not in reply
    assert "about the space" in reply

    # A rewrite that drops the greeting line still gets the style greeting back.
    model.complete.return_value = {"reply": "Can you confirm the rent for the space?"}
    reply, _ = guard_reply(model, draft, "Is it available?", {"style_id": "casual_short"},
                           "casual_short")
    assert reply.startswith("Hi,\n\n")

    # Styles without their own greeting keep Hello, even when the model returns Hi,
    model.complete.return_value = {"reply": "Hi,\n\nCan you confirm the rent for the space?"}
    reply, report = guard_reply(model, "Hello,\n\nThanks for reaching out about the space.",
                                "Is it available?", {"style_id": "reserved"}, "reserved")
    assert report["greeting"] == "Hello,"
    assert reply.startswith("Hello,")
    assert "about the space" in reply

