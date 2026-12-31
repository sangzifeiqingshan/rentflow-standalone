"""Read-only mailbox lookup for historical processing records; never sends mail."""
from urllib.parse import urlencode
import imaplib
from .db import get_db
from .rental_location_policy import render_location_policy


def message_kind(row):
    sender=(row['sender']or'').lower();subject=(row['subject']or'').lower()
    if any(x in sender for x in ('mailer-daemon','postmaster')) or any(x in subject for x in ('delivery status notification','undelivered mail','undeliverable','failure notice','退信')):
        return '退信通知'
    if row['error_message']=='系统邮箱或自动邮件' or any(x in subject for x in ('automatic reply','auto-reply','out of office')):
        return '自动邮件'
    return '业务来信'


def fetch_original(app,account,message_id):
    from .inbox import _open_inbox,_read_detail
    if not message_id or len(message_id)>998 or any(c in message_id for c in '\r\n\x00'):
        raise ValueError('邮件缺少可用于查询的有效Message-ID')
    term='"'+message_id.replace('\\','\\\\').replace('"','\\"')+'"'
    with _open_inbox(app,account) as (client,validity):
        status,data=client.uid('SEARCH',None,'HEADER','Message-ID',term)
        if status!='OK':raise RuntimeError('原邮件查询失败，请稍后重试')
        uids=(data[0]or b'').split() if data else []
        for candidate in uids[-5:]:
            if not candidate.isdigit():continue
            detail,error=_read_detail(client,int(candidate))
            if detail and detail.get('message_id','').strip()==message_id.strip():
                return detail['body'],int(candidate),validity
    raise ValueError('收件箱中未找到原邮件，可能已移动或删除；请到对应邮箱搜索Message-ID')


def read_detail(app,reply_id,*,allow_remote=True):
    db=get_db()
    row=db.execute('SELECT m.*,a.email_address account_email FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id WHERE m.id=?',(reply_id,)).fetchone()
    if not row:raise LookupError('邮件处理记录不存在')
    row=dict(row);cached=db.execute('SELECT * FROM reply_detail_cache WHERE reply_id=?',(reply_id,)).fetchone()
    resource=db.execute('SELECT source_body FROM reply_resources WHERE reply_id=?',(reply_id,)).fetchone()
    body=row['question']or(resource['source_body'] if resource else '')or'';source='收件记录';uid=validity=None;error=''
    if cached:
        body=cached['body'];uid=cached['message_uid'];validity=cached['uid_validity'];source='已缓存原邮件'
    elif not body:
        inbound=db.execute('SELECT body FROM external_inbound WHERE account_id=? AND message_id=?',(row['account_id'],row['message_id'])).fetchone()
        if inbound and inbound['body']:body=inbound['body'];source='会话原文'
        elif not allow_remote:
            error='原文尚未保存在本地；可点击下方后台读取原文及识别资料，完成后刷新本页。'
        else:
            account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone());db.commit()
            try:
                body,uid,validity=fetch_original(app,account,row['message_id']);source='邮箱原邮件'
                db.execute('INSERT INTO reply_detail_cache(reply_id,body,message_uid,uid_validity) VALUES(?,?,?,?) ON CONFLICT(reply_id) DO NOTHING',(reply_id,body,uid,validity));db.commit()
            except (ValueError,RuntimeError,OSError,imaplib.IMAP4.error) as exc:
                db.rollback();error=str(exc) if isinstance(exc,ValueError)else'暂时无法连接邮箱读取原文，请稍后重试或打开收件箱查看'
    params={'account_id':row['account_id']}
    if uid is not None:params.update(uid=uid,validity=validity)
    from .inbox_review import classify
    from .reply_resources import view as resources_view
    resources=resources_view(db,reply_id)
    detail={**{k:row[k]for k in ('id','sender','subject','account_email','status','error_message','reply_body','received_at','replied_at','message_id','next_retry_at','delivery_stage','outbound_id')}}
    detail['reply_body']=render_location_policy(detail.get('reply_body') or '')
    return {**detail,
        **classify({**row,'has_body':bool(body),'has_property_content':resources.get('has_property_content')}),
        'question':body,'message_kind':message_kind(row),'body_source':source,'body_error':error,
        'detail_href':f'/inbox/replies/{reply_id}','progress_href':f'/inbox/replies/{reply_id}#contact-progress',
        'resources':resources,'account_id':row['account_id'],
        'inbox_href':('/inbox?'+urlencode(params)) if uid is not None else f'/inbox/replies/{reply_id}#original'}


def detail_page(app,reply_id):
    detail=read_detail(app,reply_id,allow_remote=False);db=get_db()
    from .rental_application import contact_cases
    detail['cases']=contact_cases(db,detail['account_id'],detail['sender'])
    from .rental_board import application_board,pending_board
    detail['boards']=[application_board(db,case) for case in detail['cases']]
    from .rentflow_progress import get_progress,list_events
    from .rental_branches import legacy_branch_groups
    known={b['progress']['conversation_key'] for b in detail['boards']}
    for legacy in db.execute('SELECT conversation_key FROM rentflow_case_progress WHERE account_id=? AND LOWER(TRIM(recipient))=? ORDER BY updated_at DESC',(detail['account_id'],detail['sender'].strip().lower())):
        if legacy['conversation_key'] in known:continue
        board=get_progress(db,conversation_key=legacy['conversation_key'])
        if board:
            board['events']=list_events(db,legacy['conversation_key']);board['title']='租赁流程看板（历史记录）'
            board['stage_branches']=legacy_branch_groups(board)
            detail['boards'].append(board)
    if not detail['boards']:detail['boards']=[pending_board(db,detail)]
    detail['history']=[dict(r) for r in db.execute('''SELECT id,subject,question,reply_body,status,error_message,received_at,replied_at
        FROM auto_reply_messages WHERE account_id=? AND LOWER(TRIM(sender))=? ORDER BY id DESC LIMIT 50''',(detail['account_id'],detail['sender'].strip().lower()))]
    for item in detail['history']:
        item['reply_body']=render_location_policy(item.get('reply_body') or '')
    detail['calls']=[dict(r) for r in db.execute('''SELECT id,status,assignee,note,request_text FROM rental_call_requests
        WHERE account_id=? AND recipient=? ORDER BY id DESC''',(detail['account_id'],detail['sender']))]
    from .company_library import company_for_conversation
    thread=db.execute('SELECT thread_key FROM auto_reply_messages WHERE id=?',(reply_id,)).fetchone()
    company=company_for_conversation(db,f"mail:{detail['account_id']}:{thread['thread_key']}")
    detail['company_name']=company['legal_name'] if company else ''
    import json
    saved=db.execute('SELECT evidence_json FROM auto_reply_messages WHERE id=?',(reply_id,)).fetchone()
    try:
        audit=json.loads(saved['evidence_json'] or '{}')
        detail['history_memory']=audit.get('history_memory') if isinstance(audit,dict) else None
    except (ValueError,TypeError):detail['history_memory']=None
    from .reply_pipeline import last_report
    detail['reply_pipeline']=last_report(db,detail['account_id'],detail['message_id'])
    return detail
