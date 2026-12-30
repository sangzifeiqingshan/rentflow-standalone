"""Apply the user's one-time company assignment and unrestricted search policy.

This only saves configuration, source-linked call tasks and resource inspection
requests. It never submits email or alters unknown delivery records.
"""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from email_system import create_app
from email_system.db import get_db,begin_write
from email_system.company_library import assign_unbound_mailboxes,company_for_conversation
from email_system.rental_preferences import load_preferences,save_preferences
from email_system.call_requests import capture
from email_system.reply_details import message_kind
from email_system.rental_contacts import suppression


def apply(db):
    bindings=assign_unbound_mailboxes(db)
    for thread in db.execute('SELECT account_id,thread_key,external_case_id FROM auto_reply_threads').fetchall():
        key='case:'+thread['external_case_id'][9:] if thread['external_case_id'].startswith('rentflow:') else f"mail:{thread['account_id']}:{thread['thread_key']}"
        company_for_conversation(db,key,pin=True)
    preferences=load_preferences(db)
    preferences.update(search_area='不限城市；满足其余租赁条件即可',office_size='面积不限；需要独立办公环境并满足预算及其他条件')
    save_preferences(db,preferences)
    calls=queued=0
    for row in db.execute('SELECT * FROM auto_reply_messages ORDER BY id').fetchall():
        if message_kind(row)=='退信通知':continue
        if not db.execute('SELECT 1 FROM reply_resources WHERE reply_id=?',(row['id'],)).fetchone():
            db.execute('INSERT INTO reply_resources(reply_id) VALUES(?)',(row['id'],));queued+=1
        if row['status']!='ignored' and not suppression(db,row['sender'],f"mail:{row['account_id']}:{row['thread_key']}"):
            calls+=int(capture(db,row['account_id'],row['message_id'],row['thread_key'],row['sender'],row['question']))
    return {'new_bindings':len(bindings),'call_requests_backfilled':calls,'resource_inspections_queued':queued,
        'bound_accounts':db.execute('SELECT COUNT(*) n FROM company_mailbox_bindings').fetchone()['n'],
        'assigned_companies':db.execute('SELECT COUNT(DISTINCT company_id) n FROM company_mailbox_bindings').fetchone()['n']}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--apply',action='store_true');args=parser.parse_args()
    app=create_app({'START_WORKER':False})
    with app.context():
        db=get_db()
        if not args.apply:
            print(json.dumps({'mailboxes':db.execute('SELECT COUNT(*) n FROM mail_accounts').fetchone()['n'],
                'companies':db.execute('SELECT COUNT(*) n FROM company_profiles').fetchone()['n'],'applied':False}))
        else:
            try:begin_write(db);result=apply(db);db.commit();print(json.dumps(result))
            except Exception:db.rollback();raise
