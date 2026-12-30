"""Bounded resource backfill, using the same exclusive claim as the live worker."""
import argparse
import json
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from email_system import create_app
from email_system.reply_resources import process_one
from email_system.db import get_db

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit',type=int,default=50)
    parser.add_argument('--budget-seconds',type=int,default=180)
    args=parser.parse_args();app=create_app({'START_WORKER':False})
    deadline=time.monotonic()+max(1,args.budget_seconds);processed=0
    while processed<min(200,max(1,args.limit)) and time.monotonic()<deadline:
        if not process_one(app):break
        processed+=1
        with app.context():
            db=get_db();states=[dict(r) for r in db.execute('SELECT status,COUNT(*) n FROM reply_resources GROUP BY status')]
        print(json.dumps({'processed':processed,'states':states}),flush=True)
