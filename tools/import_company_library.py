"""Import user-provided extracted company archive, without assigning mailboxes."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from email_system import create_app
from email_system.db import get_db, begin_write
from email_system.company_library import import_directory

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    app=create_app({'START_WORKER':False})
    with app.context():
        db=get_db()
        try:
            if args.apply: begin_write(db)
            result=import_directory(db,args.source,Path(app.instance_path)/'company_library',apply=args.apply)
            if args.apply: db.commit()
            print(json.dumps(result))
        except Exception:
            db.rollback()
            raise
