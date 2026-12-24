"""Test-only legacy assertions executed against native FastAPI handlers.

No Flask app or WSGI dispatch is used. HTML is generated only for historical
template assertions; the production API returns JSON and never imports this.
"""
from base64 import b64encode, b64decode
from contextlib import contextmanager
import json
from urllib.parse import urlencode
from types import SimpleNamespace
from pathlib import Path
import socket
import sys

from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner, BadSignature
from jinja2 import Environment, FileSystemLoader, select_autoescape
from werkzeug.datastructures import MultiDict

_REAL_CONNECT=socket.socket.connect


def deny_external_connect(*args,**kwargs):
    frame=sys._getframe(1)
    while frame:
        # Windows can implement the local socket pair in socket.socketpair itself.
        if (frame.f_globals.get('__name__') == 'socket'
                and frame.f_code.co_name in {'socketpair', '_socketpair', '_fallback_socketpair'}
                and args[1][0] in ('127.0.0.1', '::1')):
            return _REAL_CONNECT(*args,**kwargs)
        frame=frame.f_back
    raise AssertionError('External network prohibited in native ASGI tests')


def render_contract(template, context):
    from email_system.runtime import current_runtime
    from email_system.http_api import request, session, url_for, get_flashed_messages
    from email_system.routes import template_helpers
    env=Environment(loader=FileSystemLoader(str(Path(__file__).parent/'fixtures'/'html_contracts')),autoescape=select_autoescape())
    return env.get_template(template).render(config=current_runtime.config,request=request,session=session,
        url_for=url_for,get_flashed_messages=get_flashed_messages,**template_helpers(),**context)


class HistoricalResponse:
    def __init__(self,response):
        self.raw=response
        self.status_code=response.status_code
        self.headers=response.headers
        self.data=response.content
        self.text=response.text
        self.location=response.headers.get('location')
        self.content_type=response.headers.get('content-type','')
        self.history=[HistoricalResponse(item) for item in response.history]
    @property
    def json(self):
        return self.raw.json()
    def get_json(self):
        return self.raw.json()
    def get_data(self,as_text=False):
        return self.raw.text if as_text else self.data


class NativeClient:
    def __init__(self,runtime):
        from asgi import create_app
        self.runtime=runtime
        self.app=create_app(runtime=runtime,contract_renderer=render_contract)
        self.client=TestClient(self.app,follow_redirects=False,client=('127.0.0.1',50000))
    def __enter__(self):
        return self
    def __exit__(self,*_):
        self.client.close()
    def open(self,path,method='GET',data=None,json=None,headers=None,follow_redirects=False,content_type=None,**kwargs):
        headers=dict(headers or {})
        options={'headers':headers,'follow_redirects':follow_redirects}
        if json is not None:
            options['json']=json
        elif isinstance(data,(dict,MultiDict)):
            pairs=list(data.items(multi=True)) if isinstance(data,MultiDict) else [(k,x) for k,v in data.items() for x in (v if isinstance(v,list) else [v])]
            files=[];fields=[]
            for key,value in pairs:
                if isinstance(value,tuple) and hasattr(value[0],'read'):
                    files.append((key,(value[1],value[0],value[2] if len(value)>2 else 'application/octet-stream')))
                else:
                    fields.append((key,str(value)))
            if files:
                options['files']=[*files,*[(key,(None,value)) for key,value in fields]]
            else:
                headers['Content-Type']=content_type or 'application/x-www-form-urlencoded'
                options['content']=urlencode(fields)
        elif data is not None:
            options['content']=data
            if content_type:
                headers['Content-Type']=content_type
        response=self.client.request(method,path,**options)
        return HistoricalResponse(response)
    def get(self,path,**kwargs):return self.open(path,method='GET',**kwargs)
    def post(self,path,**kwargs):return self.open(path,method='POST',**kwargs)
    def set_cookie(self,key,value,**kwargs):
        self.client.cookies.set(key,value)
    def get_cookie(self,key):
        value=self.client.cookies.get(key)
        return SimpleNamespace(value=value) if value is not None else None
    @contextmanager
    def session_transaction(self):
        signer=TimestampSigner(self.runtime.config['SECRET_KEY'])
        value=self.client.cookies.get('session')
        try:
            state=json.loads(b64decode(signer.unsign(value))) if value else {}
        except BadSignature:
            state={}
        yield state
        self.client.cookies.clear()
        self.client.cookies.set('session',signer.sign(b64encode(json.dumps(state).encode())).decode())


class NativeCli:
    def __init__(self,runtime):self.runtime=runtime
    def invoke(self,*args,**kwargs):
        from click.testing import CliRunner
        with self.runtime.context():
            return CliRunner().invoke(self.runtime.cli,*args,**kwargs)
