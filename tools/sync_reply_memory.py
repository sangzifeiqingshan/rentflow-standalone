"""Import reply memory without touching mail queues or existing business fields.

Default: dry run in temporary memory, business DB forced read-only.
--apply: install only the two new memory tables and populate scoped memory.
No mailbox, model or sending service is contacted.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from email_system import create_app
from email_system.db import get_db
from email_system import reply_memory


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--limit',type=int,default=10000)
    args=parser.parse_args()
    app=create_app({'SKIP_INIT_DB':True,'START_WORKER':False})
    with app.context():
        db=get_db()
        if args.apply:
            schema=reply_memory.SCHEMA
            if app.config.get('DATABASE_URL'):
                schema=schema.replace('INTEGER PRIMARY KEY AUTOINCREMENT','BIGSERIAL PRIMARY KEY')
            for statement in schema.split(';'):
                if statement.strip():db.execute(statement)
            result=reply_memory.backfill(app,db,limit=args.limit)
            db.commit()
            with reply_memory.store(app,db) as mem:
                totals=[dict(r) for r in mem.execute('SELECT kind,status,COUNT(*) n FROM reply_memory_records GROUP BY kind,status ORDER BY kind,status')]
        else:
            if app.config.get('DATABASE_URL'):db.execute('BEGIN TRANSACTION READ ONLY')
            else:db.execute('PRAGMA query_only=ON')
            temporary=sqlite3.connect(':memory:');temporary.row_factory=sqlite3.Row
            temporary.executescript(reply_memory.SCHEMA)
            @contextmanager
            def isolated_store(*_args,**_kwargs):yield temporary
            with patch.object(reply_memory,'store',isolated_store):
                result=reply_memory.backfill(app,db,limit=args.limit)
            totals=[dict(r) for r in temporary.execute('SELECT kind,status,COUNT(*) n FROM reply_memory_records GROUP BY kind,status ORDER BY kind,status')]
            temporary.close();db.rollback()
        print(json.dumps({'applied':args.apply,'environment':reply_memory.environment(app),**result,'records':totals},ensure_ascii=False))


if __name__=='__main__':main()
