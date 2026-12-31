"""Authenticated rental operations pages, registered after the primary routes."""
import json
import secrets
from io import BytesIO

from .routes import router, http_endpoint, login_required, request, current_runtime
from .http_api import jsonify, redirect, send_file
from .web_page import render_page
from .db import get_db,begin_write
from .rental_contacts import save_contact,list_contacts,approve_candidate,suppress,event,canonical,normalize
from .rental_workflow import workboard,update_case,export_cases,stamp


@router.get('/reply-memory')
@http_endpoint
@login_required
def reply_memory_page():
    from .reply_memory import page
    try:
        data=page(current_runtime,get_db(),env=request.args.get('environment') or None,
            company=request.args.get('company',''),contact=request.args.get('contact',''),
            property_ref=request.args.get('property_ref',''),status=request.args.get('status','all'),
            query=request.args.get('q',''),page=request.args.get('page',1,type=int))
    except ValueError as exc:return jsonify(error=str(exc)),400
    return render_page('reply_memory.html',**data)


@router.post('/reply-memory/sync')
@http_endpoint
@login_required
def reply_memory_sync():
    from .reply_memory import backfill
    db=get_db()
    try:
        result=backfill(current_runtime,db,env=request.form.get('environment') or None)
        db.commit()
    except ValueError as exc:
        db.rollback();return jsonify(error=str(exc)),400
    return redirect('/reply-memory',code=303)


@router.post('/reply-memory/{ident:int}/exclude')
@http_endpoint
@login_required
def reply_memory_exclude(ident):
    from .reply_memory import store,environment
    db=get_db()
    with store(current_runtime,db) as mem:
        row=mem.execute('SELECT id FROM reply_memory_records WHERE id=? AND environment=?',(ident,environment(current_runtime))).fetchone()
        if not row:return jsonify(error='记录不存在'),404
        mem.execute('INSERT INTO reply_memory_exclusions(record_id,reason) VALUES(?,?) ON CONFLICT(record_id) DO UPDATE SET reason=excluded.reason',
            (ident,'管理员标记不可复用'))
    db.commit()
    return redirect('/reply-memory',code=303)


@router.get('/inbox/replies/{ident:int}')
@http_endpoint
@login_required
def reply_detail_page(ident):
    from .reply_details import detail_page
    try:return render_page('reply_detail.html',**detail_page(current_runtime,ident))
    except LookupError:return jsonify(error='邮件记录不存在'),404


@router.post('/inbox/replies/{ident:int}/resources')
@http_endpoint
@login_required
def reply_resources_queue(ident):
    from .reply_resources import queue
    db=get_db()
    if not db.execute('SELECT 1 FROM auto_reply_messages WHERE id=?',(ident,)).fetchone():return jsonify(error='邮件不存在'),404
    queue(db,ident);db.commit();return redirect('/inbox/replies/'+str(ident),code=303)


@router.get('/inbox/replies/{ident:int}/files/{kind}/{file_id:int}')
@http_endpoint
@login_required
def reply_resource_file(ident,kind,file_id):
    db=get_db()
    if kind=='resource':row=db.execute('SELECT filename,data FROM reply_resource_files WHERE reply_id=? AND id=?',(ident,file_id)).fetchone()
    elif kind=='external':row=db.execute('''SELECT a.filename,a.data FROM external_attachments a JOIN external_inbound i ON i.id=a.inbound_id
        JOIN auto_reply_messages m ON m.account_id=i.account_id AND m.message_id=i.message_id
        WHERE m.id=? AND a.id=? AND a.direction='received' ''',(ident,file_id)).fetchone()
    else:row=None
    if not row or row['data'] is None:return jsonify(error='附件不存在'),404
    return send_file(BytesIO(bytes(row['data'])),as_attachment=True,download_name=row['filename'],mimetype='application/octet-stream')


@router.get('/call-requests')
@http_endpoint
@login_required
def call_requests_page():
    from .call_requests import page
    return render_page('call_requests.html',**page(get_db(),request.args.get('status','pending'),request.args.get('q','')))


@router.post('/call-requests/{ident:int}')
@http_endpoint
@login_required
def call_requests_update(ident):
    from .call_requests import update
    db=get_db()
    try:
        from .call_briefing import FIELDS
        details={key:request.form.get(key,'') for key in FIELDS if key in request.form}
        update(db,ident,request.form.get('status','pending'),request.form.get('assignee','').strip(),request.form.get('note','').strip(),details or None);db.commit()
        return redirect('/call-requests?status=all',code=303)
    except ValueError as exc:db.rollback();return jsonify(error=str(exc)),400


@router.get('/call-requests/export')
@http_endpoint
@login_required
def call_requests_export():
    status=request.args.get('status','all');query=request.args.get('q','')
    kind=request.args.get('format','xlsx').lower()
    if kind not in {'xlsx','csv'}:return jsonify(error='导出格式仅支持xlsx或csv'),400
    if kind=='xlsx':
        from .call_excel import export
        return send_file(BytesIO(export(get_db(),status,query)),as_attachment=True,
            download_name='phone-followups.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    from .call_requests import export
    return send_file(BytesIO(export(get_db(),status,query)),as_attachment=True,download_name='phone-followups.csv',mimetype='text/csv; charset=utf-8')


@router.get('/company-knowledge')
@http_endpoint
@login_required
def company_knowledge_page():
    from .company_library import library_page
    query=request.args.get('q','').strip()[:100]
    selected=request.args.get('company',0,type=int)
    return render_page('company_knowledge.html',**library_page(get_db(),query,selected))


@router.get('/company-knowledge/files/{ident:int}/download')
@http_endpoint
@login_required
def company_knowledge_file(ident):
    from pathlib import Path
    from .company_library import private_file
    try:
        filename,data=private_file(get_db(),Path(current_runtime.instance_path)/'company_library',ident)
        return send_file(BytesIO(data),as_attachment=True,download_name=filename,mimetype='application/octet-stream')
    except (ValueError,OSError):
        return jsonify(error='文件不存在或校验失败'),404


@router.get('/rental-ops')
@http_endpoint
@login_required
def rental_ops_page():
    from .local_ops import diagnostics
    return render_page('rental_ops.html',**diagnostics(current_runtime,get_db()))


@router.get('/rental-simulation')
@http_endpoint
@login_required
def rental_simulation_page():
    return _simulation_page(request.args.get('run_id',''))


def _simulation_page(ident=''):
    from .local_simulation import snapshot
    from .trial_scenarios import SCENARIOS
    import secrets
    try:return render_page('rental_simulation.html',**snapshot(get_db(),current_runtime,ident),client_key=secrets.token_hex(8),scenarios=SCENARIOS)
    except ValueError as error:return jsonify(error=str(error)),400


@router.post('/rental-simulation/{action}')
@http_endpoint
@login_required
def rental_simulation_action(action):
    from . import local_simulation
    db=get_db()
    try:
        local_simulation.require_demo(current_runtime)
        if action=='new':ident=local_simulation.create(db,current_runtime,request.form.get('label',''),request.form.get('with_profile')=='1')
        elif action in {'receive','retry'}:
            ident=request.form.get('run_id','')
            local_simulation.deliver(db,current_runtime,ident,request.form.get('scenario',''),request.form.get('client_key',''),request.form.get('down')=='1',action=='retry')
        elif action=='case':
            ident=request.form.get('run_id','')
            run=db.execute('SELECT * FROM local_simulation_runs WHERE id=?',(ident,)).fetchone()
            case_id=request.form.get('case_id',type=int)
            if not run or not db.execute('SELECT 1 FROM rental_application_cases WHERE id=? AND account_id=? AND recipient=?',(case_id,run['account_id'],run['peer'])).fetchone():raise ValueError('请选择本演练的申请')
            operation=request.form.get('operation');owner=request.form.get('owner','').strip();note=request.form.get('note','').strip()
            if not owner or not note:raise ValueError('请填写负责人和演练操作依据')
            if operation=='claim':
                from .rental_application import claim
                claim(db,case_id,owner,'[本地演练] '+note)
            elif operation in {'submitted','leased','lost'}:update_case(db,case_id,operation,owner,'[本地演练] '+note)
            else:raise ValueError('未知演练结果')
            db.commit()
        else:raise ValueError('未知本地演练操作')
        return _simulation_page(ident)
    except ValueError as error:db.rollback();return jsonify(error=str(error)),400


@router.api_route('/accounts/drafts/{ident:int}',methods=['GET','POST'])
@http_endpoint
@login_required
def account_draft_page(ident):
    from .account_drafts import edit
    db=get_db()
    try:
        if request.method=='POST':edit(db,ident,request.form)
        row=db.execute('SELECT id,email_address,label,config_json,config_issue FROM mail_account_drafts WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('待配置邮箱不存在或已启用')
        return render_page('account_draft.html',draft={**dict(row),'values':json.loads(row['config_json'])},form_key=secrets.token_hex(12))
    except ValueError as error:return jsonify(error=str(error)),400


@router.post('/accounts/drafts/{ident:int}/activate')
@http_endpoint
@login_required
def account_draft_activate(ident):
    from .account_drafts import activation_candidate
    from .routes import check_account,_insert_mail_account,additions_locked,LOCK_MESSAGE
    from .operating_mode import local_only
    db=get_db()
    try:
        if local_only(current_runtime):raise ValueError('本地模式不测试真实邮箱；账号已保存，可先使用本地收发演练')
        if additions_locked(db):raise ValueError(LOCK_MESSAGE)
        row=db.execute('SELECT * FROM mail_account_drafts WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('待配置邮箱不存在或已启用')
        candidate=activation_candidate(row);db.commit()
        status=check_account(current_runtime._get_current_object(),candidate)
        if any(status.values()):raise ValueError('连接测试未通过，账号仍在待配置区：SMTP '+(status['smtp'] or '成功')+'；IMAP '+(status['imap'] or '成功'))
        begin_write(db)
        current=db.execute('SELECT * FROM mail_account_drafts WHERE id=?',(ident,)).fetchone()
        if additions_locked(db) or not current or dict(current)!=dict(row):raise ValueError('账号信息或绑定限制已变化，请刷新重试')
        if db.execute('SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=?',(row['email_address'],)).fetchone():raise ValueError('该邮箱已绑定')
        _insert_mail_account(db,candidate,row['source_name'],row['file_sha256'])
        db.execute('DELETE FROM mail_account_drafts WHERE id=?',(ident,));db.commit()
        return redirect('/accounts')
    except ValueError as error:db.rollback();return jsonify(error=str(error)),400


def _trial_page(ident=''):
    from .rental_trial import snapshot
    from .trial_scenarios import SCENARIOS
    import secrets
    return render_page('rental_trial.html',**snapshot(current_runtime,ident),scenarios=SCENARIOS,client_key=secrets.token_urlsafe(18))


@router.get('/rental-trial')
@http_endpoint
@login_required
def rental_trial_page():
    from .rental_autonomy import enabled
    if enabled():return redirect('/rental-simulation')
    return _trial_page(request.args.get('run_id',''))


@router.post('/rental-trial/new')
@http_endpoint
@login_required
def rental_trial_new():
    from .rental_trial import new_run
    try:return _trial_page(new_run(current_runtime,request.form.get('label','')))
    except ValueError as exc:return jsonify(error=str(exc)),400


@router.post('/rental-trial/{ident}/{action}')
@http_endpoint
@login_required
def rental_trial_action(ident,action):
    from .rental_autonomy import enabled
    if enabled():return jsonify(error='逐轮人工审核模式已停用，请使用完整自动收发演练'),400
    from . import rental_trial
    from .rental_preferences import load_preferences
    try:
        if action in {'example','draft'}:
            if action=='example':
                from .trial_scenarios import scenario
                content,raw=scenario(request.form.get('scenario',''))
            else:content=request.form.get('content','');raw=json.loads(request.form.get('extraction','{}'))
            rental_trial.draft(current_runtime,ident,request.form.get('client_key',''),content,raw,load_preferences(get_db()))
        elif action=='review':
            flags=[]
            for name in ('incoming_effective','new_office_option'):
                value=request.form.get(name,'')
                if value not in ('','yes','no'):raise ValueError('来信标记无效')
                flags.append({'':None,'yes':True,'no':False}[value])
            rental_trial.review(current_runtime,ident,request.form.get('turn_id',type=int),request.form.get('decision'),request.form.get('reviewer',''),request.form.get('note',''),*flags)
        elif action=='outcome':
            rental_trial.outcome(current_runtime,ident,request.form.get('outcome'),request.form.get('reviewer',''),request.form.get('note',''))
        else:raise ValueError('未知试运行操作')
        return _trial_page(ident)
    except ValueError as exc:return jsonify(error=str(exc)),400


@router.get('/rental-trial/{ident}/export')
@http_endpoint
@login_required
def rental_trial_export(ident):
    from .rental_trial import snapshot
    try:data=snapshot(current_runtime,ident)
    except ValueError as exc:return jsonify(error=str(exc)),400
    return send_file(BytesIO(json.dumps(data,ensure_ascii=False,indent=2).encode('utf-8')),as_attachment=True,
                     download_name='local-trial.json',mimetype='application/json')


def mutate(callback,destination='/rental-work'):
    db=get_db();begin_write(db)
    try:
        callback(db);db.commit()
    except (ValueError,LookupError) as exc:
        db.rollback();return jsonify(error=str(exc)),400
    except Exception:db.rollback();raise
    return redirect(destination)


@router.get('/rental-contacts')
@http_endpoint
@login_required
def rental_contacts_page():
    if request.args.get('tab')=='archive':return _landlord_page('live')
    db=get_db()
    from .overview import directory
    query=request.args.get('q','').strip()[:200]
    rows=directory(db,query)
    total=len(rows);pages=max(1,(total+49)//50)
    page=max(1,min(request.args.get('page',1,type=int),pages))
    rows=rows[(page-1)*50:page*50]
    if rows:
        from .broker_directory import source_rows_for
        typed_profiles=source_rows_for(db,[r['email'] for r in rows])
        missing=[r['email'] for r in rows if r['email'] not in typed_profiles]
        profiles={}
        if missing:
            placeholders=','.join('?' for _ in missing)
            profiles={r['email']:json.loads(r['source_rows_json']) for r in db.execute(
                'SELECT email,source_rows_json FROM broker_contact_profiles WHERE email IN ('+placeholders+')',missing)}
        for row in rows:
            row['source_rows']=typed_profiles.get(row['email']) or profiles.get(row['email'],[])
            row['aliases']=[r['alias'] for r in db.execute('SELECT alias FROM rental_contact_links WHERE canonical=?',(row['email'],))]
    return render_page('rental_contacts.html',contacts=rows,query=query,page=page,pages=pages,total=total,
        candidates=db.execute("SELECT id,account_id,message_id,sender,canonical,thread_key,subject,preview,status,note,created_at FROM rental_contact_candidates ORDER BY id DESC LIMIT 100").fetchall(),
        accounts=db.execute('SELECT id,label,email_address FROM mail_accounts ORDER BY id').fetchall(),
        suppressions=db.execute('SELECT * FROM rental_suppressions ORDER BY created_at DESC').fetchall())


@router.post('/rental-contacts/save')
@http_endpoint
@login_required
def rental_contact_save():
    return mutate(lambda db:save_contact(db,request.form.get('email'),request.form.get('label',''),
        request.form.get('timezone',''),request.form.get('account_id',type=int)),'/rental-contacts')


@router.post('/rental-contacts/candidates/{candidate_id:int}/{action}')
@http_endpoint
@login_required
def rental_candidate_action(candidate_id,action):
    def change(db):
        if action=='approve':approve_candidate(db,candidate_id)
        elif action=='reject':db.execute("UPDATE rental_contact_candidates SET status='rejected' WHERE id=? AND status='pending'",(candidate_id,))
        else:raise ValueError('未知操作')
    return mutate(change,'/rental-contacts')


@router.post('/rental-contacts/suppression')
@http_endpoint
@login_required
def rental_contact_stop():
    def change(db):
        scope=request.form.get('scope');target=request.form.get('target','').strip();reason=request.form.get('reason','').strip()
        if scope not in {'contact','conversation','office'} or not target or not reason:raise ValueError('请填写范围、目标和处理依据')
        if scope=='contact':target=canonical(db,normalize(target))
        if request.form.get('action')=='resume':
            db.execute('DELETE FROM rental_suppressions WHERE scope=? AND target=?',(scope,target))
            event(db,'contact.resumed',{'scope':scope,'target':target,'reason':reason},actor='operator')
        else:suppress(db,scope,target,reason)
    return mutate(change,'/rental-contacts')


@router.get('/rental-work')
@http_endpoint
@login_required
def rental_work_page():
    db=get_db();data=workboard(db,query=request.args.get('q','')[:300],
        pages={key:request.args.get(key+'_page',1,type=int) for key in ('cases','tasks','materials','receipts','attachments','events')},
        applications=request.args.get('view')=='applications')
    from .rental_preferences import load_preferences
    data['preferences']=load_preferences(db)
    setting=db.execute("SELECT value FROM settings WHERE key='rental_followup_enabled'").fetchone()
    data['followup_enabled']=setting['value']=='1' if setting else bool(current_runtime.config.get('RENTAL_FOLLOWUP_ENABLED'))
    from .rental_fulfillment import documents,company_fields
    from .rental_execution import configuration
    data.update(company_documents=documents(db),company_fields=company_fields(db),execution_services=configuration(current_runtime))
    return render_page('rental_work.html',**data)


@router.post('/rental-work/autonomy-policy')
@http_endpoint
@login_required
def rental_autonomy_policy_save():
    from .rental_autonomy import save_policy
    return mutate(lambda db:save_policy(db,request.form),'/rental-work?view=settings')


@router.post('/rental-work/company-fields')
@http_endpoint
@login_required
def rental_company_fields_save():
    from .rental_fulfillment import save_fields,FIELDS
    return mutate(lambda db:save_fields(db,{key:request.form.get(key,'') for key in FIELDS if key in request.form}),'/rental-work?view=settings')


@router.post('/rental-work/company-documents')
@http_endpoint
@login_required
def rental_company_document_save():
    def change(db):
        from .rental_fulfillment import save_document
        upload=request.files.get('file')
        if not upload or request.form.get('authorized')!='1':raise ValueError('请选择文件并确认允许系统按申请需求自动发送')
        save_document(db,request.form.get('role'),request.form.get('category'),upload.filename,upload.read(8*1024**2+1),upload.content_type)
    return mutate(change,'/rental-work?view=materials')


@router.post('/rental-work/company-documents/{ident:int}/disable')
@http_endpoint
@login_required
def rental_company_document_disable(ident):
    return mutate(lambda db:db.execute('UPDATE rental_company_documents SET enabled=0 WHERE id=?',(ident,)),'/rental-work?view=materials')


@router.get('/rental-work/company-documents/{ident:int}/download')
@http_endpoint
@login_required
def rental_company_document_download(ident):
    row=get_db().execute('SELECT filename,data FROM rental_company_documents WHERE id=?',(ident,)).fetchone()
    if not row:return jsonify(error='文件不存在'),404
    return send_file(BytesIO(bytes(row['data'])),as_attachment=True,download_name=row['filename'],mimetype='application/octet-stream')


@router.post('/api/v1/rental-execution/receipts')
@http_endpoint
def rental_execution_receipt():
    from .routes import integration_required
    @integration_required
    def accept():
        from .rental_execution import receive
        from .operating_mode import local_only
        if local_only(current_runtime):return jsonify(error='本地演练不接受外部正式办理回执'),400
        db=get_db();begin_write(db)
        try:
            result=receive(current_runtime,db,request.get_json());db.commit()
            return jsonify(result),200
        except (ValueError,TypeError,KeyError):
            db.rollback();return jsonify(error='回执未通过来源、关联、条件或费用核对，请检查连接服务记录'),400
    return accept()


@router.post('/api/v1/integrations/mail-delivery-receipts')
@http_endpoint
def mail_delivery_receipt():
    from .routes import integration_required
    @integration_required
    def accept():
        from .delivery_recovery import receive
        db=get_db();begin_write(db)
        try:
            result=receive(current_runtime,db,request.get_json());db.commit()
            return jsonify(result),200
        except (ValueError,TypeError,KeyError):
            db.rollback();return jsonify(error='投递回执来源、依据或关联未通过核对'),400
    return accept()


@router.post('/rental-work/preferences')
@http_endpoint
@login_required
def rental_preferences_save():
    from .rental_preferences import save_preferences,FIELDS
    return mutate(lambda db:save_preferences(db,{field:request.form.get(field,'') for field in FIELDS}))


@router.post('/rental-work/followup')
@http_endpoint
@login_required
def rental_followup_switch():
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(current_runtime.config):
        return mutate(lambda db:db.execute("INSERT INTO settings(key,value) VALUES('rental_followup_enabled','0') ON CONFLICT(key) DO UPDATE SET value='0'"))
    return mutate(lambda db:db.execute("INSERT INTO settings(key,value) VALUES('rental_followup_enabled',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",('1' if request.form.get('enabled')=='1' else '0',)))


@router.post('/rental-work/cases/{case_id:int}')
@http_endpoint
@login_required
def rental_case_action(case_id):
    return mutate(lambda db:update_case(db,case_id,request.form.get('action'),request.form.get('owner',''),request.form.get('note',''),request.form.getlist('fields')))


@router.post('/rental-work/tasks/{task_id:int}')
@http_endpoint
@login_required
def rental_task_action(task_id):
    from .rental_autonomy import enabled
    if enabled():return jsonify(error='全自动模式由调度与可信回执推进事项，不使用旧人工任务决定入口'),400
    def change(db):
        row=db.execute('SELECT * FROM rental_tasks WHERE id=?',(task_id,)).fetchone()
        if not row:raise ValueError('任务不存在')
        owner=request.form.get('owner','').strip();note=request.form.get('note','').strip();action=request.form.get('action')
        if not owner or not note:raise ValueError('请填写处理人和处理依据')
        if action in {'done','cancelled'}:
            if row['kind']=='fee_decision' and action=='done':raise ValueError('费用请明确选择交申请审核、继续协商或不接受，不能用普通完成代替决定')
            db.execute('UPDATE rental_tasks SET status=?,owner=?,note=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(action,owner,note,task_id))
        elif action=='reschedule':
            if row['kind']=='opening':raise ValueError('首次询价请先配置联系人时区；已有发送任务请在发送记录中重试')
            if row['status'] in {'sent','uncertain','queued'}:raise ValueError('已排队、已发送或投递待确认的任务不能直接重排')
            from datetime import datetime
            due=request.form.get('due_at','').strip()
            try:datetime.strptime(due,'%Y-%m-%d %H:%M:%S')
            except ValueError:raise ValueError('请填写UTC时间：YYYY-MM-DD HH:MM:SS') from None
            db.execute("UPDATE rental_tasks SET status='open',due_at=?,owner=?,note=? WHERE id=?",(due,owner,note,task_id))
        elif action in {'accepted_for_application','negotiate','declined'}:
            if row['kind']!='fee_decision':raise ValueError('只有报价待办可以记录费用决定')
            if row['status'] not in {'open','blocked'}:raise ValueError('该报价已处理或已被更新，请操作最新报价')
            payload=json.loads(row['payload_json']);payload['stage']=action
            db.execute("UPDATE rental_tasks SET status='done',payload_json=?,owner=?,note=? WHERE id=?",(json.dumps(payload,ensure_ascii=False),owner,note,task_id))
            if action=='negotiate':
                from .rental_application import claim
                case=db.execute('SELECT status FROM rental_application_cases WHERE id=?',(row['case_id'],)).fetchone()
                if not case or case['status'] not in {'ready_for_application','review_required','application_in_progress'}:
                    raise ValueError('请在条件问清并进入人工审核后决定是否退回议价')
                if case['status']!='application_in_progress':claim(db,row['case_id'],owner,note)
                update_case(db,row['case_id'],'return_questions',owner,note,[payload['field']])
                returned=db.execute("SELECT id,payload_json FROM rental_tasks WHERE case_id=? AND kind='return_question' ORDER BY id DESC LIMIT 1",(row['case_id'],)).fetchone()
                request_payload=json.loads(returned['payload_json']);request_payload['request_lower_fee']=True
                db.execute('UPDATE rental_tasks SET payload_json=? WHERE id=?',(json.dumps(request_payload),returned['id']))
        else:raise ValueError('未知待办操作')
        event(db,'task.'+action,{'task_id':task_id,'note':note},row['root_key'],row['case_id'],owner)
    return mutate(change)


@router.post('/rental-work/materials')
@http_endpoint
@login_required
def rental_material_action():
    from .rental_autonomy import enabled
    if enabled():return jsonify(error='全自动模式由材料解析及已配置服务记录核对结果，不要求人工核验'),400
    def change(db):
        material_id=request.form.get('id',type=int);owner=request.form.get('owner','').strip();note=request.form.get('note','').strip()
        status=request.form.get('status');kind=request.form.get('material_type','unclassified')
        if not owner or not note or status not in {'promised','received_unverified','verified','rejected'}:raise ValueError('请填写核验人、依据和有效状态')
        if kind not in {'interior_video','exterior_video','company_sign_outdoor','water_bill','electricity_bill','garbage_bill','internet_bill','unclassified'}:raise ValueError('材料类别无效')
        if status=='verified' and kind=='unclassified':raise ValueError('核验前请明确材料内容，不能将待分类文件标记为通过')
        row=db.execute('SELECT * FROM rental_materials WHERE id=?',(material_id,)).fetchone()
        if row is None:
            if material_id:raise ValueError('材料不存在')
            case_id=request.form.get('case_id',type=int);attachment_id=request.form.get('attachment_id',type=int)
            attached=db.execute('''SELECT a.filename FROM external_attachments a JOIN external_inbound i ON i.id=a.inbound_id
                JOIN rental_application_cases c ON c.account_id=i.account_id AND c.thread_key=i.thread_key
                WHERE c.id=? AND a.id=? AND a.direction='received' AND a.data IS NOT NULL''',(case_id,attachment_id)).fetchone()
            if not attached:raise ValueError('请选用该办公室对应邮件会话中已收到的真实附件')
            result=db.execute("INSERT INTO rental_materials(case_id,material_type,status,attachment_id,filename) VALUES(?,?,'received_unverified',?,?) ON CONFLICT(case_id,material_type,filename) DO UPDATE SET attachment_id=excluded.attachment_id,status='received_unverified',verified_by='' RETURNING id",(case_id,kind,attachment_id,attached['filename'])).fetchone()['id']
            material_id=result
            row=db.execute('SELECT * FROM rental_materials WHERE id=?',(material_id,)).fetchone()
        if status in {'verified','received_unverified'}:
            attachment=db.execute('''SELECT a.data FROM external_attachments a JOIN external_inbound i ON i.id=a.inbound_id
                JOIN rental_application_cases c ON c.account_id=i.account_id AND c.thread_key=i.thread_key
                WHERE a.id=? AND c.id=? AND a.direction='received' ''',(row['attachment_id'],row['case_id'])).fetchone()
            if not attachment or not attachment['data']:raise ValueError('尚未收到可读取的材料文件，不能标记已收到或已核验')
        db.execute('UPDATE rental_materials SET material_type=?,status=?,verified_by=?,note=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(kind,status,owner if status=='verified' else '',note,material_id))
        event(db,'material.'+status,{'id':material_id,'note':note},case_id=row['case_id'],actor=owner)
    return mutate(change)


@router.get('/rental-work/materials/{material_id:int}/download')
@http_endpoint
@login_required
def rental_material_download(material_id):
    row=get_db().execute('SELECT a.data,a.filename,a.content_type FROM rental_materials m JOIN external_attachments a ON a.id=m.attachment_id WHERE m.id=?',(material_id,)).fetchone()
    if not row or not row['data']:return jsonify(error='材料文件尚未收到'),404
    return send_file(BytesIO(bytes(row['data'])),as_attachment=True,download_name=row['filename'],mimetype='application/octet-stream')


@router.get('/rental-work/export')
@http_endpoint
@login_required
def rental_handoff_export():
    return send_file(BytesIO(export_cases(get_db())),as_attachment=True,download_name='rental-handoff.csv',mimetype='text/csv; charset=utf-8')


@router.get('/rental-lab')
@http_endpoint
@login_required
def rental_lab_page():
    from .rental_lab import readiness
    return render_page('rental_lab.html',readiness=readiness(current_runtime,get_db()))


@router.post('/rental-lab')
@http_endpoint
@login_required
def rental_lab_turn():
    from .rental_lab import replay,readiness
    db=get_db()
    try:
        raw=json.loads(request.form.get('extraction','{}'))
        result=replay(current_runtime,db,request.form.get('session_id',''),request.form.get('content',''),raw,request.form.get('mode')=='model');db.commit()
    except (ValueError,RuntimeError) as exc:
        db.rollback();return jsonify(error=str(exc)),400
    return render_page('rental_lab.html',result=result,readiness=readiness(current_runtime,db))


@router.get('/landlord-knowledge')
@http_endpoint
@login_required
def landlord_knowledge_page():
    from .rental_autonomy import enabled
    if not enabled():return _landlord_page(request.args.get('environment','live'))
    # Preserve old bookmarks and the explicit isolated test environment.
    if request.args.get('environment')=='test':return _landlord_page('test')
    from urllib.parse import urlencode
    params={k:request.args.get(k,'') for k in ('mailbox','landlord','q','page') if request.args.get(k)}
    return redirect('/rental-contacts?'+urlencode({'tab':'archive',**params}))


@router.get('/landlord-test-knowledge')
@http_endpoint
@login_required
def landlord_test_knowledge_page():
    return _landlord_page('test')


def _landlord_page(environment):
    from .landlord_knowledge import store,search
    try:
        with store(current_runtime,environment,get_db() if environment=='live' else None) as archive:
            data=search(archive,environment,mailbox=request.args.get('mailbox',''),landlord=request.args.get('landlord',''),
                        q=request.args.get('q',''),page=request.args.get('page',1,type=int))
            if environment=='test':
                data['imports']=[dict(row) for row in archive.execute('SELECT id,filename,created_at FROM landlord_archive_imports ORDER BY id DESC LIMIT 100')]
    except ValueError as exc:return jsonify(error=str(exc)),400
    return render_page('landlord_knowledge.html',**data),200,{'Cache-Control':'no-store'}


@router.post('/landlord-knowledge/sync')
@http_endpoint
@login_required
def landlord_knowledge_sync():
    from .landlord_knowledge import backfill_live
    if request.form.get('environment','live')!='live':return jsonify(error='测试库不能同步正式邮箱记录'),400
    return mutate(lambda db:backfill_live(db),'/rental-contacts?tab=archive')


@router.post('/landlord-knowledge/import-test')
@http_endpoint
@login_required
def landlord_knowledge_import_test():
    from .landlord_knowledge import import_test,store,search
    upload=request.files.get('file')
    if request.form.get('environment')!='test':return jsonify(error='历史邮件只能明确导入 test 环境'),400
    if not upload or not upload.filename:return jsonify(error='请选择历史邮件文件'),400
    try:
        result=import_test(current_runtime,upload,request.form.get('mailbox',''),request.form.get('landlord',''))
        with store(current_runtime,'test') as archive:
            data=search(archive,'test')
            data['imports']=[dict(row) for row in archive.execute('SELECT id,filename,created_at FROM landlord_archive_imports ORDER BY id DESC LIMIT 100')]
    except ValueError as exc:return jsonify(error=str(exc)),400
    return render_page('landlord_knowledge.html',**data,import_result=result),200,{'Cache-Control':'no-store'}


@router.get('/landlord-knowledge/test-imports/{import_id:int}/download')
@http_endpoint
@login_required
def landlord_test_original(import_id):
    from .landlord_knowledge import store
    with store(current_runtime,'test') as archive:
        row=archive.execute('SELECT filename,data FROM landlord_archive_imports WHERE id=?',(import_id,)).fetchone()
        if not row:return jsonify(error='测试导入文件不存在'),404
        return send_file(BytesIO(bytes(row['data'])),as_attachment=True,download_name=row['filename'],mimetype='application/octet-stream')


@router.get('/landlord-knowledge/import-template')
@http_endpoint
@login_required
def landlord_import_template():
    import csv,io
    buffer=io.StringIO();writer=csv.writer(buffer)
    writer.writerow(['mailbox','landlord_email','sender','subject','body','message_id','received_at','property_reference','direction'])
    writer.writerow(['our-test@example.com','landlord@example.com','landlord@example.com','[DEMO] Office enquiry',
        'Suite A rent is USD 4200 per month.','<historical-demo@example.com>','2026-01-01 12:00:00','Suite A','inbound'])
    return send_file(BytesIO(('\ufeff'+buffer.getvalue()).encode('utf-8')),as_attachment=True,download_name='landlord-test-import-template.csv',mimetype='text/csv; charset=utf-8')
