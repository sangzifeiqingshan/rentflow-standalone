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
        "We sell on Amazon — it's an Amazon marketplace e-commerce business.",
        "We're an Amazon marketplace e-commerce business selling on Amazon.",
        'We run an Amazon marketplace e-commerce business.',
    ),
}

_CALLBACK_VARIANTS = {
    'formal': (
        'We will reach out to you by phone later, so please keep an eye on your phone.',
        'We will contact you by phone in due course; please watch for our call.',
    ),
    'neutral': (
        "We'll reach out to you later — please keep an eye on your phone.",
        "We'll give you a call later, so please watch for our call.",
    ),
    'casual': (
        "We'll reach out to you later — keep an eye on your phone.",
        "We'll call you later, so keep an eye out for our call.",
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


def callback_sentence(style_id='standard', salt=''):
    """Natural wording: we will contact the sender later; no number or time promised."""
    formality = style_formality(style_id)
    variants = _CALLBACK_VARIANTS.get(formality, _CALLBACK_VARIANTS['neutral'])
    return style_variant(style_id, variants, salt='callback|' + str(salt or ''))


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
