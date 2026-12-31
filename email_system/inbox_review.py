"""Read-only mail triage, independent of SMTP and model extraction success."""
import json
from .reply_details import message_kind

VIEWS={'all':'全部来信','useful':'可用信息','archived':'已归档通知','pending':'待整理业务邮件'}
BUSINESS_CATEGORIES={
    'identity_pending':'身份待补','quoted':'已有房源报价','clarify':'需澄清',
    'no_match':'无当前匹配','delivery_check':'待投递核对',
}


def _business_category(row,evidence,bucket,status):
    """Audit-aligned five-way business category for useful mail.

    Delivery uncertainty is checked first so a saved-but-unconfirmed reply is
    reconciled instead of being treated as settled content.
    """
    if bucket!='useful':
        return '','',''
    if status in ('uncertain','processing'):
        return 'delivery_check',BUSINESS_CATEGORIES['delivery_check'],'回复已保存但投递结果未确认；先核对真实回执，不重复发送。'
    requirements=evidence.get('requirements') if isinstance(evidence.get('requirements'),dict) else {}
    reply=str(evidence.get('reply') or '')
    text=reply.casefold()
    identity=evidence.get('identity_gate') or evidence.get('identity') or {}
    pending=identity.get('pending') if isinstance(identity,dict) else []
    quotes=evidence.get('quotes') or []
    req_status=str(requirements.get('status') or '')
    if pending or 'pending confirmation' in text:
        return 'identity_pending',BUSINESS_CATEGORIES['identity_pending'],'身份或联系人资料待补充确认；不会编造资料或使用法人姓名。'
    if quotes or row.get('has_property_content') or 'estimate only' in text or 'we have noted the quote' in text or 'we have noted the listing' in text:
        return 'quoted',BUSINESS_CATEGORIES['quoted'],'已收到房源或报价信息；按地址/套间保存，计费周期或总月租仍以对方确认为准。'
    if req_status in ('waiting_options','not_suitable') or 'do not have a suitable office' in text or 'does not meet our requirements' in text:
        return 'no_match',BUSINESS_CATEGORIES['no_match'],'当前没有符合面积/预算/条件的房源；保留后续推荐，不代表永久终止。'
    if req_status=='review_required' or requirements.get('clarification') or 'could you clarify' in text:
        return 'clarify',BUSINESS_CATEGORIES['clarify'],'对方信息或前提需要先澄清，再继续推进。'
    return 'clarify',BUSINESS_CATEGORIES['clarify'],'业务来信待确认具体条件；可用信息数不代表合格房源数。'


def classify(row):
    kind=message_kind(row);status=row['status'];error=row['error_message']or''
    if kind=='自动邮件' and status in ('replied','uncertain','processing','retrying','forwarded') and error!='系统邮箱或自动邮件':
        kind='业务来信'  # A human reply can retain an old automatic-reply subject.
    try:evidence=json.loads(row.get('evidence_json')or'{}')
    except (ValueError,TypeError):evidence={}
    if not isinstance(evidence,dict):evidence={}
    information=evidence.get('information')
    if not isinstance(information,list):information=[]
    if kind=='退信通知':
        bucket,label,reason='archived','已退信 · 已归档','这是投递失败通知，默认不列入可用信息；原文和原因保留。'
    elif evidence.get('stop_contact') is True or '停止联系'in error:
        bucket,label,reason='archived','已停止联系','此往来已停止，归档保留记录。'
    elif kind=='自动邮件' and row.get('has_property_content'):
        bucket,label,reason='useful','自动通知 · 含房源资料','附件或房源链接已识别出房源线索；仅用于后续核对，不自动向系统通知回复。'
    elif kind=='自动邮件' and any(isinstance(item,dict)and item.get('text')and item.get('evidence')for item in information):
        bucket,label,reason='useful','自动通知 · 有已提取线索','已保存有原文依据的联系人或返岗等线索；不当作房源条件确认。'
    elif kind=='自动邮件':
        bucket,label,reason='archived','自动通知 · 已归档','这是休假、离岗或系统自动回执，不当作房源确认；需要时可查看原文。'
    elif row.get('has_body'):
        bucket,label,reason='useful','业务来信 · 可跟进','已有业务正文，可查看对方问题或房源线索；不代表房源已符合租赁条件。'
    else:
        bucket,label,reason='pending','业务来信 · 待整理','尚无已保存正文，暂不判断为可用或无效；可打开详情查回原文。'
    if bucket=='archived':processing='无需自动回复' if status=='ignored'else'已归档，保留原处理记录'
    elif status=='uncertain':processing='回复投递待确认 · 禁止重复发送'
    elif status=='processing':processing='系统处理中 · 尚未确认回复成功'
    elif status=='retrying':processing='等待加州工作时段'if'加州'in error else'等待自动重试'
    elif status=='failed':processing='自动处理失败 · 查看原因'
    elif status=='handoff' and '审核' in error:processing='回复审核未通过 · 已阻止发送，待异常核对'
    elif status=='replied':processing='已自动回复 · 服务器已接收'
    elif status=='forwarded':processing='已进入自动协商流程'
    elif status=='ignored':processing='本轮未自动回复 · 查看原因'
    else:processing='已收信 · 等待处理'
    category,category_label,category_reason=_business_category(row,evidence,bucket,status)
    return {'message_kind':kind,'review_bucket':bucket,'review_label':label,'review_reason':reason,'processing_label':processing,
            'business_category':category,'business_category_label':category_label,'business_category_reason':category_reason}


def _sender_key(sender):
    return str(sender or '').strip().casefold()


def _contact_links(db):
    """Operator-level contact merges; thread-scoped cc links stay conversation-local."""
    try:
        rows=db.execute('SELECT alias,canonical,account_id,thread_key,source FROM rental_contact_links').fetchall()
    except Exception:
        return {}
    links={}
    for row in rows:
        alias=_sender_key(row['alias']);canonical=_sender_key(row['canonical'])
        if alias and canonical:links[alias]=(canonical,row['account_id'],row['thread_key'] or '',row['source'] or '')
    return links


def _contact_key(account_id,sender,links):
    email=_sender_key(sender)
    if not email:return ''
    seen=set()
    while email in links and email not in seen:
        seen.add(email)
        canonical,link_account,thread_key,source=links[email]
        if link_account is not None and link_account!=account_id:break
        if source!='operator' and link_account and thread_key:break
        if canonical==email:break
        email=canonical
    return email


def _message_summary(row):
    return {k:row.get(k) for k in ('id','sender','subject','received_at','status','message_kind',
        'review_label','business_category_label','processing_label','preview')}


def page(db,view='useful',query='',page=1,account_id=None):
    if view not in VIEWS:view='useful'
    # Only short previews and metadata are loaded; full MIME is read on demand.
    rows=[dict(r)for r in db.execute("""SELECT m.id,m.account_id,m.sender,m.subject,m.status,m.error_message,
        m.received_at,m.replied_at,m.thread_key,m.evidence_json,a.email_address account_email,r.result_json resource_json,
        CASE WHEN LENGTH(m.question)>0 OR LENGTH(c.body)>0 OR LENGTH(i.body)>0 THEN 1 ELSE 0 END has_body,
        COALESCE(NULLIF(SUBSTR(m.question,1,180),''),NULLIF(SUBSTR(c.body,1,180),''),SUBSTR(i.body,1,180),'') preview
        FROM auto_reply_messages m JOIN mail_accounts a ON a.id=m.account_id
        LEFT JOIN reply_detail_cache c ON c.reply_id=m.id
        LEFT JOIN reply_resources r ON r.reply_id=m.id
        LEFT JOIN external_inbound i ON i.account_id=m.account_id AND i.message_id=m.message_id
        ORDER BY m.id DESC""")]
    links=_contact_links(db)
    records=[];by_key={}
    for row in rows:
        try:row['has_property_content']=bool(json.loads(row.pop('resource_json') or '{}').get('has_property_content'))
        except (ValueError,TypeError):row['has_property_content']=False
        row.update(classify(row));row.pop('evidence_json',None)
        # Only real contact mail is grouped; bounces and pure automatic notices keep one row per message.
        sender_key=_contact_key(row['account_id'],row['sender'],links)
        if row['message_kind']=='业务来信' and sender_key:
            key=('contact',row['account_id'],sender_key);group_key=f'contact:{row["account_id"]}:{sender_key}'
        else:
            key=('message',row['id']);group_key=f'message:{row["id"]}'
        summary=_message_summary(row)
        existing=by_key.get(key)
        if existing:
            existing['messages'].append(summary);existing['message_count']+=1;existing['message_ids'].append(row['id'])
            continue
        record={**row,'group_key':group_key,'message_count':1,'message_ids':[row['id']],'messages':[summary]}
        by_key[key]=record;records.append(record)
    counts={k:0 for k in VIEWS};archive={'bounce':0,'automatic':0,'stopped':0}
    category_counts={k:0 for k in BUSINESS_CATEGORIES}
    for record in records:
        counts['all']+=1;counts[record['review_bucket']]+=1
        if record['business_category']:category_counts[record['business_category']]+=1
        if record['review_bucket']=='archived':archive['bounce'if record['message_kind']=='退信通知'else'automatic'if record['message_kind']=='自动邮件'else'stopped']+=1
    selected=[r for r in records if view=='all'or r['review_bucket']==view]
    search=query.strip().casefold()[:200]
    def matches(record):
        if account_id and record['account_id']!=account_id:return False
        if not search:return True
        text=' '.join([record['sender'] or '',record['subject'] or '',record['account_email'] or '',
            *[m['subject'] or '' for m in record['messages']],*[m['sender'] or '' for m in record['messages']]])
        return search in text.casefold()
    selected=[r for r in selected if matches(r)]
    total=len(selected);pages=max(1,(total+49)//50);page=max(1,min(int(page),pages))
    return {'metric':'replies','label':VIEWS[view],'unit':'条',
        'definition':'列表按联系人合并：同一我方邮箱下、同一发件邮箱（忽略大小写和首尾空白，并沿用操作员建立的联系人归并关系）的业务来信合并为一行，展示最近一封的判定、状态与处理进度，并标出共几封；点开可查看该联系人的全部来信。退信通知和自动通知等系统邮件仍逐封单列，不并入联系人。列表、各视图统计和业务分类按记录条数计数（联系人记录或系统通知封），不是邮件总封数；概览卡片的回复总数仍按邮件封数。可用信息数仅表示有业务正文的来信记录数，不是合格房源数，也不等于独立客户数。业务分类：身份待补 / 已有房源报价 / 需澄清 / 无当前匹配 / 待投递核对。',
        'view':view,'review_counts':counts,'archive_breakdown':archive,
        'business_category_counts':category_counts,'business_category_labels':BUSINESS_CATEGORIES,
        'rows':selected[(page-1)*50:page*50],'total':total,'page':page,'pages':pages,'query':query[:200]}
