"""Remove automated-assistant self-descriptions from saved replies (idempotent, backed up).

Usage:
    python tools/clean_saved_assistant_replies.py --database-url postgresql://...
    python tools/clean_saved_assistant_replies.py --database-url postgresql://... --apply \
        --backup D:\\rentflow-backup-20261230\\auto_reply_messages_assistant_before_20261230.json

Only ``auto_reply_messages.reply_body`` is changed. Delivery status, timestamps,
outbound ids and evidence columns are left untouched. Running without --apply
performs a dry run.
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from email_system.rental_location_policy import render_handler_identity  # noqa: E402

CANDIDATE_SQL = r"""
SELECT id,status,delivery_stage,outbound_id,received_at,replied_at,reply_body
FROM auto_reply_messages
WHERE reply_body ~* '(assistant|automated|auto[- ]?reply|chatbot|robot|virtual assistant|ai assistant|自动助手|自动回复)'
ORDER BY id
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--database-url', default=os.getenv('DATABASE_URL', ''))
    parser.add_argument('--backup', default='')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not args.database_url:
        raise SystemExit('DATABASE_URL is required')
    import psycopg
    with psycopg.connect(args.database_url) as conn:
        rows = conn.execute(CANDIDATE_SQL).fetchall()
        changes = []
        for row in rows:
            ident, status, stage, outbound, received, replied, body = row
            cleaned = render_handler_identity(body)
            if cleaned == body:
                continue
            changes.append({'id': ident, 'status': status, 'delivery_stage': stage,
                            'outbound_id': outbound, 'received_at': received,
                            'replied_at': replied, 'reply_body': body, 'cleaned': cleaned})
        print(f'candidates={len(rows)} to_change={len(changes)}')
        if not args.apply:
            for item in changes:
                print(f"--- #{item['id']} [{item['status']}] ---")
                print(item['cleaned'])
            return
        if changes:
            backup = args.backup or str(Path.cwd() / (
                'auto_reply_messages_assistant_before_'
                + datetime.now().strftime('%Y%m%d_%H%M%S') + '.json'))
            Path(backup).parent.mkdir(parents=True, exist_ok=True)
            with open(backup, 'w', encoding='utf-8') as handle:
                json.dump([{k: item[k] for k in (
                    'id', 'status', 'delivery_stage', 'outbound_id', 'received_at',
                    'replied_at', 'reply_body')} for item in changes], handle, ensure_ascii=False, indent=2)
            print(f'backup={backup}')
            for item in changes:
                cursor = conn.execute(
                    'UPDATE auto_reply_messages SET reply_body=%s WHERE id=%s AND reply_body=%s',
                    (item['cleaned'], item['id'], item['reply_body']))
                if cursor.rowcount != 1:
                    raise RuntimeError(f"row #{item['id']} changed concurrently")
            conn.commit()
        print(f'updated={len(changes)}')


if __name__ == '__main__':
    main()
