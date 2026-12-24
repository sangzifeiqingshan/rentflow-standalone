"""Outgoing email style library.

Styles only change wording and tone. They must never change business rules,
amounts, item states, follow-up logic or the JSON output format.
"""

import os
import zlib

DEFAULT_STYLE = "standard"

# Opening inquiry emails are not written by the model; each style carries its own
# greeting/lead/closing so first-contact mail also differs between recipients.
STYLES = (
    {
        "id": "standard",
        "name": "标准商务",
        "reply": "保持默认写法：礼貌简洁地回应，先答来信内容，再自然提出必要的确认问题。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We saw your listing while comparing a few offices nearby.",
        "subject": "Rental inquiry: {address}",
        "closing": "Thanks!",
    },
    {
        "id": "formal",
        "name": "正式严谨",
        "reply": "使用完整句式与较正式词汇（如 Would you be able to…、We would appreciate…），避免缩写和口语，语气克制。",
        "greeting": "Dear {name},",
        "greeting_plain": "Dear Sir or Madam,",
        "lead": "We have reviewed your listing and would like a few details.",
        "subject": "Inquiry regarding {address}",
        "closing": "Thank you for your time.",
    },
    {
        "id": "concise",
        "name": "简短直接",
        "reply": "尽可能简短，说清重点即止，不写铺垫、不重复对方已说的内容，问题控制在一句。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We are interested in the space you listed.",
        "subject": "Question about {address}",
        "closing": "Thanks!",
    },
    {
        "id": "detailed",
        "name": "详尽周到",
        "reply": "多写一两句背景或说明，把条件、原因和后续步骤交代清楚，句子可以稍长，但仍避免啰嗦。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We would like a few details about the office in your listing.",
        "subject": "A few questions about {address}",
        "closing": "Thanks for reading.",
    },
    {
        "id": "friendly",
        "name": "友好亲切",
        "reply": "语气温暖自然，可用 We really appreciate… 等表达拉近距离，同时保持专业和简洁。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "Appreciate the quick listing. It looks close to what we need.",
        "subject": "Quick question about {address}",
        "closing": "Thanks so much!",
    },
    {
        "id": "enthusiastic",
        "name": "热情积极",
        "reply": "用积极措辞表达兴趣与合作意愿（如 That sounds workable、We would welcome that），不夸大、不擅自承诺。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "This listing looks like a good match for what we need.",
        "subject": "Interested in the space at {address}",
        "closing": "Thanks for taking a look!",
    },
    {
        "id": "reserved",
        "name": "克制保守",
        "reply": "语气平静客观，只陈述事实与必要问题，不使用情绪化、推销或感叹式表达。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We would like to confirm a few details before we proceed.",
        "subject": "Inquiry about {address}",
        "closing": "Thank you.",
    },
    {
        "id": "polite_request",
        "name": "委婉请求",
        "reply": "请求类内容使用委婉句式（如 Would you mind…、Could I ask you to…、If possible…），保持礼貌但不绕圈。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We would be grateful for a few details before we go further.",
        "subject": "Could I ask about {address}?",
        "closing": "Much appreciated.",
    },
    {
        "id": "direct_question",
        "name": "直接提问",
        "reply": "先给结论或确认，再直接提出一个清晰的疑问句，不使用缓冲语和客套铺垫。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "One detail we need before we can move ahead.",
        "subject": "Two questions about {address}",
        "closing": "Thanks.",
    },
    {
        "id": "grateful",
        "name": "感谢导向",
        "reply": "先就对方上一条信息表达具体感谢，再提出必要问题，让对方感到被认真对待。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "Thanks for putting this listing together.",
        "subject": "Thanks for listing {address}",
        "closing": "Thanks again for your help.",
    },
    {
        "id": "context_first",
        "name": "背景先行",
        "reply": "先用一句话交代我方背景或提出该问题的原因，再提出问题，便于对方理解上下文。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We are arranging an office lease for our company and want to check a few details.",
        "subject": "Our office search and {address}",
        "closing": "Thanks for your help.",
    },
    {
        "id": "casual_short",
        "name": "口语简短",
        "reply": "使用轻松口语化的短句和常见缩写（如 we're、it's、you're），保持完整礼貌但不过分正式。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi there,",
        "lead": "Saw your listing and it looks promising.",
        "subject": "Question re: {address}",
        "closing": "Thanks!",
    },
)

_BY_ID = {style["id"]: style for style in STYLES}


def get_style(style_id):
    """Return a style entry; unknown or missing ids fall back to the default."""
    return _BY_ID.get(style_id or DEFAULT_STYLE, _BY_ID[DEFAULT_STYLE])


def style_ids():
    return tuple(style["id"] for style in STYLES)


# Replies carry no recipient name, so the greeting comes from this override map
# instead of the opening greeting field. Each style may take a greeting that fits
# its tone; any style not listed here keeps the neutral default "Hello,".
_REPLY_GREETINGS = {
    "casual_short": "Hi,",
    "friendly": "Hi there,",
    "concise": "Hi,",
    "direct_question": "Hi,",
    "formal": "Dear Sir or Madam,",
}


def reply_greeting(style_id):
    """Greeting used at the top of a reply for one style."""
    return _REPLY_GREETINGS.get(get_style(style_id)["id"], "Hello,")


def style_variant(style_id, variants, salt=""):
    """Pick one wording variant per style, deterministically.

    The same style always gets the same phrase so a conversation keeps one voice,
    while different styles spread across the variants. A single variant is always
    returned as-is, so a canonical wording stays the default.
    """
    variants = tuple(variants)
    if not variants:
        return ""
    if len(variants) == 1:
        return variants[0]
    key = f"{get_style(style_id)['id']}|{salt}"
    return variants[zlib.crc32(key.encode("utf-8")) % len(variants)]


def opening_subject(style_id, address=""):
    """Subject line for an opening inquiry, worded per style.

    Every style keeps the listing address so a recipient can still tell which
    property the message is about; only the surrounding wording changes. An
    empty address falls back to the generic "Rental inquiry".
    """
    address = " ".join(str(address or "").split())
    if not address:
        return "Rental inquiry"
    template = get_style(style_id).get("subject") or "Rental inquiry: {address}"
    return template.format(address=address)


def variation_enabled(config=None):
    """Read the style switch from app config when given, otherwise the environment."""
    if config is not None and "MAIL_STYLE_VARIATION" in config:
        return bool(config["MAIL_STYLE_VARIATION"])
    return os.getenv("MAIL_STYLE_VARIATION", "true").lower() in ("1", "true", "yes", "on")


def style_for_key(key):
    """Map a stable key such as an account+customer pair to one style.

    The same key always yields the same style so a single customer keeps one
    consistent voice across the whole conversation.
    """
    normalized = str(key or "").strip().casefold()
    if not normalized:
        return DEFAULT_STYLE
    return STYLES[zlib.crc32(normalized.encode("utf-8")) % len(STYLES)]["id"]


def assigned_style(key, config=None):
    """Resolve the style for a conversation key, honoring the global switch."""
    return style_for_key(key) if variation_enabled(config) else DEFAULT_STYLE


def style_rule(style_id):
    """Prompt fragment describing the current wording style."""
    style = get_style(style_id)
    return (
        "\n\n本轮邮件风格（只影响措辞与语气，不得改变业务规则、金额、事项状态、追问逻辑和 JSON 输出格式；"
        "金额、日期、链接、专有名词保持原样；回信用英文，问候语用 " + reply_greeting(style["id"]) + "）：\n- " + style["reply"]
    )
