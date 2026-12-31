"""Idempotent bounce writeback backfill for stored DSN notices.

Dry run by default. With --apply it records parsed bounces in mail_bounces,
links them to mail_jobs / automatic replies, adds hard-bounced addresses to
rental_suppressions and cancels their queued cold outreach. It never sends mail.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--since', default='', help='only notices received at/after UTC YYYY-MM-DD HH:MM:SS')
    parser.add_argument('--limit', type=int, default=0, help='maximum notices to scan (0 = all)')
    args = parser.parse_args()
    from email_system import create_app
    from email_system.db import get_db, begin_write
    from email_system.bounces import backfill_bounces
    app = create_app({'START_WORKER': False})
    with app.context():
        db = get_db()
        db.commit()
        begin_write(db)
        try:
            stats = backfill_bounces(db, since=args.since, limit=args.limit)
            stats['applied'] = bool(args.apply)
            if args.apply:
                db.commit()
            else:
                db.rollback()
            print(json.dumps(stats, ensure_ascii=False))
        except Exception:
            db.rollback()
            raise


if __name__ == '__main__':
    main()
