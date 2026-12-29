"""Quarantine unattempted legacy openings and count explicitly verified sends.

Dry run by default. Stop mail workers and disable automatic switches first.
No messages are sent and no audit records are deleted.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--accepted-job-id',type=int,action='append',default=[])
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    from email_system import create_app
    from email_system.db import get_db,begin_write
    from email_system.launch_campaign import reconcile_legacy_queue,summary
    app=create_app({'START_WORKER':False})
    with app.context():
        db=get_db();db.commit();begin_write(db)
        try:
            flags={r['key']:r['value']for r in db.execute("SELECT key,value FROM settings WHERE key IN ('scheduled_inquiry_enabled','auto_reply_enabled','rental_followup_enabled')")}
            if any(flags.get(k)!='0'for k in ('scheduled_inquiry_enabled','auto_reply_enabled','rental_followup_enabled')):
                raise ValueError('请先关闭全部自动收发与跟进开关')
            result=reconcile_legacy_queue(db,args.accepted_job_id)
            result.update(applied=args.apply,campaign=summary(db))
            if args.apply:db.commit()
            else:db.rollback()
            print(json.dumps(result,ensure_ascii=False))
        except Exception:
            db.rollback();raise


if __name__=='__main__':main()
