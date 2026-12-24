"""Expiring signed sessions with browser-session cookie lifetime."""
from starlette.middleware.sessions import SessionMiddleware


class BrowserSessionMiddleware(SessionMiddleware):
    """Keep server-side signature expiry without persisting the browser cookie.

    Starlette signs and validates sessions; this only removes Max-Age from
    nonempty session cookies. Logout's Max-Age=0 is preserved.
    """
    async def __call__(self, scope, receive, send):
        async def browser_cookie(message):
            if message['type']=='http.response.start':
                headers=[]
                for key,value in message.get('headers',[]):
                    if key.lower()==b'set-cookie' and value.startswith((self.session_cookie+'=').encode()):
                        value=b'; '.join(part for part in value.split(b'; ') if not (
                            part.lower().startswith(b'max-age=') and part.lower()!=b'max-age=0'))
                    headers.append((key,value))
                message=dict(message,headers=headers)
            await send(message)
        await super().__call__(scope,receive,browser_cookie)
