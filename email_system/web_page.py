"""JSON page contracts for Vue. HTML contract rendering is test-only."""
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .runtime import current_runtime
from .http_api import get_flashed_messages, jsonify, request, session
from .security import csrf_token

PRIVATE = {'password', 'encrypted_password', 'secret_key', 'credential_key', 'llm_api_key',
           'integration_api_key', 'admin_password', 'smtp_password', 'imap_password'}


def public_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, Decimal, Path)):
        return str(value)
    if isinstance(value, dict) or hasattr(value, 'keys'):
        return {str(key): public_value(value[key]) for key in value.keys()
                if str(key).casefold() not in PRIVATE and not str(key).casefold().endswith('_secret')}
    if isinstance(value, (list, tuple, set)):
        return [public_value(item) for item in value]
    raise TypeError(f'Unsupported page data type: {type(value).__name__}')


def render_page(template, **context):
    if request.contract_renderer is not None and not request.page_json:
        return request.contract_renderer(template, context)
    from .operating_mode import mode
    from .rental_autonomy import enabled as autonomous
    return jsonify(page=template.removesuffix('.html'), data=public_value(context),automation_enabled=autonomous(),operating_mode=mode(current_runtime.config),
                   demo=bool(current_runtime.config.get('DEMO_MODE')),
                   authenticated=bool(session.get('authenticated')), csrf_token=csrf_token(),
                   messages=get_flashed_messages(with_categories=True))
