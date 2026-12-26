"""Isolated local UI demo: temporary data, fake inbox, no external network."""
from pathlib import Path
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def create_demo():
    from asgi import create_app
    from email_system.db import get_db
    from email_system.security import hash_password
    from email_system import routes
    app = create_app({'TESTING': True, 'DATABASE_URL': '', 'DEMO_MODE': True,
        'SESSION_COOKIE_SECURE': False, 'RENTFLOW_MANAGES_MAIL': True,
        'AUTO_REPLY_ENABLED': False, 'LLM_API_KEY': '', 'FEISHU_WEBHOOK_URL': '',
        'RENTAL_WORKFLOW': 'application','RENTAL_OPERATING_MODE':'local_review','QUEUE_BACKEND':'thread'})
    with app.state.business_app.context():
        db=get_db()
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('admin_password',?)", (hash_password('demo-test-password'),))
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('本地模拟','demo@example.com','smtp.invalid',587,'starttls','demo@example.com','simulation-only')")
        db.execute("INSERT INTO knowledge_records(code,address,price) VALUES('DEMO-SPA','10 Main Street, Los Angeles CA','USD 4200/month')")
        record=db.execute("SELECT id FROM knowledge_records WHERE code='DEMO-SPA'").fetchone()
        db.execute("INSERT INTO knowledge_emails(record_id,email) VALUES(?,'agent@example.com')",(record['id'],))
        db.commit()
    from email_system.rental_demo import seed_application_demo
    details = seed_application_demo(app)
    def inbox(app, account, before=None, uid=None, validity=None):
        headers = [{key: item[key] for key in ('uid','subject','sender','date')} for item in details.values()]
        return headers, details.get(int(uid)) if uid else None, '', 1, None
    routes.read_inbox=inbox
    def summarize(*args, **kwargs):
        detail = args[-1] if args and isinstance(args[-1], dict) else {}
        return {'status':'ready','questions':[],'materials':[],
                'information':[{'text':detail.get('demo_description','虚构演示数据'),'source':'模拟正文'}]}
    routes.summarize_message=summarize
    return app


def external_network_forbidden(event,args):
    if event!='socket.connect' or args[0].family not in (socket.AF_INET,socket.AF_INET6):
        return
    frame=sys._getframe(1)
    while frame:
        if frame.f_code.co_name in {'socketpair','_socketpair','_fallback_socketpair'} and Path(frame.f_code.co_filename).name=='socket.py' and args[1][0] in ('127.0.0.1','::1'):
            return
        frame=frame.f_back
    raise RuntimeError('模拟模式禁止真实网络调用，包括邮件、模型和Redis')


if __name__=='__main__':
    sys.addaudithook(external_network_forbidden)
    import uvicorn
    print('模拟模式：临时数据库，账户密码 demo-test-password；不会真实收发邮件。')
    uvicorn.run(create_demo(),host='127.0.0.1',port=8010)
