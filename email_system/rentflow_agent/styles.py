"""Outgoing email style library.

Styles only change wording and tone. They must never change business rules,
amounts, item states, follow-up logic or the JSON output format.
"""

import os
import zlib

DEFAULT_STYLE = "standard"

# Opening inquiry emails are not written by the model; each style carries its own
# greeting/lead/closing so first-contact mail also differs between recipients.
# "interjections" are optional natural discourse markers a style may use at the
# start of a sentence to sound more like a person; they never replace facts.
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
        "interjections": ("Thanks,", "Sure,", "Noted,"),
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
        "interjections": ("Thank you,", "Certainly,", "Understood,"),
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
        "interjections": ("Got it,", "Sure,", "Okay,"),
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
        "interjections": ("To be clear,", "Just to explain,", "In short,"),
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
        "interjections": ("Of course,", "Happy to help,", "Glad to hear that,"),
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
        "interjections": ("Great,", "Love that,", "Sounds good,"),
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
        "interjections": ("Understood,", "Right,", "I see,"),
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
        "interjections": ("If that's okay,", "Please,", "Sorry to ask,"),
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
        "interjections": ("Quick question:", "Just checking,", "So,"),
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
        "interjections": ("Thank you,", "Much appreciated,", "Really appreciate it,"),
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
        "interjections": ("For context,", "To explain,", "Background:"),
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
        "interjections": ("Hey,", "Got it,", "Cool,"),
    },
    {
        "id": "warm_personal",
        "name": "真诚温暖",
        "reply": "语气真诚温暖，像认真对待对方的普通人：先具体回应对方说的内容，可带一句简短感受（如 That makes sense、I really appreciate the detail），不煽情、不过度热情。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi there,",
        "lead": "We came across your listing and it honestly looks like a great fit for us.",
        "subject": "About the office at {address}",
        "closing": "Thanks for considering it!",
        "interjections": ("Honestly,", "I have to say,", "Truly,"),
    },
    {
        "id": "brisk",
        "name": "干练利落",
        "reply": "句子短而利落，先给结论或直接回答，再提一个必要问题；少用客套和铺垫，不写空话，语气专业但不冷硬。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi,",
        "lead": "Quick note about the office you listed.",
        "subject": "{address}: quick questions",
        "closing": "Appreciate it.",
        "interjections": ("Right,", "Quickly,", "Next,"),
    },
    {
        "id": "diplomatic",
        "name": "圆融得体",
        "reply": "措辞圆融得体，给对方留余地：可用 I understand、Fair enough、That works for us 等缓和表达，表达不同意见时先说理解再说需求，不咄咄逼人。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We appreciate you listing the space and would like to check a few points.",
        "subject": "Checking a few details on {address}",
        "closing": "Thank you for helping with this.",
        "interjections": ("I understand,", "Fair enough,", "Of course,"),
    },
    {
        "id": "plain_spoken",
        "name": "朴实直白",
        "reply": "用日常口语和平实词汇，像同事之间随手写的邮件：可用 We're、That's fine、Sounds good 等，句子简单直白，不端着也不写模板句。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hey,",
        "lead": "I'm writing about the office in your listing.",
        "subject": "The office at {address}",
        "closing": "Thanks a lot.",
        "interjections": ("Well,", "Frankly,", "Truth is,"),
    },
    {
        "id": "upbeat",
        "name": "轻松明快",
        "reply": "语气轻快积极但不浮夸：可用 Sounds good、Nice、Happy to hear that 等表达，传递合作意愿，不擅自承诺，感叹号最多一个。",
        "greeting": "Hey {name},",
        "greeting_plain": "Hey,",
        "lead": "Your listing caught our eye and we'd love to hear more about the space.",
        "subject": "Loved your listing at {address}",
        "closing": "Cheers!",
        "interjections": ("Great news,", "Nice,", "Awesome,"),
    },
    {
        "id": "steady_professional",
        "name": "稳健专业",
        "reply": "语气稳健专业，措辞清楚、有分寸：可用 We'd like to confirm、Just to make sure 等，避免口语缩写和夸张词，重点是把事实和下一步说清楚。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We are reviewing a few office options and would like to clarify some details on yours.",
        "subject": "Office details for {address}",
        "closing": "Thank you for your help.",
        "interjections": ("Good to know,", "Just to confirm,", "Noted,"),
    },
    {
        "id": "neighborly",
        "name": "亲切邻里",
        "reply": "语气亲切随和，像和附近房东聊天：可用 Happy to hear that、No worries、Sure 等自然表达，保持礼貌和分寸，不套近乎也不失专业。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi there,",
        "lead": "We're looking for an office in the area and your place came up.",
        "subject": "Looking at {address} for our team",
        "closing": "Appreciate your help!",
        "interjections": ("Happy to hear that,", "No worries,", "Sure,"),
    },
    {
        "id": "thoughtful",
        "name": "体贴周到",
        "reply": "先考虑对方的方便再提请求：可用 No rush、Whenever works for you、Just checking 等体贴表达，说明原因，给对方留出时间，不催促。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "Before we take up your time, we wanted to ask a few questions about your listing.",
        "subject": "A few questions before we visit {address}",
        "closing": "Thanks for taking the time to read this.",
        "interjections": ("No rush,", "Just checking,", "Whenever works for you,"),
    },
    {
        "id": "no_frills",
        "name": "极简直给",
        "reply": "只写必要信息，能一句说完不写两句；不用寒暄、铺垫和语气词堆砌，可用 Short answer、Yes、No 等直接开头，但保持基本礼貌。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi,",
        "lead": "We want to rent the office in your listing.",
        "subject": "{address} office inquiry",
        "closing": "Thanks for the details.",
        "interjections": ("Short answer:", "Bottom line:", "Done,"),
    },
    {
        "id": "narrative",
        "name": "叙述铺陈",
        "reply": "先简单交代背景或来龙去脉，再说明诉求和问题，句子可以稍长但要有层次：可用 Here's where we are、The short version is 等自然过渡，不啰嗦。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "We've been comparing offices for our company, and yours came up in the search.",
        "subject": "Our search led us to {address}",
        "closing": "Thanks for reading our note.",
        "interjections": ("Here's the situation,", "To give you the full picture,", "The way I see it,"),
    },
    {
        "id": "check_first",
        "name": "先确认再答",
        "reply": "回答前先确认关键点：可用 Just to be sure、Quick check、Do you mean 等表达复述或核对，再给出答案或下一步，避免误解，但不重复对方整段话。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi,",
        "lead": "We'd like to check a couple of things about the office before we go ahead.",
        "subject": "Checking {address} before we move ahead",
        "closing": "Thanks for clearing that up.",
        "interjections": ("Just to be sure,", "Quick check,", "Before I answer,"),
    },
    {
        "id": "option_oriented",
        "name": "选项式沟通",
        "reply": "把选择摆清楚：可用 Either way works、Two options、Your call 等表达给出两个可行方向并说明我方偏好，不替对方做决定，也不堆成列表。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello,",
        "lead": "There are a couple of ways this could work for us, and we'd like to check the details first.",
        "subject": "Two ways to move forward on {address}",
        "closing": "Thanks for weighing in.",
        "interjections": ("Two options here:", "Either way,", "Your call,"),
    },
    {
        "id": "punctual",
        "name": "守时高效",
        "reply": "强调效率和明确时间点：可用 Quick update、By Friday、Once you confirm 等表达说明节奏，句子简短，不催促失礼，也不含糊其辞。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi,",
        "lead": "We're moving quickly on our office search and your listing is on our short list.",
        "subject": "Time-sensitive question about {address}",
        "closing": "Thanks for the quick reply.",
        "interjections": ("Quick update,", "On timing,", "Once you confirm,"),
    },
    {
        "id": "calm_reassuring",
        "name": "沉稳安抚",
        "reply": "语气平稳从容，让对方感到没有压力：可用 No rush、Take your time、All good 等表达，先安抚再提问，不制造紧迫感也不过度承诺。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi there,",
        "lead": "No rush on this, but we do have a few questions about your listing.",
        "subject": "No rush: a few questions about {address}",
        "closing": "Thanks, and no rush.",
        "interjections": ("Take your time,", "All good,", "No pressure,"),
    },
    {
        "id": "playful_light",
        "name": "轻松俏皮",
        "reply": "语气轻松带一点俏皮，但仍保持专业和尊重：可用 Funny enough、We promise、Fair point 等轻量表达，不开冒犯性玩笑，不拿金额和合同开玩笑。",
        "greeting": "Hey {name},",
        "greeting_plain": "Hey there,",
        "lead": "Your listing looks good, and we promise we'll keep this short.",
        "subject": "A quick hello about {address}",
        "closing": "Thanks a bunch!",
        "interjections": ("Funny enough,", "Fair point,", "We promise,"),
    },
    {
        "id": "old_school",
        "name": "老派书信",
        "reply": "使用偏传统、讲究的书信措辞：可用 We should be grateful if、We remain、Should you have 等完整句式，避免网络缩写和口语，语气客气而克制。",
        "greeting": "Dear {name},",
        "greeting_plain": "Dear Sir or Madam,",
        "lead": "We are writing to enquire about the office premises in your advertisement.",
        "subject": "Enquiry: {address}",
        "closing": "Many thanks for your consideration.",
        "interjections": ("Indeed,", "Allow me,", "Thank you,"),
    },
    {
        "id": "team_voice",
        "name": "团队口吻",
        "reply": "以团队口吻表达，强调我们一起在看这件事：可用 We've checked、On our side、Our team 等表达，自然带出协作感，不虚构团队成员或分工。",
        "greeting": "Hello {name},",
        "greeting_plain": "Hello there,",
        "lead": "A few of us are comparing office options, and your listing stood out.",
        "subject": "Our team's questions on {address}",
        "closing": "Thanks from all of us.",
        "interjections": ("As a team,", "On our side,", "We checked,"),
    },
    {
        "id": "decisive",
        "name": "果断明确",
        "reply": "直接给出明确结论和下一步：可用 Bottom line、Yes、That works、Here's what we need 等表达，避免模棱两可和多余铺垫，同时保持尊重。",
        "greeting": "Hi {name},",
        "greeting_plain": "Hi,",
        "lead": "We are interested in your office and want to confirm the essentials.",
        "subject": "{address}: availability and rent",
        "closing": "Thanks for confirming the basics.",
        "interjections": ("Bottom line:", "The short version:", "Here's what we need,"),
    },
)

# Effect-duplicate styles are merged into one canonical voice.  The original 30
# style ids remain valid (saved conversations and external keys keep resolving),
# but aliases share the canonical style's greeting, lead, requirement paragraph,
# subject, interjections and scenario wording instead of producing a near-copy.
MERGED_STYLES = {
    "no_frills": "concise",
    "decisive": "brisk",
    "enthusiastic": "upbeat",
    "steady_professional": "standard",
    "narrative": "context_first",
    "grateful": "warm_personal",
    "polite_request": "diplomatic",
    "thoughtful": "calm_reassuring",
}

_STYLE_FORMALITY = {
    "standard": "neutral",
    "formal": "formal",
    "concise": "neutral",
    "detailed": "neutral",
    "friendly": "casual",
    "upbeat": "casual",
    "reserved": "formal",
    "diplomatic": "formal",
    "direct_question": "casual",
    "context_first": "neutral",
    "casual_short": "casual",
    "warm_personal": "casual",
    "brisk": "casual",
    "plain_spoken": "casual",
    "neighborly": "casual",
    "old_school": "formal",
    "team_voice": "neutral",
    "option_oriented": "neutral",
    "punctual": "neutral",
    "check_first": "neutral",
    "calm_reassuring": "casual",
    "playful_light": "casual",
}

# Attach merge metadata without changing the 30 legacy ids exposed by STYLES.
_RAW_BY_ID = {style["id"]: dict(style) for style in STYLES}
for _alias, _canonical in MERGED_STYLES.items():
    _RAW_BY_ID[_canonical].setdefault("merged_aliases", []).append(_alias)
for _style_id, _entry in _RAW_BY_ID.items():
    _entry["canonical"] = MERGED_STYLES.get(_style_id, _style_id)
    _entry["formality"] = _STYLE_FORMALITY[_entry["canonical"]]
    _entry["merged_aliases"] = tuple(_entry.get("merged_aliases", ()))
STYLES = tuple(_RAW_BY_ID.values())
_BY_ID = _RAW_BY_ID
_CANONICAL_IDS = tuple(
    style["id"] for style in STYLES if style["id"] == style["canonical"]
)


def canonical_style_id(style_id):
    """Resolve a legacy/alias style id to its active canonical style id."""
    raw = _BY_ID.get(style_id or DEFAULT_STYLE, _BY_ID[DEFAULT_STYLE])
    return raw["canonical"]


def canonical_styles():
    """Return the effective styles after merging effect-duplicate aliases."""
    return tuple(_BY_ID[style_id] for style_id in _CANONICAL_IDS)


def canonical_style_ids():
    return _CANONICAL_IDS


def get_style(style_id):
    """Return the canonical style entry; unknown ids fall back to the default."""
    raw = _BY_ID.get(style_id or DEFAULT_STYLE, _BY_ID[DEFAULT_STYLE])
    return _BY_ID[raw["canonical"]]


def style_ids():
    """All 30 legacy style ids (kept stable for saved state and routing)."""
    return tuple(style["id"] for style in STYLES)


def style_formality(style_id):
    """Formality level of a style after canonical merge."""
    return get_style(style_id).get("formality", "neutral")


def style_interjections(style_id):
    """Optional natural discourse markers that fit one style."""
    return tuple(get_style(style_id).get("interjections") or ())


# Replies carry no recipient name, so the greeting comes from this override map
# instead of the opening greeting field. Each style may take a greeting that fits
# its tone; any style not listed here keeps the neutral default "Hello,".
_REPLY_GREETINGS = {
    "casual_short": "Hi,",
    "friendly": "Hi there,",
    "concise": "Hi,",
    "direct_question": "Hi,",
    "formal": "Dear Sir or Madam,",
    "warm_personal": "Hi there,",
    "brisk": "Hi,",
    "plain_spoken": "Hey,",
    "upbeat": "Hey,",
    "neighborly": "Hi there,",
    "no_frills": "Hi,",
    "check_first": "Hi,",
    "punctual": "Hi,",
    "calm_reassuring": "Hi there,",
    "playful_light": "Hey there,",
    "old_school": "Dear Sir or Madam,",
    "team_voice": "Hello there,",
    "decisive": "Hi,",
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
    """Map a stable key such as an account+customer pair to one canonical style.

    The same key always yields the same style so a single customer keeps one
    consistent voice across the whole conversation.  The 30-slot assignment is
    kept so merging alias ids does not silently change an existing contact's
    voice; an alias slot resolves to its canonical style.
    """
    normalized = str(key or "").strip().casefold()
    if not normalized:
        return DEFAULT_STYLE
    slot = STYLES[zlib.crc32(normalized.encode("utf-8")) % len(STYLES)]["id"]
    return canonical_style_id(slot)


def assigned_style(key, config=None):
    """Resolve the style for a conversation key, honoring the global switch."""
    return style_for_key(key) if variation_enabled(config) else DEFAULT_STYLE


def style_rule(style_id, intent=None, stage=None, active=(), formality=None, values=None):
    """Prompt fragment describing the current wording style.

    The style identity stays stable for the contact; when a stage or intent is
    supplied, situation-matched scenario expressions are appended as optional
    wording references (never as facts or mandatory text).
    """
    style = get_style(style_id)
    interjections = " / ".join(style.get("interjections") or ())
    rule = (
        "\n\n本轮邮件风格（只影响措辞与语气，不得改变业务规则、金额、事项状态、追问逻辑和 JSON 输出格式；"
        "金额、日期、链接、专有名词保持原样；回信用英文，问候语用 " + reply_greeting(style["id"]) + "）：\n- " + style["reply"]
        + "\n- 正式程度：" + style.get("formality", "neutral") + "。"
        + "\n- 语气词（可选，让语气更像真人）：可从 " + interjections + " 中选一个放在句首，每封最多一处，"
        "不要每封都用，也不要生硬堆砌。"
    )
    if stage or intent:
        from .scenario_library import scenario_rule
        rule += scenario_rule(
            style["id"], stage=stage, intent=intent, formality=formality or style.get("formality"),
            active=active, values=values,
        )
    return rule
