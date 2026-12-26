"""Explicit local/recovery modes disable external automation at its boundaries."""
from .runtime import current_runtime,has_context

MODES={'live','local_review','recovery'}


def mode(config=None):
    config=config if config is not None else current_runtime.config if has_context() else {}
    value=config.get('RENTAL_OPERATING_MODE','live')
    if value not in MODES:raise ValueError('RENTAL_OPERATING_MODE must be live, local_review or recovery')
    return value


def local_only(app=None):
    return mode(app.config if app is not None else None)!='live'


def require_remote(action,app=None):
    if local_only(app):raise RuntimeError('本地演练或恢复模式禁止'+action+'；可使用不发信的本地试运行')
