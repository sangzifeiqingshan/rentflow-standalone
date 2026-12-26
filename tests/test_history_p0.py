"""Private-corpus tooling contracts verified with small synthetic archives."""
import json
import sqlite3

import pytest

from email_system.history_p0 import audit, digest, readonly_archive, run, validate_annotations, write_review_pack


def message(ident, direction='inbound', **values):
    return dict(id=ident,mailbox='ours@example.com',landlord_email='broker@example.com',
        direction=direction,body=values.pop('body','Is this AI?'),message_id=f'<m{ident}@example.com>',
        thread_key=values.pop('thread_key','thread-a'),received_at=values.pop('received_at','2026-01-02 10:00:00'),
        source_kind='historical_database_import',metadata_json=json.dumps(values.pop('metadata',{})),**values)


def test_context_parent_requires_same_mailbox_peer_and_earlier_time():
    incoming=message(1,metadata={'references_header':'<m2@example.com> <m3@example.com> <m4@example.com> <m5@example.com>'})
    verified=message(2,'outbound',thread_key='different-source-thread',received_at='2026-01-01 10:00:00')
    cross_mailbox=message(3,'outbound',thread_key='other',received_at='2026-01-01 10:00:00');cross_mailbox['mailbox']='other@example.com'
    cross_peer=message(4,'outbound',thread_key='other',received_at='2026-01-01 10:00:00');cross_peer['landlord_email']='other@example.com'
    future=message(5,'outbound',thread_key='other',received_at='2026-01-03 10:00:00')
    result=audit([incoming,verified,cross_mailbox,cross_peer,future])
    assert result['context_gaps'][0]['verified_reference_parents']==[2]
    assert result['context_gaps'][0]['usable_as_complete_thread'] is False


def test_empty_annotations_and_unidentified_synthetic_prior_cannot_pass():
    assert validate_annotations([],{})[0]['error']=='empty_or_invalid_case_list'
    case={'id':'example','archive_id':1,'category':'identity','fixture_kind':'historical_single_incoming',
          'previous':{'facts':{'commercial_address':{'value':True}}},
          'extraction':{'intent':'business','updates':[],'questions':['Is this AI?']},'expect':{'status':'collecting'}}
    assert 'synthetic_prior_not_identified' in [r['error'] for r in validate_annotations([case],{1:message(1)})]
    case['extraction']['questions']=['fabricated']
    assert 'question_not_in_current_body' in [r['error'] for r in validate_annotations([case],{1:message(1)})]


def test_report_is_readonly_script_free_and_does_not_overwrite_business_review(tmp_path):
    path=tmp_path/'corpus.sqlite3';db=sqlite3.connect(path)
    row=message(1,body='Is this AI?\n<script>alert(1)</script>')
    columns=list(row)
    db.execute('CREATE TABLE landlord_archive_messages ('+','.join(c+' '+('INTEGER' if c=='id' else 'TEXT') for c in columns)+')')
    db.execute('INSERT INTO landlord_archive_messages VALUES('+','.join('?' for _ in columns)+')',list(row.values()));db.commit();db.close()
    cases=[{'id':'identity','archive_id':1,'category':'identity','fixture_kind':'historical_single_incoming',
            'extraction':{'intent':'business','updates':[],'questions':['Is this AI?']},
            'expect':{'status':'collecting','reply_patterns':['automated assistant']}}]
    annotations=tmp_path/'annotations.json';annotations.write_text(json.dumps(cases),encoding='utf-8')
    before=digest(path);result=run(path,annotations)
    assert result['offline_pass'] and result['business_approval']=='pending'
    assert result['model_evaluation']=='not_run_in_offline_suite_see_separate_model_report'
    with readonly_archive(path) as source:
        with pytest.raises(sqlite3.OperationalError):source.execute('DELETE FROM landlord_archive_messages')
    write_review_pack(result,path,tmp_path)
    review=(tmp_path/'P0-review.html').read_text(encoding='utf-8')
    assert '<script>' not in review and '&lt;script&gt;' in review
    assert "default-src 'none'" in review
    template=tmp_path/'review-template.csv';template.write_text('reviewer decision',encoding='utf-8')
    write_review_pack(result,path,tmp_path)
    assert template.read_text(encoding='utf-8')=='reviewer decision'
    assert digest(path)==before
