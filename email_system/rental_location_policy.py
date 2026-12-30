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
    if not text or commercial_required(): return text
    text=re.sub(r'(?i)\bavailable for a separate commercial tenancy\b','available to rent',text)
    text=_COMMERCIAL_ADDRESS_QUESTION.sub('',text)
    text=re.sub(r'\bcommercial\s+(?=office|offices|tenancy|space|premises\b)', '',text,flags=re.I)
    text=re.sub(r'[ \t]{2,}', ' ', text)
    text=re.sub(r'\n[ \t]*\n(?:[ \t]*\n)+','\n\n',text)
    return text.strip()


def current_location_policy(function):
    @wraps(function)
    def wrapped(*args,**kwargs):
        return render_location_policy(function(*args,**kwargs))
    return wrapped
