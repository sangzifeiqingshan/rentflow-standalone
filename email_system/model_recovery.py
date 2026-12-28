"""Recover unsent model failures once for each effective model configuration."""

import json
from .rentflow_agent.llm_client import configuration_fingerprint

MODEL_FAILURE_MARKERS = ('模型接口', '模型连接异常', '模型响应', '模型返回', '模型正文',
                         '模型连接暂时失败', '模型或接口链路',
                         '请配置 LLM_', '请设置 LLM_', 'RentFlow 客户回复生成暂时失败')


def recover_failed_replies(app, db, account_id, resume_reason, *, message_id=None):
    """Called inside the existing poll write transaction, before retry claiming."""
    manual = message_id is not None
    if not manual and (not app.config.get('LLM_API_KEY') or not app.config.get('LLM_BASE_URL')):
        return 0
    enabled = db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
    if not manual and not (enabled['value'] == '1' if enabled else app.config.get('AUTO_REPLY_ENABLED')):
        return 0
    fingerprint = configuration_fingerprint(app.config)
    failure_filter = 'm.id=?' if manual else ' OR '.join('m.error_message LIKE ?' for _ in MODEL_FAILURE_MARKERS)
    config_filter = '' if manual else ' AND m.model_config_hash<>?'
    params = (account_id, message_id) if manual else (
        account_id, fingerprint, *('%' + token + '%' for token in MODEL_FAILURE_MARKERS))
    rows = db.execute("""SELECT m.*,t.external_case_id FROM auto_reply_messages m
        JOIN auto_reply_threads t ON t.account_id=m.account_id AND t.thread_key=m.thread_key
        WHERE m.account_id=? AND m.status='failed' """ + config_filter + """
          AND m.outbound_id='' AND COALESCE(m.replied_at,'')=''
          AND t.state='waiting_customer' AND t.pending_id='' AND t.manual_handoff=0
        AND (""" + failure_filter + ") ORDER BY m.id LIMIT 50",
        params).fetchall()
    recovered = 0
    for row in rows:
        from .rental_contacts import canonical,registered,suppression
        peer=canonical(db,row['sender'],account_id,row['thread_key'])
        root=('case:'+row['external_case_id'][9:] if row['external_case_id'].startswith('rentflow:')
              else f"mail:{account_id}:{row['thread_key']}")
        if not registered(db,peer) or suppression(db,peer,root):
            continue
        reason = row['error_message'] or ''
        if (not manual and not any(token in reason for token in MODEL_FAILURE_MARKERS)) or any(
                token in reason for token in ('投递结果待确认', '部分提交')):
            continue
        inbound = db.execute("SELECT id,reply_job_id FROM external_inbound WHERE account_id=? AND message_id=?",
                             (account_id, row['message_id'])).fetchone()
        if inbound and inbound['reply_job_id']:
            continue  # Any already queued/submitted delivery keeps its existing outcome.
        if row['external_case_id'].startswith('rentflow:'):
            if not inbound:
                continue
            case_id = row['external_case_id'][9:]
            changed = db.execute("""UPDATE rentflow_cases SET state='active',attempts=0,error_message='',ready_at=CURRENT_TIMESTAMP,
                last_inbound_id=CASE WHEN last_inbound_id>=? THEN ? ELSE last_inbound_id END
                WHERE id=? AND account_id=? AND state IN ('active','failed') AND claim_token=''""",
                (inbound['id'], inbound['id'] - 1, case_id, account_id))
            if not changed.rowcount:
                continue
            conversation = 'case:' + case_id
            message = str(inbound['id'])
            status = 'forwarded'
        else:
            conversation = f"mail:{account_id}:{row['thread_key']}"
            message = row['message_id']
            status = 'retrying'
        # Old versions cached model configuration failures as finished turns.
        cached = db.execute('SELECT result_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',
                            (conversation, message)).fetchone()
        if cached:
            try:
                failed = json.loads(cached['result_json']).get('action') in ('failed', 'retry')
            except (ValueError, AttributeError):
                failed = False
            if failed:
                db.execute('DELETE FROM rentflow_turns WHERE conversation_key=? AND message_key=? AND result_json=?',
                           (conversation, message, cached['result_json']))
        changed=db.execute("""UPDATE auto_reply_messages SET status=?,retry_count=0,next_retry_at=NULL,
            error_message=?,model_config_hash=? WHERE id=? AND status='failed'""",
            (status, resume_reason, fingerprint, row['id']))
        recovered += bool(changed.rowcount)
    return recovered
