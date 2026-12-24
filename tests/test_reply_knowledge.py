"""Internal reference management and simulated model calls; network forbidden."""

import io
import json
import socket
from native_support import deny_external_connect
from unittest.mock import Mock

import pytest
from openpyxl import Workbook
from werkzeug.datastructures import FileStorage

from email_system import create_app
from email_system.db import get_db
from email_system.reply_knowledge import parse_import, retrieve
from email_system.rentflow_agent.service import run_turn


@pytest.fixture()
def system(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('Real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', deny_external_connect)
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'references.sqlite3'), 'LLM_API_KEY': 'offline'})
    client = app.test_client()
    with client.session_transaction() as s:
        s['authenticated'] = True
        s['csrf_token'] = 'test-token'
    return app, client


def post(client, **data):
    return client.post('/reply-knowledge', data={'csrf_token': 'test-token', **data})


def test_crud_and_form_protection(system):
    app, client = system
    assert app.test_client().get('/reply-knowledge').status_code == 302
    assert client.post('/reply-knowledge', data={'title': 'Unauthorized'}).status_code == 400
    assert post(client, title='Company policy', question='office hours', answer='Remote-first team', enabled='1').status_code == 303
    assert 'Company policy' in client.get('/reply-knowledge').text
    with app.context():
        db = get_db()
        record_id = db.execute('SELECT id FROM reply_knowledge').fetchone()['id']
        assert retrieve(db, 'What are your office hours?')[0]['answer'] == 'Remote-first team'
    assert post(client, id=str(record_id), title='Company policy', answer='Updated', enabled='0').status_code == 303
    with app.context():
        assert retrieve(get_db(), 'Company policy') == []
    assert post(client, action='delete', id=str(record_id)).status_code == 303
    with app.context():
        assert get_db().execute('SELECT COUNT(*) AS n FROM reply_knowledge').fetchone()['n'] == 0


def test_import_is_atomic_and_deduplicates(system):
    app, client = system
    valid = [{'title': '公司用途', 'question': 'office usage', 'answer': '仅办公'}]
    for _ in range(2):
        assert post(client, action='import', file=(io.BytesIO(json.dumps(valid).encode()), 'qa.json')).status_code == 303
    invalid = [valid[0], {'title': 'broken', 'answer': ''}]
    assert post(client, action='import', file=(io.BytesIO(json.dumps(invalid).encode()), 'qa.json')).status_code == 200
    with app.context():
        assert get_db().execute('SELECT COUNT(*) AS n FROM reply_knowledge').fetchone()['n'] == 1


@pytest.mark.parametrize('suffix', ['csv', 'xlsx', 'txt', 'md'])
def test_import_formats(suffix):
    if suffix == 'xlsx':
        wb = Workbook()
        wb.active.append(['标题', '问题', '答案'])
        wb.active.append(['办公', 'office usage', '仅办公'])
        stream = io.BytesIO()
        wb.save(stream)
        stream.seek(0)
    else:
        text = '标题,问题,答案\n办公,office usage,仅办公' if suffix == 'csv' else 'Office use only.'
        stream = io.BytesIO(text.encode('utf-8'))
    assert parse_import(FileStorage(stream=stream, filename=f'qa.{suffix}'))[0]['answer']


def test_references_refresh_and_reach_primary_and_supplementary_models(system, monkeypatch):
    app, client = system
    post(client, title='Office usage', question='office use', answer='We work remotely most days.', enabled='1')
    model = Mock(side_effect=[
        {'reply': '', 'updates': [], 'action': 'none', 'audience': 'none', 'confidence': 1, 'reason': 'test'},
        {'reply': 'Hello,\n\nWe work remotely most days.'},
        {'reply': 'Hello,\n\nWe work remotely most days. Could you confirm the monthly rent?'},
        {'reply': 'Hello,\n\nCould you clarify the office use?', 'updates': [], 'action': 'ask', 'audience': 'customer', 'confidence': 1, 'reason': 'test'},
    ])
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete', model)
    with app.context():
        db = get_db()
        result = run_turn(app, db, 'test', 'first', 'p', 'What is your office use?', [], require_reply=True)
        assert result['action'] == 'send_email' and result['knowledge_references']
        assert 'We work remotely most days.' in str(model.call_args_list[0])
        assert 'We work remotely most days.' in str(model.call_args_list[1])
        db.execute('DELETE FROM reply_knowledge')
        db.commit()
        result = run_turn(app, db, 'test', 'second', 'p', 'What is your office use?', [], require_reply=True)
        assert result['knowledge_references'] == []
        saved = json.loads(db.execute('SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1').fetchone()['state_json'])
        assert saved['reference_knowledge'] == []
        assert retrieve(db, 'unrelated hiking vacation') == []


def test_no_reference_still_answers_from_conversation(system, monkeypatch):
    """No retrieval hit must not prevent a grounded answer from known history."""
    app, _ = system
    model = Mock(return_value={
        'reply': 'Hello,\n\nOur monthly budget is $5,000.', 'updates': [],
        'action': 'ask', 'audience': 'customer', 'confidence': 1, 'reason': 'Known budget',
    })
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete', model)
    with app.context():
        result = run_turn(app, get_db(), 'no-reference', 'budget-question', 'p',
                          'What is your monthly budget?', [], require_reply=True)
    assert result['knowledge_references'] == []
    assert '$5,000' in result['reply'] and 'monthly rent' in result['reply']
    assert model.call_count == 2
    assert '不能仅因知识库没有答案就澄清' in str(model.call_args)
