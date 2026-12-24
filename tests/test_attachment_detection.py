"""Offline content validation, PDF OCR routing, deduplication and retry caching."""

import io
import json
import socket
from native_support import deny_external_connect
from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf
import pytest
from PIL import Image

from email_system import create_app
from email_system.attachment_parser import parse_document
from email_system.attachment_text import attachment_sources
from email_system.db import get_db


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('No real mail or network allowed')
    monkeypatch.setattr(socket.socket, 'connect', deny_external_connect)


def picture():
    output = io.BytesIO()
    Image.new('RGB', (600, 400), 'white').save(output, format='PNG')
    return output.getvalue()


def pdf(text='', image=False):
    with pymupdf.open() as document:
        page = document.new_page()
        if image:
            page.insert_image(page.rect, stream=picture())
        if text:
            page.insert_text((40, 50), text)
        return document.tobytes()


def test_short_readable_pdf_is_text_even_with_wrong_extension(monkeypatch):
    ocr = Mock(side_effect=AssertionError('Readable text should not need OCR'))
    monkeypatch.setattr('email_system.attachment_parser._ocr', ocr)
    parsed = parse_document(pdf('Monthly rent is $4200.'), 'advertised.jpg', 'image/jpeg')
    assert parsed['detected_type'] == 'pdf'
    assert parsed['method'] == 'text' and parsed['status'] == 'success'
    assert parsed['pages'][0]['page'] == 1
    assert any('扩展名' in w for w in parsed['warnings'])
    ocr.assert_not_called()


def test_image_named_pdf_is_verified_as_image(monkeypatch):
    monkeypatch.setattr('email_system.attachment_parser._ocr', lambda *a: 'Can you provide company details?')
    parsed = parse_document(picture(), 'office.pdf', 'application/pdf')
    assert parsed['detected_type'] == 'png' and parsed['method'] == 'ocr'
    assert 'company details' in parsed['text']
    assert any('MIME' in w for w in parsed['warnings'])


def test_scan_and_mixed_pdf_use_ocr_even_with_large_native_text(monkeypatch):
    ocr = Mock(return_value='Office address: 42 Test Avenue. Please confirm the intended use.')
    monkeypatch.setattr('email_system.attachment_parser._ocr', ocr)
    scan = parse_document(pdf(image=True), 'scan.pdf')
    assert scan['method'] == 'ocr' and scan['status'] == 'success'
    # More than 500 native characters no longer hide image-contained information.
    native = '\n'.join(f'Available office listing number {i} includes commercial details.' for i in range(12))
    mixed = parse_document(pdf(native, image=True), 'mixed.pdf')
    assert mixed['method'] == 'mixed'
    assert 'listing number' in mixed['text'] and '42 Test Avenue' in mixed['text']
    assert ocr.call_count == 2


def test_hidden_text_and_ocr_do_not_repeat_same_line(monkeypatch):
    monkeypatch.setattr('email_system.attachment_parser._ocr', lambda *a: 'Monthly rent is $4200.\nPlease send company details.')
    result = parse_document(pdf('Monthly rent is $4200.', image=True), 'layered.pdf')
    assert result['text'].count('Monthly rent is $4200.') == 1
    assert 'company details' in result['text']


def test_corrupt_text_layer_falls_back_to_ocr(monkeypatch):
    ocr = Mock(return_value='The office is available at $4200 per month.')
    monkeypatch.setattr('email_system.attachment_parser._ocr', ocr)
    result = parse_document(pdf(('Garbage garbage\n' * 12)), 'repeat.pdf')
    assert result['method'] == 'ocr'
    assert 'Garbage' not in result['text']
    assert 'available' in result['text']


def test_ocr_failure_is_explicit_and_does_not_fake_page_text(monkeypatch):
    monkeypatch.setattr('email_system.attachment_parser._ocr', Mock(side_effect=RuntimeError('unavailable')))
    result = parse_document(pdf(image=True), 'scan.pdf')
    assert not result['text'] and result['status'] == 'failed'
    assert result['pages'][0]['status'] == 'failed'
    assert result['warnings']


def test_invalid_file_does_not_pass_on_name_or_mime():
    with pytest.raises(ValueError):
        parse_document(b'Not a valid picture or document', 'scan.pdf', 'application/pdf')


def test_retry_only_reparses_unsuccessful_attachment(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'attachments.sqlite3')})
    calls = []
    recovered = False
    def run(command, **kwargs):
        calls.append(command[-2])
        success = command[-2] == 'good.pdf' or recovered
        parsed = {'text': 'Please send company details.' if success else '',
                  'warnings': [] if success else ['OCR failed'], 'detected_type': 'pdf',
                  'method': 'ocr', 'pages': [], 'status': 'success' if success else 'failed'}
        return SimpleNamespace(stdout=json.dumps(parsed).encode())
    monkeypatch.setattr('email_system.attachment_text.subprocess.run', run)
    detail = {'attachment_contents': [{'filename': name, 'index': i, 'data': b'fake-test-data'}
                                     for i, name in enumerate(('good.pdf', 'bad.pdf'))]}
    with app.context():
        db = get_db()
        sources, warnings = attachment_sources(detail, cache_db=db)
        assert len(sources) == 1 and warnings
        recovered = True
        sources, warnings = attachment_sources(detail, cache_db=db, retry_failed=True)
        assert len(sources) == 2 and not warnings
        assert calls == ['good.pdf', 'bad.pdf', 'bad.pdf']
        assert all(item['status'] == 'success' for item in detail['attachment_analysis'])
        assert db.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n'] == 0


def test_frontend_retry_updates_existing_board_without_sending(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'retry.sqlite3')})
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['csrf_token'] = 'offline'
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','test@example.com','invalid.example',465,'ssl','test','unused')")
        aid = db.execute('SELECT id FROM mail_accounts').fetchone()['id']
        db.execute("INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json) VALUES(?,1,2,'{}')", (aid,))
        db.commit()
    monkeypatch.setattr('email_system.routes.read_message_detail', lambda *args: {'body': 'Please see attachment'})
    summary = Mock(return_value={'status': 'ready', 'attachment_analysis': [
        {'filename': 'scan.pdf', 'detected_type': 'pdf', 'method': 'ocr', 'status': 'success', 'pages': []}]})
    monkeypatch.setattr('email_system.routes.summarize_message', summary)
    response = client.post(f'/inbox/{aid}/messages/2/summary', data={'csrf_token': 'offline', 'validity': '1', 'retry_failed': '1'})
    assert response.status_code == 200 and response.json['attachment_analysis']
    assert summary.call_args.kwargs['retry_failed'] is True
    with app.context():
        db = get_db()
        value = json.loads(db.execute('SELECT result_json FROM inbox_sync_messages').fetchone()['result_json'])
        assert value['attachment_analysis'][0]['method'] == 'ocr'
        assert db.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n'] == 0
