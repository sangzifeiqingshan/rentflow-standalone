"""Current search policy: an independent office, with no commercial-area requirement."""
import os
import re
from functools import wraps


def commercial_required():
    from .runtime import current_runtime, has_context
    if has_context(): return bool(current_runtime.config.get('RENTAL_REQUIRE_COMMERCIAL_ADDRESS',False))
    return os.getenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS','false').lower() in {'true','1','yes','on'}


def active_field(field):
    return field!='commercial_address' or commercial_required()


# Questions that ask the sender to confirm a commercial address/premises/district.
# The current search policy does not require one, so they must never be sent or
# shown from saved drafts.
_COMMERCIAL_ADDRESS_QUESTION = re.compile(
    r'(?i)(?:Could you confirm(?:\s+that)?|Can you confirm(?:\s+that)?|Please confirm(?:\s+that)?|'
    r'Just to check,\s*is|Is)\s+'
    r'(?:this|the office|the space|it)'
    r'(?:\s+is)?(?:\s+located)?(?:\s+(?:at|in))?\s+'
    r'(?:an?\s+)?commercial\s+'
    r'(?:premises(?:\s*/\s*address|\s+address)?|address|district|area|location)\s*\?'
)


def render_location_policy(text):
    """Also covers old queued drafts, saved replies and style-library sentences."""
    if not text: return text
    text=render_handler_identity(text)
    if commercial_required(): return text
    text=re.sub(r'(?i)\bavailable for a separate commercial tenancy\b','available to rent',text)
    text=_COMMERCIAL_ADDRESS_QUESTION.sub('',text)
    text=re.sub(r'\bcommercial\s+(?=office|offices|tenancy|space|premises\b)', '',text,flags=re.I)
    text=re.sub(r'[ \t]{2,}', ' ', text)
    text=re.sub(r'\n[ \t]*\n(?:[ \t]*\n)+','\n\n',text)
    return text.strip()


# Old drafts, queued mails and saved replies introduced the sender as an
# "automated email assistant". Outgoing mail must speak as the company/handler.
_MACHINE_SELF_REFERENCE = re.compile(
    r'(?i)\b(?:automated\s+(?:email\s+)?assistant|automated\s+assistant|email\s+assistant|'
    r'(?:ai|virtual)\s+assistant|automated\s+(?:emails?|system|service|reply)|auto[- ]?reply|'
    r'chatbot|bot|robot)\b|自动(?:邮件)?助手|自动回复|机器人'
)
_HANDLER_REWRITES = (
    (re.compile(r'(?i)\bYes,\s*this is an automated assistant handling our rental enquiries about ([^.]+?) by email\.'),
     r'Yes, we handle this rental enquiry about \1 for our company by email.'),
    (re.compile(r'(?i)\bThese emails about ([^.]+?) are handled by an automated assistant\.'),
     r'We handle this rental enquiry about \1 for our company by email.'),
    (re.compile(r'(?i)\bYes,\s*these emails are handled by an automated assistant\.'),
     'Yes, we handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bThis mailbox is handled by an automated assistant\.'),
     'We handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bWe handle rental enquiries through this automated email assistant\.'),
     'We handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bOur rental enquiries are handled by this automated email assistant\.'),
     'We handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bThis automated email assistant handles our rental enquiries\.'),
     'We handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bThis is our automated email assistant handling rental enquiries\.'),
     'We handle this rental enquiry for our company by email.'),
    (re.compile(r'(?i)\bThis is an automated email assistant\.'),
     'We handle this rental enquiry for our company by email.'),
)


def render_handler_identity(text):
    """Rewrite legacy assistant self-descriptions into company/handler wording.

    Idempotent and only changes sentences that describe the sender as an
    automated assistant/bot/AI. Other business content is preserved.
    """
    if not text or not _MACHINE_SELF_REFERENCE.search(text):
        return text
    cleaned = text
    for pattern, replacement in _HANDLER_REWRITES:
        cleaned = pattern.sub(replacement, cleaned)
    if _MACHINE_SELF_REFERENCE.search(cleaned):
        paragraphs = []
        for paragraph in cleaned.split('\n\n'):
            kept_lines = []
            for line in paragraph.split('\n'):
                sentences = re.split(r'(?<=[.!?])\s+', line)
                kept = [s for s in sentences if s.strip() and not _MACHINE_SELF_REFERENCE.search(s)]
                if kept:
                    kept_lines.append(' '.join(kept))
            if kept_lines:
                paragraphs.append('\n'.join(kept_lines))
        cleaned = '\n\n'.join(paragraphs).strip()
        body = re.sub(
            r'(?i)^(?:hi|hey|hello|hello there|hi there|dear|good morning|good afternoon)\b[^\n]{0,48},?\s*',
            '', cleaned, count=1).strip()
        if not body:
            cleaned = (cleaned + '\n\n' if cleaned else '') + (
                'We handle this rental enquiry for our company by email.')
    return cleaned


def current_location_policy(function):
    @wraps(function)
    def wrapped(*args,**kwargs):
        return render_location_policy(function(*args,**kwargs))
    return wrapped
