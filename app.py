"""MailPilot native FastAPI entrypoint. Background services run separately."""
from asgi import create_app

if __name__ == '__main__':
    import os
    import uvicorn
    app = create_app()
    config = app.state.runtime.config
    uvicorn.run(app, host=config['APP_HOST'], port=config['APP_PORT'],
                proxy_headers=os.getenv('TRUST_PROXY_HEADERS','false').lower() in {'true','1','yes'},
                forwarded_allow_ips=os.getenv('FORWARDED_ALLOW_IPS','127.0.0.1'))
