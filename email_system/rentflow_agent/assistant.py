from decimal import Decimal, InvalidOperation
import math
import re
from typing import NotRequired, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from .llm_client import LLMConfigurationError, LLMTemporaryError, OpenAICompatibleClient
from .nodes.tip import TOTAL_TIP_LIMIT, ensure_compensation_offer
from .workflow_prompt import WORKFLOW_VERSION, messages_for_turn
from .reply_rules import clean_customer_reply, normalize_item
from .styles import DEFAULT_STYLE, reply_greeting, style_variant
from ..reply_knowledge import REFERENCE_INSTRUCTION
from ..reply_attachments import model_attachment_message
from .progress import progress_context
from .rent_budget import assess_quote, quote_policy, budget_reply
from .scenario_library import scenario_reply, scenario_sentence
import json


ITEMS = {
    "quote", "rental", "guarantee", "bills", "video", "door_sign_video",
    "tip_bills", "tip_video", "payment", "payment_receipt",
}
STATUSES = {"pending", "in_progress", "completed", "blocked"}
STATUS_RANK = {"pending": 0, "in_progress": 1, "completed": 2, "blocked": 3}
CORRECTION_WORDS = ("correction", "i meant", "i made a mistake", "please change", "i was mistaken",
                    "actually", "changed", "now it is", "now the rent", "更正", "改成", "改为", "撤回",
                    "刚才说错", "不是", "变了", "现在是")
TIP_LIMIT = Decimal(TOTAL_TIP_LIMIT)
CLARIFICATION_QUESTION = "Could you clarify which part of our rental inquiry your reply refers to and share the relevant details?"

# Canned replies must not be byte-identical for every customer, and they must use
# the style greeting instead of a fixed "Hello,". Each variant set is picked per
# style with styles.style_variant so one conversation keeps one voice.
CLARIFICATION_QUESTIONS = (
    CLARIFICATION_QUESTION,
    "Could you point to the part of our rental inquiry your reply answers and share the details?",
    "Just so we follow you, which part of the rental inquiry does that reply cover?",
)
CLARIFICATION_ACKS = (
    "Thank you for your reply.",
    "Thanks for getting back to us.",
    "Thanks for the note.",
    "Got it, thanks for the reply.",
    "Noted, thanks for getting back to us.",
    "Appreciate the quick reply.",
)
DOOR_SIGN_QUESTION = (
    "Would you be willing to print our company name, put it on the storefront door, "
    "and record a short video that clearly shows both the printed name and the entrance?"
)
# Every variant must keep "print our company name", "storefront door" and
# "record a short video", and ask exactly one question.
DOOR_SIGN_QUESTIONS = (
    DOOR_SIGN_QUESTION,
    "Would you print our company name, put it on the storefront door, and record a "
    "short video that shows the entrance?",
    "Could you print our company name, place it on the storefront door, and record a "
    "short video showing the printed name and the entrance?",
)
COURTESY_ACKS = (
    "Thank you for your kind message.",
    "Thanks for the kind note.",
    "Thank you for the note.",
    "That's kind of you, thanks.",
    "Much appreciated, thanks for the note.",
    "No worries, thanks for the note.",
)
HANDOFF_ACKS = (
    "Thank you for your message. We’d like to review the details before proceeding.",
    "Thanks for your message. We’d like to look over the details before we go ahead.",
    "Thank you for the message. We’d like to check the details before moving on.",
    "Got it, thanks for your message. We’d like to review the details first.",
    "Understood, thanks for the message. We’d like to check a few details before we proceed.",
)
GUARANTEE_FALLBACK = (
    "Thank you for considering a corporate guarantee. "
    "Would you accept a guarantee from a company we plan to register (A), "
    "an existing company (B), or either option?"
)


class AssistantState(TypedDict):
    property_id: str
    incoming_message: str
    speaker: str
    history: NotRequired[list[dict]]
    statuses: NotRequired[dict[str, str]]
    facts: NotRequired[dict]
    events: NotRequired[list[dict]]
    workflow_version: NotRequired[str]
    last_reply: NotRequired[str]
    last_audience: NotRequired[str]
    last_action: NotRequired[str]
    handoff: NotRequired[str]
    require_customer_reply: NotRequired[bool]
    reference_knowledge: NotRequired[list[dict]]
    incoming_attachments: NotRequired[dict]
    business_updates: NotRequired[list[dict]]
    style_id: NotRequired[str]


def _initial_statuses():
    return {item: "pending" for item in ITEMS}


def _tip_total(facts):
    try:
        return Decimal(str(facts.get("tip_bills", 0))) + Decimal(str(facts.get("tip_video", 0)))
    except InvalidOperation:
        return TIP_LIMIT + 1


def _quote_amount(value):
    """Return a finite, nonnegative rent amount without imposing a price limit."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def has_recorded_customer_quote(state):
    """Recognize a legacy pending quote backed by an amount in customer history."""
    if state.get("statuses", {}).get("quote") != "in_progress":
        return False
    amount = _quote_amount(state.get("facts", {}).get("quote"))
    if amount is None:
        return False
    return any(
        _quote_amount(token.replace(",", "")) == amount
        for turn in state.get("history", []) if turn.get("speaker") == "customer"
        for token in re.findall(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?", turn["text"])
    )


def _rent_prepayment_skipped(message, history):
    text = message.casefold()
    explicit = any(term in text for term in (
        "no rent prepayment", "no advance rent", "no rent payment is due",
        "rent is not due", "rent isn't due", "rent is not required before",
        "no rent is due before", "no payment is due before move-in",
        "租金无需预付", "租金不需要预付", "租金无需提前支付",
        "租金不需要提前支付", "入住前无需支付租金", "入住前不需要支付租金",
        "无需提前支付租金",
    ))
    if explicit:
        return True
    generic = any(term in text for term in (
        "no prepayment", "no advance payment", "no payment in advance",
        "租金不需要预付", "无需预付", "无需提前付款", "不需要预付款",
    ))
    if not generic or "tip" in text or "compensation" in text or "小费" in text:
        return False
    asked_about_rent = any(
        turn.get("speaker") == "assistant"
        and any(term in turn.get("text", "").casefold() for term in ("rent", "rental", "租金"))
        and any(term in turn.get("text", "").casefold() for term in ("prepay", "advance payment", "payment link", "付款链接", "预付"))
        for turn in history
    )
    return asked_about_rent


def _mentions_door_sign_video(text):
    text = text.casefold()
    return all(any(term in text for term in group) for group in (
        ("company name", "company's name", "company sign", "公司名", "公司门牌"),
        ("print", "打印"),
        ("put", "place", "attach", "tape", "stick", "post", "display", "贴", "挂", "放"),
        ("door", "entrance", "storefront", "门口", "门上", "店门"),
        ("video", "film", "录制", "视频", "录像"),
    ))


def _door_sign_agreement(evidence, current, history, speaker):
    """Require customer evidence for the signage video rather than a general video agreement."""
    if not evidence.strip() or speaker != "customer":
        return False
    if _mentions_door_sign_video(evidence) and (evidence in current or any(
        item["speaker"] == "customer" and evidence in item["text"] for item in history
    )):
        text = evidence.casefold().replace("’", "'")
        agrees = any(term in text for term in ("we can", "i can", "we will", "i will", "happy to", "willing to", "is fine", "可以", "愿意", "没问题", "同意"))
        refuses = any(term in text for term in (
            "cannot", "can't", "won't", "will not", "don't", "do not", "wouldn't", "not willing", "not able",
            "不愿", "不能", "不可以", "不同意", "不录", "不拍", "无法",
        ))
        if agrees and not refuses:
            return True
    answer = current.strip().casefold().rstrip(".!。！")
    if evidence not in current or answer not in {"yes", "yes, we can", "yes, i can", "sure", "没问题", "可以", "愿意"}:
        return False
    previous = next((turn["text"] for turn in reversed(history[:-1]) if turn["speaker"] == "assistant"), "")
    return previous.count("?") == 1 and _mentions_door_sign_video(previous)


def _add_door_sign_question(decision, statuses, facts, previous_statuses, style_id=DEFAULT_STYLE):
    """Ask about the door sign when reaching video, and keep payment gated until it is agreed."""
    action = decision["action"]
    sign = statuses.get("door_sign_video", "pending")
    if sign == "completed" or action not in {"ask", "send_payment_reminder", "done"}:
        return
    greeting = reply_greeting(style_id)
    question = style_variant(style_id, DOOR_SIGN_QUESTIONS, "door_sign")
    if action in {"send_payment_reminder", "done"}:
        if sign == "blocked" or statuses.get("tip_video") in {"in_progress", "blocked"}:
            raise ValueError("门口公司名拍摄或补偿尚未确认")
        if any(statuses.get(item) != "completed" for item in ("quote", "rental", "bills", "video")):
            return
        decision.update(action="ask", audience="customer", reason="等待客户确认门口公司名拍摄",
                        reply=f"{greeting}\n\n{question}\n\nKind regards,")
    elif (decision["audience"] != "customer" or sign == "blocked" or previous_statuses.get("door_sign_video") == "in_progress"
          or statuses.get("video") not in {"in_progress", "completed"}):
        return
    elif statuses.get("tip_video") in {"in_progress", "blocked"} or facts.get("video") in {"declined", "hesitant", "fee_requested"}:
        return
    elif not _mentions_door_sign_video(decision["reply"]):
        body = decision["reply"].strip()
        closing = "Kind regards,"
        if body.endswith(closing):
            body = body[:-len(closing)].rstrip()
        decision["reply"] = f"{body or greeting}\n\n{question}\n\n{closing}"
    statuses["door_sign_video"] = "in_progress"


def _validate_decision(decision, state, history):
    if not isinstance(decision, dict):
        raise ValueError("模型响应必须是 JSON 对象")
    required = {"reply", "audience", "action", "updates", "confidence", "reason"}
    if not required.issubset(decision):
        raise ValueError("模型响应缺少必需字段")
    if not isinstance(decision["reply"], str) or not isinstance(decision["updates"], list):
        raise ValueError("模型回复或 updates 类型错误")
    if decision["audience"] not in {"customer", "finance", "none"}:
        raise ValueError("非法 audience")
    if decision["action"] not in {"none", "courtesy", "ask", "clarify", "send_payment_reminder", "handoff", "done"}:
        raise ValueError("非法 action")
    if not isinstance(decision["confidence"], (int, float)) or not math.isfinite(decision["confidence"]) or not 0 <= decision["confidence"] <= 1:
        raise ValueError("confidence 必须是数字")

    facts = dict(state.get("facts", {}))
    statuses = dict(state.get("statuses", _initial_statuses()))
    events = list(state.get("events", []))
    current = state["incoming_message"]
    speaker = state["speaker"]
    explicit_correction = any(word in current.casefold() for word in CORRECTION_WORDS)

    for update in decision["updates"]:
        fields = {"item", "status", "value", "evidence", "correction"}
        if not isinstance(update, dict) or not fields.issubset(update):
            raise ValueError("update 格式错误")
        item = update["item"] = normalize_item(update["item"], ITEMS)
        status, evidence = update["status"], update["evidence"]
        if evidence is None and status == "in_progress":
            evidence = update["evidence"] = ""
        if item not in ITEMS or status not in STATUSES or not isinstance(evidence, str):
            raise ValueError("update 项目、状态或证据非法")
        if not isinstance(update["correction"], bool):
            raise ValueError("correction 必须是布尔值")
        if item == "door_sign_video" and status == "completed" and (
            update["value"] is not True or not _door_sign_agreement(evidence, current, history, speaker)
        ):
            continue
        allowed_speakers = {"customer", "finance"}
        evidence_exists = bool(evidence) and (
            (evidence in current and speaker in allowed_speakers)
            or any(evidence in turn["text"] and turn["speaker"] in allowed_speakers for turn in history)
        )
        if item == "quote" and status in ("in_progress", "completed"):
            amount = _quote_amount(update["value"])
            customer_evidence = bool(evidence) and ((speaker == "customer" and evidence in current) or any(
                turn["speaker"] == "customer" and evidence in turn["text"] for turn in history
            ))
            if update["value"] is not None and amount is None:
                raise ValueError("确认报价时必须记录有效金额")
            if amount is not None and customer_evidence:
                status = "completed" if assess_quote(amount, evidence, history[:-1]) == 'acceptable' else "in_progress"
            elif status == "completed":
                raise ValueError("确认报价需要客户给出的有效金额及原话")
        if status == "completed" and not evidence_exists:
            raise ValueError(f"{item} 缺少可验证的完成证据")
        if item == "payment_receipt" and status == "completed" and speaker != "finance":
            raise ValueError("付款截图只能由 finance 确认")
        if item == "payment" and status == "completed" and speaker == "customer":
            if update["value"] == "skipped" and not _rent_prepayment_skipped(current, history):
                raise ValueError("只有明确确认租金无需预付才可跳过租金付款方式")
            if update["value"] != "skipped" and not isinstance(update["value"], str):
                raise ValueError("租金付款链接或方式必须是文本")
        if statuses.get(item) == "completed" and status != "completed":
            if not (update["correction"] and explicit_correction and evidence in current):
                raise ValueError(f"拒绝回退已完成事项 {item}")
        previous_status = statuses.get(item, "pending")
        if STATUS_RANK[status] < STATUS_RANK[previous_status]:
            if not (update["correction"] and explicit_correction and evidence in current):
                raise ValueError(f"拒绝回退事项 {item} 的进度")
        if update["correction"]:
            if not (explicit_correction and evidence in current):
                raise ValueError(f"{item} 的更正缺少当前消息证据")
            events.append({"type": "correction", "item": item, "evidence": evidence})
        if update["value"] is not None:
            facts[item] = update["value"]
        if item in {"tip_bills", "tip_video"} and update["value"] is not None:
            try:
                if Decimal(str(update["value"])) < 0:
                    raise ValueError("小费金额不能为负数")
            except InvalidOperation as exc:
                raise ValueError("小费金额必须是数字") from exc
        statuses[item] = status

    if _tip_total(facts) > TIP_LIMIT:
        raise ValueError("账单和视频小费合计超过 1000 元")

    policy = quote_policy(facts, history)
    if policy in {'over_budget', 'unclear'} and decision['action'] != 'courtesy':
        statuses['quote'] = 'in_progress'
        decision.update(action='ask', audience='customer',
                        reply=budget_reply(policy, state.get('style_id', DEFAULT_STYLE), facts),
                        reason='报价需满足明确的美元月租低于5000美元')
        return facts, statuses, events

    if speaker == "customer":
        ensure_compensation_offer(decision, state, statuses, TIP_LIMIT - _tip_total(facts))
        _add_door_sign_question(decision, statuses, facts, state.get("statuses", {}),
                                state.get("style_id", DEFAULT_STYLE))

    if decision["action"] in {"send_payment_reminder", "done"} and any(
        statuses.get(item) in {"in_progress", "blocked"} for item in ("tip_bills", "tip_video")
    ):
        raise ValueError("补偿尚未协商完成")

    if decision["action"] == "send_payment_reminder":
        prereqs = ("quote", "rental", "bills", "video", "door_sign_video")
        if any(statuses.get(item) != "completed" for item in prereqs):
            raise ValueError("付款提醒前置业务尚未完成")
        if speaker != "customer" or statuses.get("payment") != "completed":
            raise ValueError("付款方式尚未由客户确认")
        if facts.get("payment") == "skipped":
            raise ValueError("租金无需预付时不应发送付款提醒")
        if facts.get("rental") not in (True, "yes", "allowed", "可以", "能") and statuses.get("guarantee") != "completed":
            raise ValueError("出租或担保条件尚未确认")
        if any(statuses.get(item) != "completed" for item in ("tip_bills", "tip_video") if item in facts):
            raise ValueError("已提出的小费尚未协商完成")
        reminder_sent = state.get("last_action") == "send_payment_reminder" or any(
            event.get("action") == "send_payment_reminder" for event in state.get("events", [])
        )
        if reminder_sent:
            raise ValueError("本会话已发送过付款提醒")
        if not decision["reply"]:
            raise ValueError("付款提醒内容为空")

    if decision["action"] == "done":
        prereqs = ("quote", "rental", "bills", "video", "door_sign_video", "payment")
        if any(statuses.get(item) != "completed" for item in prereqs):
            raise ValueError("结束前仍有业务事项未完成")
        if statuses.get("payment") != "completed":
            raise ValueError("结束前必须确认租金付款链接、其他付款方式或无需预付")
        if facts.get("payment") != "skipped" and statuses.get("payment_receipt") != "completed":
            raise ValueError("租金付款截图尚未由财务接收")

    return facts, statuses, events


CLARIFICATION_VALUES = {
    "topic": "the rent", "other_topic": "the bills",
    "option_a": "the rent", "option_b": "the bills",
    "statement": "that is possible", "interpretation": "the rent includes utilities",
    "detail": "this office", "item": "rent", "status": "confirmed",
    "amount": "the quoted amount", "condition": "this requirement",
    "detail_a": "the rent", "detail_b": "the bills",
    "name": "utilities", "service": "the service",
}


def _clarify_customer(decision, style_id=DEFAULT_STYLE):
    """Ask one question without applying tentative business updates or commitments."""
    candidate = decision.get("clarification_question")
    question = candidate.strip() if isinstance(candidate, str) else ""
    if (not question.endswith("?") or question.count("?") != 1 or len(question) > 300
            or len(question.splitlines()) != 1 or any(mark in question for mark in ("<", ">", "://", "{{", "}}"))):
        question = scenario_sentence(
            style_id, "clarification", intent="clarify", stage="clarification",
            active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
            values=CLARIFICATION_VALUES, salt="clarify",
        ) or style_variant(style_id, CLARIFICATION_QUESTIONS, "clarify")
    ack = style_variant(style_id, CLARIFICATION_ACKS, "clarify_ack")
    return {**decision, "action": "clarify", "audience": "customer", "updates": [],
            "reply": f"{reply_greeting(style_id)}\n\n{ack} {question}",
            "reason": "向客户澄清本轮不明确的信息"}


def create_assistant_graph(model_client=None, checkpointer=None):
    client = model_client or OpenAICompatibleClient()

    def supervisor(state: AssistantState):
        history = list(state.get("history", []))
        statuses = _initial_statuses() | state.get("statuses", {})
        facts = dict(state.get("facts", {}))
        if has_recorded_customer_quote(state) and quote_policy(facts, history) == 'acceptable':
            statuses["quote"] = "completed"
        facts.pop("internal_reference_price", None)
        facts.pop("quote_match", None)
        style_id = state.get("style_id", DEFAULT_STYLE)
        history.append({"speaker": state["speaker"], "text": state["incoming_message"]})
        try:
            messages = messages_for_turn(
                history[:-1],
                statuses,
                facts,
                state["speaker"],
                state["incoming_message"],
                style_id,
            )
            messages.append({'role': 'user', 'content': json.dumps({
                'rental_progress': progress_context(statuses, facts),
                'instruction': 'Answer first, then advance one eligible unfinished rental step when appropriate; respect waiting and courtesy rules.',
            }, ensure_ascii=False)})
            if state.get("reference_knowledge"):
                messages.append({"role": "system", "content": REFERENCE_INSTRUCTION})
                messages.append({"role": "user", "content": json.dumps(
                    {"reference_knowledge": state["reference_knowledge"]}, ensure_ascii=False)})
            if state.get('incoming_attachments'):
                messages.append({'role': 'user', 'content': model_attachment_message(state['incoming_attachments'])})
            if state.get("require_customer_reply") and state["speaker"] == "customer":
                messages.insert(1, {"role": "system", "content": (
                    "This incoming message is from a registered correspondent and must receive a customer reply. "
                    "Do not choose none or handoff merely because no workflow step advances. For thanks, a closing "
                    "message or a request to stop contact, use a brief appropriate courtesy reply. Keep finance "
                    "instructions internal; the mail adapter will separately acknowledge finance-related messages."
                )})
            try:
                decision = client.complete(messages)
            except (httpx.RequestError, TimeoutError, LLMTemporaryError) as exc:
                previous = history[-2] if len(history) > 1 else {}
                if (not isinstance(exc, LLMTemporaryError) and state["speaker"] == "customer"
                        and statuses.get("guarantee") == "in_progress"
                        and previous.get("speaker") == "assistant"
                        and all(term in previous["text"] for term in ("A", "B"))
                        and ("担保" in previous["text"] or "guarant" in previous["text"].lower())
                        and state["incoming_message"].strip(" 。！!.").lower() in {"可以", "yes", "ok"}):
                    guarantee_question = scenario_sentence(
                        style_id, "rental_terms", intent="guarantee_question", stage="rental_terms",
                        active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
                        values={
                            "address": "the office",
                            "tenant": "our future registered company (A)",
                            "guarantor": "our existing company (B)",
                            "option_a": "our future registered company (A)",
                            "option_b": "our existing company (B)",
                        }, salt="guarantee_fallback",
                    ) or GUARANTEE_FALLBACK
                    decision = {
                        "reply": f"{reply_greeting(style_id)}\n\n{guarantee_question}",
                        "action": "ask", "audience": "customer", "updates": [],
                        "confidence": 1, "reason": "模型连接异常，本地澄清担保选项",
                    }
                else:
                    reason = str(exc) if isinstance(exc, LLMTemporaryError) else f"模型连接异常（{type(exc).__name__}）"
                    return {
                        "history": history[:-1], "statuses": statuses, "facts": facts,
                        "last_action": "retry", "last_audience": "none", "handoff": "",
                        "last_reply": reason,
                        "events": [*state.get("events", []), {"type": "model_retry", "error": reason}],
                    }
            confidence = decision.get("confidence")
            low_confidence = type(confidence) in (int, float) and 0 <= confidence < 0.6
            if decision.get("action") == "courtesy" and state["speaker"] == "customer":
                decision["audience"] = "customer"
                decision["updates"] = []
                if not (decision.get("reply") or "").strip():
                    courtesy = scenario_reply(
                        style_id, "hold_refuse_stop", intent="courtesy", stage="closing",
                        active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
                        values={"address": "the office"}, salt="courtesy",
                    ) or (
                        f"{reply_greeting(style_id)}\n\n"
                        f"{style_variant(style_id, COURTESY_ACKS, 'courtesy')}"
                    )
                    decision["reply"] = courtesy
            elif state["speaker"] == "customer" and (low_confidence or decision.get("action") == "clarify"):
                decision = _clarify_customer(decision, style_id)
            elif low_confidence:
                decision["action"] = "handoff"
                decision["audience"] = "customer"
                decision["reply"] = (
                    f"{reply_greeting(style_id)}\n\n"
                    f"{style_variant(style_id, HANDOFF_ACKS, 'handoff')}"
                )
                decision["updates"] = []
                decision["reason"] = "模型置信度不足"
            validation_state = {**state, "facts": facts, "statuses": statuses}
            new_facts, new_statuses, events = _validate_decision(decision, validation_state, history)
            if decision["audience"] == "customer":
                decision["reply"] = clean_customer_reply(decision["reply"])
            return {
                "history": history + [{"speaker": "assistant", "text": decision["reply"]}],
                "statuses": new_statuses,
                "facts": new_facts,
                "events": events + [{
                    "type": "decision",
                    "workflow_version": WORKFLOW_VERSION,
                    "action": decision["action"],
                    "reason": decision["reason"],
                }],
                "workflow_version": WORKFLOW_VERSION,
                "last_reply": decision["reply"],
                "last_audience": decision["audience"],
                "last_action": decision["action"],
                "business_updates": decision["updates"],
                "handoff": decision["reason"] if decision["action"] == "handoff" else "",
            }
        except LLMConfigurationError as exc:
            return {
                "history": history, "statuses": statuses, "facts": facts,
                "last_action": "failed", "last_audience": "none", "handoff": "", "last_reply": str(exc),
                "events": [*state.get("events", []), {"type": "model_error", "error": str(exc)}],
            }
        except Exception as exc:
            reply = f"{reply_greeting(style_id)}\n\n{style_variant(style_id, HANDOFF_ACKS, 'handoff')}"
            return {
                "history": history + [{"speaker": "assistant", "text": reply}],
                "statuses": statuses,
                "facts": facts,
                "events": list(state.get("events", [])) + [{
                    "type": "model_error",
                    "error": str(exc),
                    "workflow_version": WORKFLOW_VERSION,
                }],
                "workflow_version": WORKFLOW_VERSION,
                "last_reply": reply,
                "last_audience": "customer",
                "last_action": "handoff",
                "handoff": str(exc),
            }

    builder = StateGraph(AssistantState)
    builder.add_node("supervisor", supervisor)
    builder.add_edge(START, "supervisor")
    builder.add_edge("supervisor", END)
    return builder.compile(checkpointer=checkpointer)
