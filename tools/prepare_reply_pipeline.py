"""Install only the additive reply audit table. Default prints schema, no DB access."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    p=argparse.ArgumentParser();p.add_argument('--apply',action='store_true');args=p.parse_args()
    from email_system.reply_pipeline import SCHEMA
    if not args.apply:
        print(SCHEMA);return
    from email_system import create_app
    from email_system.db import get_db
    app=create_app({'SKIP_INIT_DB':True,'START_WORKER':False})
    with app.context():
        db=get_db()
        for statement in SCHEMA.split(';'):
            if statement.strip():db.execute(statement)
        db.commit()
        print('Installed additive reply_pipeline_audits table and indexes; existing business data untouched.')


if __name__=='__main__':main()
