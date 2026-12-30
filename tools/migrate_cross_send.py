"""Apply the idempotent 10-distinct-sender cross-send data migration.

Creates no mail and sends nothing. Run once against the live database before
starting containers with the new image; safe to re-run.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--total', type=int, default=55910)
    parser.add_argument('--per-account', type=int, default=55910)
    parser.add_argument('--ends-at', default='2027-06-30 02:00:00')
    parser.add_argument('--campaign', default='')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    from email_system import create_app
    from email_system.db import get_db, begin_write
    from email_system.cross_send_migration import migrate
    app = create_app({'START_WORKER': False})
    with app.context():
        db = get_db()
        db.commit()
        begin_write(db)
        try:
            result = migrate(db, total=args.total, per_account=args.per_account, ends_at=args.ends_at,
                             campaign_id=args.campaign or None, apply=args.apply)
            if args.apply:
                db.commit()
            else:
                db.rollback()
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except Exception:
            db.rollback()
            raise


if __name__ == '__main__':
    main()
