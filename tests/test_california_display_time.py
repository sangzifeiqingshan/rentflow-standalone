"""California display time for inbound mail timestamps, including PST/PDT handling."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from email_system import create_app
from email_system.call_requests import EXPORT_HEADERS, export_values
from email_system.db import get_db
from email_system.display_time import california_time
from email_system.inbox_export import workbook_export
from email_system.knowledge import replace_knowledge

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('utc,expected', [
    ('2026-12-30 17:00:00', '2026-12-30 09:00:00'),  # PST, UTC-8
    ('2026-07-01 17:00:00', '2026-07-01 10:00:00'),  # PDT, UTC-7
    ('2026-03-08 09:59:59', '2026-03-08 01:59:59'),  # just before spring-forward
    ('2026-03-08 10:00:00', '2026-03-08 03:00:00'),  # just after spring-forward
    ('2026-11-01 08:30:00', '2026-11-01 01:30:00'),  # first 01:30 (PDT)
    ('2026-11-01 09:30:00', '2026-11-01 01:30:00'),  # repeated 01:30 (PST)
    ('', ''),
    ('原样文本', '原样文本'),
])
def test_california_time_converts_stored_utc_and_handles_dst(utc, expected):
    assert california_time(utc) == expected


def test_call_request_export_uses_california_received_time():
    assert '收信时间（加州时间）' in EXPORT_HEADERS and '收信时间（UTC）' not in EXPORT_HEADERS
    index = EXPORT_HEADERS.index('收信时间（加州时间）')
    request = dict(
        id=1, broker_name='Broker', broker_company='Agency', recipient='broker@example.test',
        phone_numbers=[], phone_details=[], account_email='us@example.test', tenant_company='Tenant',
        properties=[{}], talking_points='', request_text='', status_label='待分配', assignee='', note='',
        source_subject='Office', source_received_at='2026-07-01 17:00:00', reply_id=2,
        message_id='<m@example.test>', source_href='/inbox/replies/2', broker_office_address='',
        warnings=[], created_at='2026-07-01 17:00:00', updated_at='2026-07-01 17:00:00')
    row = next(export_values([request]))
    assert row[index] == '2026-07-01 10:00:00'
    assert row[EXPORT_HEADERS.index('创建时间（UTC）')] == '2026-07-01 17:00:00'


def test_inbox_workbook_export_uses_california_mail_time(tmp_path):
    from openpyxl import load_workbook
    app = create_app({'TESTING': True, 'START_WORKER': False,
                      'DATABASE': str(tmp_path / 'export.sqlite3'), 'DATABASE_URL': ''})
    with app.context():
        db = get_db()
        replace_knowledge(db, [{'address': 'Test', 'emails': ['known@example.com']}])
        db.execute("INSERT INTO inbox_exports(id,status,accounts_json) VALUES('tz','done','[]')")
        item = {'account': 'us@example.com', 'sender': 'Known <known@example.com>', 'subject_zh': '主题',
                'date': '2026-07-01 17:00:00', 'uid': 1, 'status': 'ready',
                'questions': [], 'materials': [], 'information': []}
        db.execute('INSERT INTO inbox_export_items VALUES(?,?,?,?,?)',
                   ('tz', 1, 44, 1, json.dumps(item, ensure_ascii=False)))
        db.commit()
        book = load_workbook(workbook_export(db, 'tz'), read_only=True)
        rows = list(book['来信明细'].iter_rows(values_only=True))
        book.close()
    assert rows[0][3] == '邮件时间（加州时间）'
    assert rows[1][3] == '2026-07-01 10:00:00'


def test_frontend_california_time_helper_handles_pst_pdt_and_dst_boundaries():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for the frontend helper check')
    script = (
        "import {californiaTime} from './frontend/src/time.ts';"
        "const cases=[['2026-12-30 17:00:00','2026-12-30 09:00:00'],"
        "['2026-07-01 17:00:00','2026-07-01 10:00:00'],"
        "['2026-03-08 09:59:59','2026-03-08 01:59:59'],"
        "['2026-03-08 10:00:00','2026-03-08 03:00:00'],"
        "['2026-11-01 08:30:00','2026-11-01 01:30:00'],"
        "['2026-11-01 09:30:00','2026-11-01 01:30:00'],"
        "['','—'],['原样文本','原样文本']];"
        "for (const [input,expected] of cases){const actual=californiaTime(input);"
        "if(actual!==expected){console.error(input,actual,expected);process.exit(1);}}"
    )
    result = subprocess.run([node, '--experimental-strip-types', '--input-type=module', '-e', script],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_overview_and_reply_views_label_received_time_as_california():
    overview = (ROOT / 'frontend/src/OverviewDetail.vue').read_text(encoding='utf-8')
    reply = (ROOT / 'frontend/src/ReplyDetail.vue').read_text(encoding='utf-8')
    workspace = (ROOT / 'frontend/src/Workspace.vue').read_text(encoding='utf-8')
    assert 'received_at:收件时间（加州时间）' in overview
    assert "received_at:r.received_at?californiaTime(r.received_at):r.received_at" in overview
    assert 'californiaTime(mail.received_at)' in reply
    assert '最近回复时间（加州时间）' in workspace
    assert '{{row.received_at}} UTC' not in workspace
    assert '{{mail.received_at}} UTC' not in reply
