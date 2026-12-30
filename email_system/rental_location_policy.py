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


def render_location_policy(text):
    """Also covers old queued drafts and sentences supplied by the style library."""
    if not text or commercial_required(): return text
    text=re.sub(r'(?:Could you confirm (?:that )?(?:this|the office) is|Is (?:this|the office|the space)(?: located)? (?:at|in)?|Just to check, is this)\s*(?:an? )?commercial (?:premises(?:/address| address)?|address|district|area)\?', '',text,flags=re.I)
    text=re.sub(r'\bcommercial\s+(?=office|offices|tenancy|space|premises\b)', '',text,flags=re.I)
    return re.sub(r'\n[ \t]*\n(?:[ \t]*\n)+','\n\n',text).strip()


def current_location_policy(function):
    @wraps(function)
    def wrapped(*args,**kwargs):
        return render_location_policy(function(*args,**kwargs))
    return wrapped
