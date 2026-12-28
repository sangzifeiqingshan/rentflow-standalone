"""Native Starlette responses and request-bound state for FastAPI handlers.

The worker runtime never owns HTTP state. Request data is parsed by Starlette
before synchronous database/business work is executed in its worker thread.
"""
from functools import wraps
from io import BytesIO
import inspect
from typing import Any
import json
from urllib.parse import urlencode, quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, FileResponse, StreamingResponse, Response
from starlette.concurrency import run_in_threadpool
from werkzeug.local import LocalProxy

from .runtime import active_scope

request = LocalProxy(lambda: active_scope().http)
session = LocalProxy(lambda: active_scope().http.session)
ROUTE_PATHS = {}


def machine_endpoint(path):
    """Exact machine boundaries shared by early auth and browser CSRF policy."""
    return path.startswith(('/api/integrations/', '/api/v1/integrations/')) or path == '/api/v1/rental-execution/receipts'


def has_request_context():
    try:
        return active_scope().http is not None
    except RuntimeError:
        return False


def abort(code, description=None):
    raise HTTPException(code, description or '请求无法完成')


def jsonify(*args, **kwargs):
    return JSONResponse(kwargs if kwargs else args[0] if len(args) == 1 else list(args))


def redirect(location, code=302):
    return RedirectResponse(str(location), status_code=code)


def flash(message, category='message'):
    session.setdefault('_messages', []).append((category, str(message)))


def get_flashed_messages(with_categories=False):
    messages = session.pop('_messages', [])
    return messages if with_categories else [item[1] for item in messages]


def url_for(endpoint, **values):
    name = endpoint.removeprefix('main.')
    if name == 'static':
        path = '/static/' + quote(str(values.pop('filename')), safe='/')
    else:
        path = ROUTE_PATHS[name]
        import re
        for match in list(re.finditer(r'\{(\w+)(?::(\w+))?\}', path)):
            key, converter = match.groups()
            path = path.replace(match.group(), quote(str(values.pop(key)), safe='/' if converter == 'path' else ''))
    values.pop('_external', None)
    if values:
        path += '?' + urlencode({k: v for k, v in values.items() if v is not None}, doseq=True)
    return path


def send_file(source, as_attachment=False, download_name=None, mimetype=None, **_kwargs):
    if hasattr(source, 'read'):
        source.seek(0)
        def chunks():
            try:
                while block := source.read(65536):
                    yield block
            finally:
                source.close()
        response = StreamingResponse(chunks(), media_type=mimetype)
        if as_attachment and download_name:
            response.headers['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(download_name)
        return response
    return FileResponse(source, filename=download_name if as_attachment else None, media_type=mimetype)


def response_from(value):
    status, headers = None, {}
    if isinstance(value, tuple):
        value, *extra = value
        if extra:
            status = extra[0]
        if len(extra) > 1:
            headers = extra[1]
    if not isinstance(value, Response):
        value = JSONResponse(value) if isinstance(value, (dict, list)) else Response(str(value), media_type='text/html')
    if status is not None:
        value.status_code = status
    value.headers.update(headers)
    return value


def http_endpoint(view):
    """Bind one synchronous business handler as a native FastAPI endpoint."""
    async def endpoint(request: Request, **_path_values):
        return await request.app.state.execute_handler(view, request)
    endpoint.__name__ = view.__name__
    parameters = [inspect.Parameter('request', inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Request)]
    for p in inspect.signature(view).parameters.values():
        parameters.append(inspect.Parameter(p.name, inspect.Parameter.KEYWORD_ONLY, annotation=p.annotation if p.annotation is not inspect.Parameter.empty else Any))
    endpoint.__signature__ = inspect.Signature(parameters)
    return endpoint
