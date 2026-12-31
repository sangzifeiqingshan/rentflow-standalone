"""Operator-confirmed public business wording and phone follow-up phrasing.

The company archive stores the Chinese display value 亚马逊平台电商. Outgoing
mail is English, so known values are rendered with natural, style-aware wording
instead of pasting the raw field into a sentence. Unknown/blank archive values
fall back to the confirmed business instead of ever printing "未登记".
"""
import re

from .rentflow_agent.styles import style_formality, style_variant

CANONICAL_BUSINESS = '亚马逊平台电商'
_PENDING_VALUES = {'', '未登记', '未登记。', '未知', '暂无', 'n/a', 'na', '-', '—'}
_AMAZON = re.compile(r'亚马逊|amazon|跨境电商|cross[- ]?border\s*e-?commerce|marketplace\s*e-?commerce|e-?commerce|电商', re.I)
_CJK = re.compile(r'[\u4e00-\u9fff]')

_BUSINESS_VARIANTS = {
    'formal': (
        'We operate an Amazon marketplace e-commerce business.',
        'Our business is Amazon marketplace e-commerce.',
        'We run an e-commerce business selling on Amazon.',
    ),
    'neutral': (
        'We run an Amazon marketplace e-commerce business.',
        'We sell on Amazon, so our business is Amazon marketplace e-commerce.',
        'Our business is Amazon marketplace e-commerce, selling on Amazon.',
    ),
    'casual': (
        "We sell on Amazon, so it's an Amazon marketplace e-commerce business.",
        "We're an Amazon marketplace e-commerce business selling on Amazon.",
        'We run an Amazon marketplace e-commerce business.',
    ),
}

_CALLBACK_VARIANTS = {
    'formal': (
        'We can arrange a call and will follow up to confirm a suitable time. Please send a couple of times that work for you, or we can continue by email in the meantime.',
        'We are able to arrange a call and will follow up to confirm a time. Let us know a couple of times that suit you, or we can keep going by email in the meantime.',
        'We can set up a call and will follow up to agree a time. Please share a couple of times that suit you, or we can continue in writing.',
    ),
    'neutral': (
        'We can arrange a call and will follow up to confirm a time. Let us know a couple of times that suit you, or we can keep going by email in the meantime.',
        "Happy to arrange a call. We'll follow up to set up a time, or you can send a couple of times that work for you. Email works too in the meantime.",
        'We can set up a call and will follow up to pick a time. Send a couple of times that suit you, or we can keep going by email.',
    ),
    'casual': (
        "We can set up a call and will follow up to pick a time. Send a couple of times that suit you, or we can keep going by email.",
        "Happy to talk. We'll follow up to arrange a time, or let us know a couple of times that work for you. We can keep going by email too.",
        "We'll follow up to arrange a call at a time that works for you. Tell us a couple of times that suit you, or we can keep going by email.",
    ),
}

_HANDLER_VARIANTS = {
    'formal': (
        'We handle this rental enquiry for our company by email. Please send the terms, '
        'questions or application instructions here so we can continue in writing.',
        'We are handling this rental enquiry for our company by email. Please send the terms, '
        'questions or application instructions here so we can continue in writing.',
    ),
    'neutral': (
        'We handle this rental enquiry for our company by email. Please send the terms, '
        'questions or application instructions here so we can continue in writing.',
        "We're handling this rental enquiry for our company by email. Please send the terms, "
        'questions or application instructions here so we can continue in writing.',
    ),
    'casual': (
        'We handle this rental enquiry for our company by email. Send the terms, questions or '
        'application instructions here and we can keep going in writing.',
        "We're handling this rental enquiry for our company by email. Send the terms, questions or "
        'application instructions here and we can keep going in writing.',
    ),
}


def normalize_business(value):
    """Return the confirmed display value; blank/未登记 is never shown as-is."""
    text = str(value or '').strip()
    if text.casefold() in _PENDING_VALUES or text in _PENDING_VALUES:
        return CANONICAL_BUSINESS
    return text


def is_amazon_business(value):
    return bool(_AMAZON.search(normalize_business(value)))


def business_sentence(value, style_id='standard', salt=''):
    """One natural English sentence stating the business activity."""
    text = normalize_business(value)
    if _AMAZON.search(text):
        formality = style_formality(style_id)
        variants = _BUSINESS_VARIANTS.get(formality, _BUSINESS_VARIANTS['neutral'])
        return style_variant(style_id, variants, salt='business|' + str(salt or ''))
    if _CJK.search(text):
        # Never paste an untranslated Chinese archive value into an English reply.
        return ''
    return 'Our business activity is ' + text + '.'


def callback_sentence(style_id='standard', salt='', avoid_texts=()):
    """Natural wording: we can arrange a call and follow up; no number or specific time promised."""
    formality = style_formality(style_id)
    variants = _CALLBACK_VARIANTS.get(formality, _CALLBACK_VARIANTS['neutral'])
    if avoid_texts:
        return _pick_variant(style_id, variants, 'callback|' + str(salt or ''), avoid_texts)
    return style_variant(style_id, variants, salt='callback|' + str(salt or ''))


def _pick_variant(style_id, variants, salt, avoid_texts=()):
    """Deterministic variant that skips wording already used in this thread."""
    import zlib
    from .rentflow_agent.styles import get_style
    variants = tuple(variants)
    if not variants:
        return ''
    if len(variants) == 1:
        return variants[0]
    key = f"{get_style(style_id)['id']}|{salt}"
    start = zlib.crc32(key.encode('utf-8')) % len(variants)
    avoid = [' '.join(str(text).split()).casefold() for text in avoid_texts or () if str(text or '').strip()]
    for offset in range(len(variants)):
        candidate = variants[(start + offset) % len(variants)]
        norm = ' '.join(candidate.split()).casefold()
        if not any(norm in prior for prior in avoid):
            return candidate
    return variants[start]


def handler_sentence(style_id='standard', salt=''):
    """Answer as the company/representative handling the rental enquiry by email.

    Never describes the sender as an automated assistant, bot or AI, and never
    claims to be a human person or promises a human handoff.
    """
    formality = style_formality(style_id)
    variants = _HANDLER_VARIANTS.get(formality, _HANDLER_VARIANTS['neutral'])
    return style_variant(style_id, variants, salt='handler|' + str(salt or ''))


def contact_name(preferences):
    """Global public contact person, never the legal representative."""
    preferences = preferences if isinstance(preferences, dict) else {}
    profile = preferences.get('company_profile') if isinstance(preferences.get('company_profile'), dict) else {}
    for source, key in ((profile, 'contact_name'), (preferences, 'tenant_contact_name')):
        value = source.get(key) if isinstance(source, dict) else ''
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def with_signature(reply, name):
    """Append one professional sign-off with the configured contact person."""
    text = str(reply or '').rstrip()
    if not text or not name:
        return reply
    if re.search(r'(?im)^\s*(?:best regards|kind regards|regards|sincerely|thanks|thank you)[,.]?\s*$', text) and name.casefold() in text.casefold():
        return reply
    return text + '\n\nBest regards,\n' + name
