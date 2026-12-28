"""Native FastAPI HTTP entrypoint; no WSGI application or Flask dependency."""
from pathlib import Path
from types import SimpleNamespace
import secrets

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from email_system.sessions import BrowserSessionMiddleware
from werkzeug.datastructures import MultiDict, FileStorage
from werkzeug.exceptions import RequestEntityTooLarge

from email_system.http_api import ROUTE_PATHS, response_from


def create_app(test_config=None, *, runtime=None, contract_renderer=None):
    from email_system import create_app as create_runtime
    from email_system import routes
    from email_system.intent_api import router as intent_router, MAX_UPLOAD_BYTES
    from fastapi.routing import APIRoute
    config = dict(test_config or {})
    config['START_WORKER']=False
    config.setdefault('QUEUE_BACKEND','celery')
    engine = runtime or create_runtime(config)
    if contract_renderer is not None and not engine.config.get('TESTING'):
        raise RuntimeError('HTML contract renderer is restricted to isolated tests')
    app = FastAPI(title='MailPilot API', version='3.0.0')
    app.state.business_app = engine
    app.state.runtime = engine
    app.add_middleware(BrowserSessionMiddleware, secret_key=engine.config['SECRET_KEY'],
        session_cookie=engine.config.get('SESSION_COOKIE_NAME','session'), max_age=31*24*3600,
        same_site=engine.config.get('SESSION_COOKIE_SAMESITE','Lax').lower(),
        https_only=engine.config.get('SESSION_COOKIE_SECURE',False))

    @app.middleware('http')
    async def security_headers(request,call_next):
        response=await call_next(request)
        response.headers.setdefault('X-Content-Type-Options','nosniff')
        response.headers.setdefault('X-Frame-Options','DENY')
        response.headers.setdefault('Referrer-Policy','same-origin')
        response.headers.setdefault('Permissions-Policy','camera=(), microphone=(), geolocation=()')
        if request.url.path.startswith(('/api/','/health')):
            response.headers['Cache-Control']='no-store'
        if engine.config.get('SESSION_COOKIE_SECURE'):
            response.headers.setdefault('Strict-Transport-Security','max-age=31536000; includeSubDomains')
        return response

    def body_limit(path):
        if path == '/api/v1/integrations/message-analysis':
            return MAX_UPLOAD_BYTES
        if path in {'/knowledge', '/api/integrations/knowledge/import'}:
            return engine.config['KNOWLEDGE_MAX_CONTENT_LENGTH']
        return engine.config['MAX_CONTENT_LENGTH']

    async def execute_handler(view, raw):
        page_json = raw.url.path.startswith('/api/ui')
        logical_path = raw.url.path.removeprefix('/api/ui') if page_json else raw.url.path
        logical_path = logical_path or '/'
        # Preserve machine-interface authentication before reading potentially
        # large uploads. The handler keeps its own authorization check as well.
        from email_system.http_api import machine_endpoint
        if machine_endpoint(logical_path):
            configured=engine.config.get('INTEGRATION_API_KEY','')
            supplied=raw.headers.get('X-API-Key','')
            if not configured or not supplied or not secrets.compare_digest(configured,supplied):
                return JSONResponse({'error':'integration authentication required'},status_code=401)
        limit = body_limit(logical_path)
        try:
            if int(raw.headers.get('content-length','0')) > limit:
                raise RequestEntityTooLarge()
        except ValueError:
            raise HTTPException(400,'Invalid Content-Length')
        original_receive = raw._receive
        size = 0
        async def limited_receive():
            nonlocal size
            message = await original_receive()
            size += len(message.get('body',b''))
            if size > limit:
                raise RequestEntityTooLarge()
            return message
        raw._receive = limited_receive
        form, files, parsed, json_error = MultiDict(), MultiDict(), None, False
        multipart = None
        content_type = raw.headers.get('content-type','').lower()
        if raw.method not in {'GET','HEAD'}:
            if 'application/json' in content_type:
                try:
                    parsed = await raw.json()
                except (ValueError, UnicodeError):
                    json_error = True
            elif 'form' in content_type:
                part_limit = limit if logical_path == '/api/v1/integrations/message-analysis' else engine.config['MAX_CONTENT_LENGTH']
                multipart = await raw.form(max_files=200,max_fields=5000,max_part_size=part_limit)
                for key,value in multipart.multi_items():
                    if isinstance(value,UploadFile):
                        files.add(key,FileStorage(value.file,filename=value.filename,content_type=value.content_type))
                    else:
                        form.add(key,value)
        def get_json(silent=False):
            if size > http.max_content_length:
                raise RequestEntityTooLarge()
            if json_error and not silent:
                raise HTTPException(400,'Invalid JSON')
            return parsed
        http = SimpleNamespace(raw=raw, method=raw.method, path=logical_path,
            endpoint='main.'+view.__name__, headers=raw.headers,
            remote_addr=raw.client.host if raw.client else 'unknown',
            args=MultiDict(raw.query_params.multi_items()), form=form, files=files,
            session=raw.session, get_json=get_json, page_json=page_json,
            contract_renderer=contract_renderer, max_content_length=limit)
        def execute():
            with engine.context(http):
                routes.protect_forms()
                result = response_from(view(**raw.path_params))
                if page_json and result.status_code in {301,302,303,307,308}:
                    result = JSONResponse({'redirect':result.headers.get('location','/')})
                return routes.security_headers(result)
        try:
            response = await run_in_threadpool(execute)
            response.headers['Cache-Control']='no-store'
            return response
        finally:
            if multipart is not None:
                await multipart.close()
    app.state.execute_handler = execute_handler

    @app.exception_handler(RequestEntityTooLarge)
    async def upload_error(request,exc):
        path=request.url.path.removeprefix('/api/ui')
        limit=body_limit(path)
        label=f'{limit / 1024**3:g} GB' if limit>=1024**3 else f'{limit / 1024**2:g} MB'
        message = f'邮件识别输入超过 {label}，请减少附件或分批分析。' if path == '/api/v1/integrations/message-analysis' else f'本次房源导入超过 {label} 或文件数过多，请分批追加导入。'
        return JSONResponse({'error':message,'max_request_bytes':limit},status_code=413)

    @app.exception_handler(HTTPException)
    async def http_error(request,exc):
        return JSONResponse({'error':str(exc.detail)},status_code=exc.status_code,headers=exc.headers)

    for route in [*routes.router.routes, *intent_router.routes]:
        if not isinstance(route,APIRoute):
            continue
        ROUTE_PATHS[route.name]=route.path
        paths=[]
        if route.path.startswith(('/api/','/health')):
            paths.append(route.path)
        else:
            paths.append('/api/ui'+route.path)
            if route.path=='/':
                paths.append('/api/ui')
            if contract_renderer is not None:
                paths.append(route.path)
        for path in paths:
            app.add_api_route(path,route.endpoint,methods=route.methods,name=route.name,
                include_in_schema=True)
    dist=Path(__file__).parent/'frontend'/'dist'
    if (dist/'assets').is_dir():
        app.mount('/assets',StaticFiles(directory=dist/'assets'),name='assets')

    @app.get('/{path:path}',include_in_schema=False)
    def frontend(path:str):
        if path.rstrip('/')=='compose' or path.startswith(('api/','health/','legacy/')):
            return JSONResponse({'error':'Not found'},status_code=404)
        if not (dist/'index.html').is_file():
            return JSONResponse({'error':'请先构建frontend，或使用Vite开发服务器。'},status_code=503)
        return FileResponse(dist/'index.html')
    return app
