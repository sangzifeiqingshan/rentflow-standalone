"""Isolated local UI demo: temporary data, fake inbox, no external network."""
from pathlib import Path
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def create_demo(instance_dir=None):
    from asgi import create_app
    from email_system.db import get_db
    from email_system.security import hash_password
    from tools.demo_storage import configuration
    persistent=configuration(instance_dir) if instance_dir else {}
    app = create_app({'TESTING': True, 'DATABASE_URL': '', 'DEMO_MODE': True,
        'SESSION_COOKIE_SECURE': False, 'RENTFLOW_MANAGES_MAIL': True,
        'AUTO_REPLY_ENABLED': False, 'LLM_API_KEY': '', 'FEISHU_WEBHOOK_URL': '',
        'RENTAL_WORKFLOW': 'application','RENTAL_OPERATING_MODE':'local_review','QUEUE_BACKEND':'thread',**persistent})
    if instance_dir:app.state.runtime.instance_path=str(Path(instance_dir).resolve())
    with app.state.business_app.context():
        db=get_db()
        seeded=db.execute("SELECT value FROM settings WHERE key='isolated_demo_marker'").fetchone()
        if not seeded:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('admin_password',?)", (hash_password('demo-test-password'),))
            db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('本地模拟','demo@example.com','smtp.invalid',587,'starttls','demo@example.com','simulation-only')")
            db.execute("INSERT INTO knowledge_records(code,address,price) VALUES('DEMO-SPA','10 Main Street, Los Angeles CA','USD 4200/month')")
            record=db.execute("SELECT id FROM knowledge_records WHERE code='DEMO-SPA'").fetchone()
            db.execute("INSERT INTO knowledge_emails(record_id,email) VALUES(?,'agent@example.com')",(record['id'],))
            db.commit()
    if not seeded:
        from email_system.rental_demo import seed_application_demo
        details=seed_application_demo(app)
        with app.state.runtime.context():
            db=get_db();db.execute("INSERT INTO settings(key,value) VALUES('isolated_demo_marker','synthetic-local-v1')");db.commit()
    else:
        import json
        with app.state.runtime.context():
            details={r['message_uid']:json.loads(r['result_json']) for r in get_db().execute('SELECT message_uid,result_json FROM inbox_sync_messages WHERE account_id=1')}
    with app.state.runtime.context():
        from email_system.rental_autonomy import migrate_system_handoffs
        migrate_system_handoffs(app.state.runtime,get_db());get_db().commit()
    def inbox(app, account, before=None, uid=None, validity=None):
        if account['email_address']=='tenant@simulation.test':
            import json
            from email_system.local_simulation import require_demo
            require_demo(app)
            with app.context():
                rows=get_db().execute('SELECT result_json FROM inbox_sync_messages WHERE account_id=? ORDER BY message_uid DESC',(account['id'],)).fetchall()
                messages=[json.loads(r['result_json']) for r in rows]
            headers=[{k:item[k] for k in ('uid','subject','sender','date')} for item in messages]
            return headers,next((m for m in messages if m['uid']==int(uid)),None) if uid else None,'',1,None
        headers = [{key: item[key] for key in ('uid','subject','sender','date')} for item in details.values()]
        return headers, details.get(int(uid)) if uid else None, '', 1, None
    app.state.runtime.config['DEMO_INBOX_READER']=inbox
    def summarize(*args, **kwargs):
        detail = args[-1] if args and isinstance(args[-1], dict) else {}
        return {'status':'ready','questions':[],'materials':[],
                'information':[{'text':detail.get('demo_description','虚构演示数据'),'source':'模拟正文'}]}
    app.state.runtime.config['DEMO_SUMMARIZER']=summarize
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
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--persist-directory',type=Path)
    parser.add_argument('--test-archive',type=Path)
    parser.add_argument('--port',type=int,default=8010)
    args=parser.parse_args()
    sys.addaudithook(external_network_forbidden)
    import uvicorn
    app=create_demo(args.persist_directory)
    if args.test_archive:app.state.runtime.config['LANDLORD_TEST_DATABASE']=str(args.test_archive.resolve())
    print('本地演练模式：账户密码 demo-test-password；不会真实收发邮件。')
    uvicorn.run(app,host='127.0.0.1',port=args.port)
