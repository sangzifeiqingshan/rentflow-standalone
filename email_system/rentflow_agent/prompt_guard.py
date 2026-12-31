"""Post-generation guard that keeps customer replies from reading like AI boilerplate.

The wording rules in reply_rules.CUSTOMER_WRITING_RULES try to prevent machine
phrases up front; this module is the last check before a reply is queued. On a hit
it asks the model to rewrite once, and if the phrasing survives it drops the pure
filler sentences. It never changes facts, numbers, links, questions, item states
or the JSON contract, and it never drops a valid reply because a rewrite failed.

The phrase list mirrors the blacklist in CUSTOMER_WRITING_RULES; keep both in sync.
tests/test_ai_style_guard.py locks the shared phrases.
"""

import json
import os
import re
from decimal import Decimal, InvalidOperation

import httpx

from .reply_rules import CUSTOMER_WRITING_RULES, clean_customer_reply
from .styles import DEFAULT_STYLE, get_style, reply_greeting, style_rule
from .scenario_library import find_scenario_issues, scenario_rule, workflow_situation

# Phrases that make a reply read machine-written. Used to flag, to drive the one
# rewrite pass, and to explain the warning in the log.
AI_BOILERPLATE_PHRASES = (
    "i hope this email finds you well",
    "i hope you're doing well",
    "i hope you are doing well",
    "i hope this helps",
    "i wanted to reach out",
    "just following up",
    "just wanted to follow up",
    "moreover",
    "furthermore",
    "additionally",
    "that being said",
    "please do not hesitate to",
    "feel free to reach out",
    "don't hesitate to reach out",
    "i look forward to hearing from you",
    "looking forward to hearing from you",
    "thank you for your prompt response",
    "i understand your concern",
    "as an ai",
    "certainly!",
    "sure!",
    "absolutely!",
    "great question",
    "i'd be happy to",
    "thanks for reaching out",
    "thanks for your patience",
    "touch base",
    "circle back",
    "at your earliest convenience",
    "it's worth noting that",
    "please note that",
    "i'm happy to help",
    "i'd be glad to",
    "let me know if you have any questions",
    "hope this helps",
    "希望对您有帮助",
    "期待您的回复",
    "如有任何问题欢迎随时联系",
    "期待与您进一步沟通",
    # Near-variants that show up in the same machine style as the phrases above.
    "would be glad to",
    "we'd be glad to",
    "excited about",
    "hope to hear from you",
    "a little context first",
    "as a quick note",
    "just wanted to",
    "thanks in advance",
    "if you have any questions",
    # A second batch of assistant-isms: politeness fillers, faux empathy and
    # connectives that betray a template.
    "i appreciate your patience",
    "thank you for your patience",
    "thank you for your understanding",
    "i completely understand",
    "please find attached",
    "rest assured",
    "in order to",
    "as per",
    "kindly",
    "i'd be delighted to",
    "we are thrilled",
    "no problem at all",
    "sure thing",
    "thank you for taking the time",
    "at your convenience",
    "if you need anything else",
    "feel free to contact me",
    "i appreciate you reaching out",
    "hope all is well",
    "i hope you are well",
    "i hope you're well",
    "i hope you're having a great day",
    "have a great day",
    # Self-descriptions as a machine/assistant are never allowed in customer mail.
    "automated email assistant",
    "automated assistant",
    "email assistant",
    "ai assistant",
    "virtual assistant",
    "chatbot",
    "automated system",
    "automatic reply",
    "auto-reply",
    "自动邮件助手",
    "自动助手",
    "自动回复",
    # Stiff template sentences removed from the live application replies.
    "your request for a call has been noted",
    "keep an eye out for our call",
    "for preferences we have not yet confirmed",
    "we have not supplied the exact business activity yet",
)

# A subset that only ever appears as pure filler. A sentence holding one of these
# can be dropped outright once its leftover content is trivial (see _is_droppable).
DELETABLE_PHRASES = (
    "期待您的回复",
    "如有任何问题欢迎随时联系",
    "i hope this email finds you well",
    "i hope you're doing well",
    "i hope you are doing well",
    "i hope this helps",
    "i wanted to reach out",
    "just following up",
    "just wanted to follow up",
    "please do not hesitate to",
    "please don't hesitate to",
    "feel free to reach out",
    "don't hesitate to reach out",
    "i look forward to hearing from you",
    "looking forward to hearing from you",
    "thank you for your prompt response",
    "as an ai",
    "great question",
    "i'd be happy to",
    "thanks for reaching out",
    "let me know if you have any questions",
    "hope this helps",
)

# Sentences that carry any business content are never removed.
_BUSINESS_KEYWORDS = (
    "rent", "lease", "office", "space", "bill", "video", "payment", "pay", "deposit",
    "guarantee", "compensate", "compensation", "link", "price", "available", "availability",
    "address", "floor", "area", "square", "sign", "door", "company", "month", "walkthrough",
)

_STOPWORDS = frozenset({
    "to", "the", "a", "an", "if", "you", "your", "us", "we", "it", "this", "that", "and",
    "or", "for", "of", "is", "are", "be", "do", "does", "not", "i", "as", "on", "in", "at",
    "with", "any", "anything", "know", "let", "reach", "out", "help",
})

_MAX_RESIDUAL_WORDS = 4
_MAX_REPLY_CHARS = 12000
# An in-place phrase removal can leave a short fragment that opens with a
# connector, such as "I'd be happy to help with the rent question." turning into
# "Help with the rent question." Such leftovers are dropped unless they carry a
# number, link or question.
_DANGLING_START = ("about", "help", "for", "on", "of", "to", "with", "regarding", "as", "at", "in")
_MAX_FRAGMENT_WORDS = 8
# Structural limits from CUSTOMER_WRITING_RULES that the guard also enforces.
_MAX_QUESTIONS = 2
_MAX_EXCLAMATIONS = 1
# Real business asks such as the door-sign question run to about 32 words, so the
# limit sits well above them and only catches runaway sentences.
_LONG_SENTENCE_WORDS = 40
_LONG_SENTENCE_BY_STYLE = {
    "detailed": 48, "formal": 44, "context_first": 46, "diplomatic": 44,
    "steady_professional": 44, "thoughtful": 44, "narrative": 46, "old_school": 46,
}

# These three only read like AI boilerplate when they open a sentence; the same
# words in the middle of a sentence are ordinary English. They stay in
# AI_BOILERPLATE_PHRASES so the shared blacklist is complete, but matching treats
# them separately.
_SENTENCE_START_PHRASES = ("moreover", "furthermore", "additionally")
_WORD_PHRASES = tuple(phrase for phrase in AI_BOILERPLATE_PHRASES if phrase not in _SENTENCE_START_PHRASES)
_HITS = re.compile(r"\b(" + "|".join(re.escape(phrase) for phrase in _WORD_PHRASES) + r")", re.I)
_LEADING_MARKER = re.compile(r"^\s*(moreover|furthermore|additionally)\b\s*[,;:]?\s*", re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_LIST_ITEM = re.compile(r"(?m)^\s*(?:[-*•·]|\d+[.)]|[（(]\s*\d+\s*[）)])\s")
_DASH = re.compile(r"—|–")
_QUESTION_MARK = re.compile(r"[?？]")
_EXCLAMATION = re.compile(r"[!！]")
# Chinese text is not sentence-split, so a removed phrase can leave a bare "。" behind.
_CJK_TAIL = re.compile(r"(?:\s|[，、；：])+([。！？])")
_PUNCT_ONLY = re.compile(r"^[\s,;:.!?，。！？；：、（）【】《》〈〉「」『』…·\-–—]*$")
# A reply opening that looks like a greeting line; used to keep the style greeting.
_GREETING_LINE = re.compile(
    r"^(?:hi|hey|hello|hello there|hi there|dear|good morning|good afternoon)\b[^\n]{0,48},", re.I,
)


def guard_enabled(config=None):
    """Read the guard switch from app config when given, otherwise the environment."""
    if config is not None and "MAIL_AI_STYLE_GUARD" in config:
        return bool(config["MAIL_AI_STYLE_GUARD"])
    return os.getenv("MAIL_AI_STYLE_GUARD", "true").lower() in ("1", "true", "yes", "on")


def find_ai_phrases(text):
    """Return the boilerplate phrases present in the text, in list order."""
    if not text:
        return []
    found = {match.group(1).casefold() for match in _HITS.finditer(text)}
    for paragraph in _paragraphs(text):
        for line in paragraph.split("\n"):
            for sentence in _sentences(line):
                marker = _LEADING_MARKER.match(sentence)
                if marker:
                    found.add(marker.group(1).casefold())
    return [phrase for phrase in AI_BOILERPLATE_PHRASES if phrase in found]


def _paragraphs(text):
    return re.split(r"\n\s*\n", (text or "").strip())


def _sentences(line):
    return [part.strip() for part in _SENTENCE_SPLIT.split(line.strip()) if part.strip()]


def _is_droppable(sentence):
    """True only for a sentence that is pure filler with no business content."""
    text = sentence.strip()
    if not text:
        return True
    lowered = text.casefold()
    if not any(phrase in lowered for phrase in DELETABLE_PHRASES):
        return False
    if re.search(r"[?？]|\d|http|www\.|@", text, re.I):
        return False
    residual = lowered
    for phrase in DELETABLE_PHRASES:
        residual = residual.replace(phrase, " ")
    if any(keyword in residual for keyword in _BUSINESS_KEYWORDS):
        return False
    # Only remove standalone greetings/filler, never a sentence with unknown facts.
    return not re.sub(r"[\s.,!，。！]+", "", residual)


def _dangling_fragment(sentence):
    """True for a short leftover that starts with a connector and reads broken."""
    word = re.match(r"[A-Za-z']+", sentence or "")
    if not word or word.group(0).casefold() not in _DANGLING_START:
        return False
    if re.search(r"[?？0-9@]|http", sentence, re.I):
        return False
    return len(sentence.split()) <= _MAX_FRAGMENT_WORDS


def _tidy_sentence(text):
    """Repair spacing and stray punctuation left behind by phrase removal."""
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"[,;:]\s*[,;:]+", ",", text)
    text = re.sub(r"\s*[,;:]\s*([.!?])", r"\1", text)
    text = re.sub(r"\s+([,.;!?])", r"\1", text)
    text = _CJK_TAIL.sub(r"\1", text)
    text = re.sub(r"(?m)^\s*[,;:，。！？；：、]+\s*", "", text)
    text = text.strip()
    if not text or _PUNCT_ONLY.match(text):
        return ""
    return text[0].upper() + text[1:] if text[0].islower() else text


def strip_boilerplate_sentences(text):
    """Drop pure filler sentences and scrub leftover phrases.

    Returns the cleaned text and the sentences that were removed. Sentences that
    carry a fact, number, link or question keep their wording except for a matched
    boilerplate phrase inside them, which is deleted in place.
    """
    removed = []
    kept_paragraphs = []
    for paragraph in _paragraphs(text):
        kept_lines = []
        for line in paragraph.split("\n"):
            if not line.strip():
                continue
            kept = []
            for sentence in _sentences(line):
                if _is_droppable(sentence):
                    removed.append(sentence)
                    continue
                # A blacklisted phrase embedded in a business sentence may carry
                # negation or a condition. Keep the entire sentence as fallback.
                cleaned = sentence.strip()
                if cleaned:
                    kept.append(cleaned)
            joined = " ".join(kept)
            if joined:
                kept_lines.append(joined)
        if kept_lines:
            kept_paragraphs.append("\n".join(kept_lines))
    return "\n\n".join(kept_paragraphs).strip(), removed


def _leading_greeting(text):
    """Return the greeting line a reply opens with, or an empty string."""
    first = (text or "").lstrip().split("\n", 1)[0].strip()
    return first if _GREETING_LINE.match(first) else ""


_NUMBER = re.compile(r"[0-9]+(?:[,.][0-9]+)*")
_LINK = re.compile(r"(?:https?://|www\.)\S+|[^\s,;:()<>]+@[^\s,;:()<>]+", re.I)


def _fact_tokens(text):
    """Numbers and links a reply states, with thousands separators normalized."""
    body = text or ""
    numbers = set()
    for match in _NUMBER.finditer(body):
        token = match.group(0)
        try:
            normalized = format(Decimal(token.replace(',', '')).normalize(), 'f')
        except InvalidOperation:
            normalized = token  # Preserve IP addresses / formatted phone numbers verbatim.
        numbers.add(normalized)
    links = {match.group(0).rstrip(".,)") for match in _LINK.finditer(body)}
    return {"numbers": numbers, "links": links}


def _missing_facts(draft, candidate):
    """Facts the draft stated that the candidate dropped.

    A rewrite that loses a number, a link or the only question is not usable: the
    documented contract is that the guard never changes facts or questions.
    """
    wanted = _fact_tokens(draft)
    kept = _fact_tokens(candidate)
    missing = [f"number {number}" for number in sorted(wanted["numbers"] ^ kept["numbers"])]
    missing += [f"changed link {link}" for link in sorted(wanted["links"] ^ kept["links"])]
    if draft and candidate and not _QUESTION_MARK.search(candidate) and _QUESTION_MARK.search(draft):
        missing.append("question")
    return missing


def _wording_signature(text):
    """Conservative equivalence: preserve every substantive word in order.

    A model cannot certify its own rewrite. Accept only filler removal and
    punctuation/spacing changes; otherwise keep the supported draft.
    """
    cleaned, _ = strip_boilerplate_sentences(text)
    cleaned = clean_structure(cleaned)
    return re.findall(r"[\w]+(?:[.'’][\w]+)*|[$€£%+−–\-/<>]|[?？]", cleaned.casefold())


def _align_greeting(text, greeting, had_greeting):
    """Keep the style's greeting on a reply that already opened with a greeting line.

    The rewrite pass runs on model output, so the style greeting is restored here
    instead of relying on the model to copy it.
    """
    if not had_greeting:
        return text
    body = text.lstrip()
    first_line, separator, rest = body.partition("\n")
    if _GREETING_LINE.match(first_line.strip()):
        return greeting + separator + rest if separator else greeting
    return greeting + "\n\n" + body if body else greeting


def find_style_issues(text, style_id=DEFAULT_STYLE):
    """Return the structural rule breaches in one reply.

    The wording rules also cap questions and forbid lists, dashes and extra
    exclamation marks; the guard checks those here so the prompt is not the only
    place they are enforced.
    """
    body = text or ""
    issues = []
    if _LIST_ITEM.search(body):
        issues.append("list")
    if _DASH.search(body):
        issues.append("dash")
    if len(_QUESTION_MARK.findall(body)) > _MAX_QUESTIONS:
        issues.append("questions")
    if len(_EXCLAMATION.findall(body)) > _MAX_EXCLAMATIONS:
        issues.append("exclamations")
    limit = _LONG_SENTENCE_BY_STYLE.get(get_style(style_id)["id"], _LONG_SENTENCE_WORDS)
    if max((len(sentence.split()) for sentence in _sentences(body)), default=0) > limit:
        issues.append("long_sentence")
    return issues


def _flatten_bullets(text):
    """Turn bullet or numbered list lines into one flowing sentence."""
    output = []
    pending = []

    def flush():
        if not pending:
            return
        joined = pending[0] if len(pending) == 1 else ", ".join(pending[:-1]) + " and " + pending[-1]
        if output and output[-1].rstrip().endswith((":", "：", "；", ";")):
            output[-1] = output[-1].rstrip() + " " + joined
        else:
            output.append(joined)
        if output[-1][-1] not in ".!?":
            output[-1] += "."
        pending.clear()

    for line in (text or "").split("\n"):
        if _LIST_ITEM.match(line) and line.strip():
            item = _LIST_ITEM.sub("", line, count=1).strip().rstrip(";；,，")
            if item:
                pending.append(item)
            continue
        flush()
        output.append(line)
    flush()
    return "\n".join(output)


def _soften_dashes(text):
    """Replace sentence dashes with commas; digit ranges keep their en dash."""
    text = re.sub(r"\s*—\s*", ", ", text or "")
    text = re.sub(r"\s+–\s+", ", ", text)
    text = re.sub(r"(?<!\d)\s+-\s+(?!\d)", ", ", text)
    text = re.sub(r",\s*,", ",", text)
    return text


def _limit_exclamations(text):
    """Keep the final exclamation mark and turn the earlier ones into full stops."""
    body = text or ""
    matches = list(_EXCLAMATION.finditer(body))
    if len(matches) <= _MAX_EXCLAMATIONS:
        return body
    keep = matches[-1].start()
    parts, cursor = [], 0
    for match in matches:
        parts.append(body[cursor:match.start()])
        parts.append(match.group(0) if match.start() == keep else ".")
        cursor = match.end()
    parts.append(body[cursor:])
    return "".join(parts)


def clean_structure(text):
    """Apply the deterministic structural repairs the guard can make on its own."""
    text = _limit_exclamations(_soften_dashes(_flatten_bullets(text)))
    paragraphs = []
    for paragraph in _paragraphs(text):
        lines = [line for line in (_tidy_sentence(part) for part in paragraph.split("\n")) if line]
        if lines:
            paragraphs.append("\n".join(lines))
    return "\n\n".join(paragraphs).strip()


def audit(text):
    """Summarize the AI-style signals of one reply for tools and tests."""
    sentences = _sentences(text or "")
    lengths = [len(sentence.split()) for sentence in sentences] or [0]
    return {
        "hits": find_ai_phrases(text),
        "sentences": len(sentences),
        "longest_words": max(lengths),
        "exclamations": (text or "").count("!"),
        "questions": (text or "").count("?") + (text or "").count("？"),
        "has_dash": bool(_DASH.search(text or "")),
        "has_list": bool(_LIST_ITEM.search(text or "")),
    }


def guard_note(report):
    """One short Chinese line describing what the guard did with one reply.

    The auto-reply log pages store the full report in evidence_json; this turns it
    into a label an operator can read. An empty string means the guard never ran
    for that message.
    """
    if not isinstance(report, dict):
        return ""
    hits = report.get("hits") or []
    issues = report.get("issues") or []
    stripped = report.get("stripped") or []
    if report.get("rewritten"):
        action = "已让模型改写"
    elif stripped:
        action = "已删除纯客套句"
    elif hits or issues:
        action = "发现问题但保留原稿"
    else:
        action = "未发现问题"
    parts = []
    if hits:
        parts.append(f"原稿命中套话 {len(hits)} 处")
    if issues:
        parts.append(f"结构问题 {len(issues)} 项")
    if stripped:
        parts.append(f"删除 {len(stripped)} 句")
    if (report.get("final_hits") or []) or (report.get("final_issues") or []):
        parts.append("清理后仍有残留")
    return "去 AI 味护栏：" + action + (f"（{'，'.join(parts)}）" if parts else "")


_REWRITE_SYSTEM = (
    "You are revising one outgoing customer email so it does not read like AI wrote it. "
    "Rewrite only the wording: keep every fact, number, link and question exactly, keep the "
    "same meaning, action and audience, and add no new facts, numbers or promises. Keep the "
    "email to 2 to 4 short sentences, at most two questions, no bullet lists, no em dash and at "
    "most one '!'. Answer in English and keep the greeting line the draft already has. "
    "Sound like a real operations person typing a quick reply: contractions are fine, vary "
    "sentence length, and allow at most one casual opener from the style. "
    "Remove these boilerplate patterns: "
)


def guard_reply(model, reply, inbound, state, style_id=DEFAULT_STYLE):
    """Rewrite or trim one customer reply when it contains AI boilerplate.

    Returns the guarded reply and a report dict. Any model failure falls back to the
    deterministic trim so a valid business reply is never lost.
    """
    report = {"enabled": True, "hits": [], "issues": [], "rewritten": False, "stripped": [],
              "final_hits": [], "final_issues": [], "lost_facts": []}
    text = (reply or "").strip()
    if not text:
        return reply, report
    greeting = reply_greeting(style_id)
    had_greeting = bool(_leading_greeting(text))
    hits = find_ai_phrases(text)
    issues = find_style_issues(text, style_id)
    scenario_issues = find_scenario_issues(text, state, inbound, style_id=style_id, drop_current=True)
    repetition = [code for code in scenario_issues if code in ("repeated_opening", "repeated_closing")]
    scenario_issues = [code for code in scenario_issues if code not in ("repeated_opening", "repeated_closing")]
    issues = list(dict.fromkeys([*issues, *scenario_issues]))
    report["hits"] = hits
    report["issues"] = issues
    report["scenario_issues"] = scenario_issues
    report["repetition_issues"] = repetition
    report["greeting"] = greeting
    if not hits and not issues:
        return text, report

    candidate = ""
    try:
        situation = workflow_situation(
            (state or {}).get("statuses", {}), (state or {}).get("facts", {}), inbound)
        generated = model.complete([
            {"role": "system", "content": (
                _REWRITE_SYSTEM + "; ".join(hits) + ".\n"
                "Also fix these rule issues without changing facts: " + ", ".join(issues) + ".\n"
                "Return JSON with one nonempty string field reply only."
                + CUSTOMER_WRITING_RULES + style_rule(style_id, intent=situation["intent"],
                                                      stage=situation["stage"], active=situation["active"])
                + scenario_rule(style_id, stage=situation["stage"], intent=situation["intent"],
                                active=situation["active"], values=None, limit=3)
            )},
            {"role": "user", "content": json.dumps(
                {"reply": text, "hits": hits, "issues": issues, "greeting": greeting,
                 "incoming": inbound, "previous_emails": [
                     turn.get("text", "") for turn in ((state or {}).get("history") or [])
                     if turn.get("speaker") == "assistant"][-2:]}, ensure_ascii=False)},
        ])
        raw = generated.get("reply") if isinstance(generated, dict) else None
        if isinstance(raw, str) and raw.strip():
            candidate = _align_greeting(clean_customer_reply(raw), greeting, had_greeting)
    except (RuntimeError, ValueError, OSError, httpx.HTTPError):
        candidate = ""

    lost = _missing_facts(text, candidate) if candidate else []
    equivalent = _wording_signature(text) == _wording_signature(candidate) if candidate else False
    if candidate and not equivalent:
        lost.append('substantive wording changed')
    report["lost_facts"] = lost
    candidate_issues = find_style_issues(candidate, style_id) if candidate else []
    candidate_scenario = find_scenario_issues(candidate, state, inbound, style_id=style_id, drop_current=True) if candidate else []
    if (candidate and len(candidate) <= _MAX_REPLY_CHARS and not lost
            and equivalent
            and not find_ai_phrases(candidate)
            and not candidate_issues and not candidate_scenario):
        report["rewritten"] = True
        report["greeting_kept"] = bool(had_greeting) and _leading_greeting(candidate) == greeting
        return candidate, report

    # Trim the draft, not the rejected rewrite: the draft carries the real facts.
    trimmed, removed = strip_boilerplate_sentences(text)
    trimmed = _align_greeting(clean_structure(trimmed), greeting, had_greeting)
    if _missing_facts(text, trimmed):
        trimmed, removed = text, []
    report["stripped"] = removed
    report["final_hits"] = find_ai_phrases(trimmed)
    report["final_issues"] = list(dict.fromkeys([
        *find_style_issues(trimmed, style_id),
        *find_scenario_issues(trimmed, state, inbound, style_id=style_id, drop_current=True),
    ]))
    return (trimmed or text), report


def sanitize_live_reply(text):
    """Deterministic guard for the live application path (no model rewrite).

    Audits the outgoing text against the shared AI-boilerplate blacklist and
    structural writing rules, drops pure filler sentences and softens lists,
    dashes and repeated exclamation marks. Returns the cleaned text and report.
    """
    original = str(text or "")
    report = audit(original)
    cleaned = original
    removed = []
    if report.get("hits"):
        candidate, removed = strip_boilerplate_sentences(original)
        if candidate.strip():
            cleaned = candidate
    if report.get("has_list") or report.get("has_dash") or report.get("exclamations", 0) > 1:
        candidate = clean_structure(cleaned)
        if candidate.strip():
            cleaned = candidate
    final = audit(cleaned)
    report.update(cleaned=cleaned != original, stripped=removed,
                  final_hits=final.get("hits", []), final_has_dash=final.get("has_dash", False),
                  final_has_list=final.get("has_list", False))
    return cleaned, report
