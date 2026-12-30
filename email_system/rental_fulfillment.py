"""Sender-authorized application documents. Mail cannot modify company data."""
import hashlib
import io
import json
import re
import subprocess
import sys
from pathlib import PurePath

ROLES={'tenant':'承租方B公司','guarantor':'担保方A公司'}
CATEGORIES={'registration':'公司注册文件','tax_letter':'税号文件','guarantee':'担保文件','proof_of_funds':'资金证明','application_form':'已填写申请表'}
FIELDS={role+'_'+field for role in ROLES for field in ('legal_name','registration_number','ein','address','contact_name','contact_email','contact_phone','business_activity')}
FIELD_ALIASES={
 'tenantcompany':'tenant_legal_name','tenantlegalname':'tenant_legal_name','companyb':'tenant_legal_name',
 'businessname':'tenant_legal_name','companyname':'tenant_legal_name','tenantname':'tenant_legal_name',
 'tenantein':'tenant_ein','ein':'tenant_ein','taxid':'tenant_ein',
 'tenantaddress':'tenant_address','businessaddress':'tenant_address',
 'contactname':'tenant_contact_name','contactemail':'tenant_contact_email','email':'tenant_contact_email',
 'contactphone':'tenant_contact_phone','phone':'tenant_contact_phone','businessactivity':'tenant_business_activity',
 'guarantorcompany':'guarantor_legal_name','guarantorname':'guarantor_legal_name','companya':'guarantor_legal_name',
 'guarantorein':'guarantor_ein','guarantoraddress':'guarantor_address',
}


def company_fields(db):
    row=db.execute("SELECT value FROM settings WHERE key='rental_company_fields'").fetchone()
    return json.loads(row['value']) if row else {}


def configuration_hash(db):
    from .rental_autonomy import policy
    content={'policy':policy(db),'fields':company_fields(db),'documents':documents(db),
        'company_library':[dict(r) for r in db.execute('SELECT id,source_sha256 FROM company_profiles ORDER BY id')],
        'company_bindings':[dict(r) for r in db.execute('SELECT account_id,company_id FROM company_mailbox_bindings ORDER BY account_id')]}
    return hashlib.sha256(json.dumps(content,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def save_fields(db,values):
    if not isinstance(values,dict) or set(values)-FIELDS:raise ValueError('公司字段不支持或角色不明确')
    saved=company_fields(db)
    for key,value in values.items():
        if not isinstance(value,str) or len(value)>1000:raise ValueError('公司字段须为最多1000字的文字')
        saved[key]=value.strip()
    db.execute("INSERT INTO settings(key,value) VALUES('rental_company_fields',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(saved,ensure_ascii=False),))
    return saved


def documents(db):
    return [dict(r) for r in db.execute("SELECT id,role,category,filename,content_type,sha256,enabled,created_at FROM rental_company_documents WHERE category<>'application_form' ORDER BY id DESC")]


def save_document(db,role,category,filename,data,content_type='',*,generated=False):
    if role not in ROLES or category not in CATEGORIES or (category=='application_form' and not generated):raise ValueError('请选择正确公司角色和文件类别')
    if not isinstance(data,bytes) or not data or len(data)>8*1024**2:raise ValueError('申请文件须为非空文件，最大8MB')
    filename=PurePath(str(filename).replace('\\','/')).name
    if not filename or len(filename)>200 or re.search(r'[\r\n\x00]',filename):raise ValueError('申请文件名无效')
    from .attachment_detection import detect_type
    if filename.lower().endswith('.txt'):
        data.decode('utf-8');kind='txt'
        if b'\x00' in data:raise ValueError('文本文件包含无效内容')
    else:kind,_=detect_type(data,filename,content_type)
    if kind not in {'pdf','docx','xlsx','txt','png','jpg','jpeg'}:raise ValueError('请提供PDF、Office、文本或图片文件')
    mime={'pdf':'application/pdf','docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document','xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','txt':'text/plain','png':'image/png','jpg':'image/jpeg','jpeg':'image/jpeg'}[kind]
    digest=hashlib.sha256(data).hexdigest()
    row=db.execute('SELECT id FROM rental_company_documents WHERE role=? AND category=? AND sha256=?',(role,category,digest)).fetchone()
    if row:return row['id']
    return db.execute('INSERT INTO rental_company_documents(role,category,filename,content_type,data,sha256) VALUES(?,?,?,?,?,?) RETURNING id',(role,category,filename,mime,data,digest)).fetchone()['id']


def requested_documents(text):
    """Only explicit current requests can select company files, never filenames."""
    from .mail_content import current_business_text
    text=current_business_text(text)
    requests=[]
    for clause in re.split(r'[\n.;。；]+',text):
        if not re.search(r'\b(?:send|provide|attach|need|require|required|submit|upload)\b|提供|提交|补交|需要',clause,re.I):continue
        # Ambiguous A/B reversal is never repaired by guessing the legal roles.
        if re.search(r'company\s*A.{0,12}(?:tenant|lessee)|company\s*B.{0,12}guarant|A公司.{0,8}承租|B公司.{0,8}担保',clause,re.I):continue
        roles=['guarantor'] if re.search(r'guarantor|company\s*A\b|担保|A公司',clause,re.I) else ['tenant']
        if roles==['guarantor'] and re.search(r'company\s*B\b|tenant.{0,25}(?:and|,).{0,25}guarantor|both companies|两家|B公司',clause,re.I):roles=['tenant','guarantor']
        for category,pattern in {'registration':r'registrat|incorporat|formation|营业执照|注册文件',
            'tax_letter':r'\bEIN\b|tax.{0,15}(?:letter|document|certificate)|税号',
            'guarantee':r'guarant(?:ee|y).{0,15}(?:letter|document|agreement)|担保(?:函|文件|书)',
            'proof_of_funds':r'proof of funds|bank statement|资金证明|银行流水'}.items():
            if re.search(pattern,clause,re.I):
                for role in roles:
                    item={'role':role,'category':category}
                    if item not in requests:requests.append(item)
    return requests


def package(db,state,content,case=None):
    auto=state.get('automation',{})
    if not (auto.get('application_proposed') or auto.get('application_delivered')) or auto.get('phase') not in {'application_preparing','application_sent','awaiting_contract','awaiting_handover'}:return {'references':[],'missing':[]}
    requests=requested_documents(content)
    # Earlier unresolved requests remain pending until configuration is supplied.
    for item in auto.get('document_requests',[]):
        if item not in requests:requests.append(item)
    references=[];missing=[]
    for item in requests:
        row=db.execute('SELECT id,sha256 FROM rental_company_documents WHERE role=? AND category=? AND enabled=1 ORDER BY id DESC LIMIT 1',(item['role'],item['category'])).fetchone()
        if not row:missing.append(item);continue
        if case and db.execute('SELECT 1 FROM rental_document_deliveries WHERE case_id=? AND document_id=?',(case['id'],row['id'])).fetchone() and not requested_documents(content):continue
        references.append({'id':row['id'],'sha256':row['sha256']})
    auto['document_requests']=requests;auto['missing_documents']=missing
    return {'references':references,'missing':missing}


def package_note(db,pack):
    lines=[]
    if pack['references']:
        names=[db.execute('SELECT filename FROM rental_company_documents WHERE id=?',(r['id'],)).fetchone()['filename'] for r in pack['references']]
        lines.append('Attached are the authorized application documents: '+', '.join(names)+'. Please confirm receipt and identify any remaining required items. Unsigned forms are provided for processing, not as an executed lease.')
    if pack['missing']:
        labels={'registration':'registration document','tax_letter':'tax identification document','guarantee':'guarantee document','proof_of_funds':'proof of funds'}
        names=[('tenant Company B' if i['role']=='tenant' else 'guarantor Company A')+' '+labels.get(i['category'],i['category']) for i in pack['missing']]
        lines.append('The following requested documents are not available to submit yet: '+', '.join(names)+'. Can you proceed with the information supplied, or accept an alternative document?')
    if any(form.get('missing_required') for form in pack.get('forms',[])):
        lines.append('Could you clarify the remaining required application fields, provide a supported fillable PDF, or accept our supplied company information by email? We have not submitted a completed or signed form.')
    return '\n\n'.join(lines)


def authorized_attachments(db,references):
    result=[];seen=set();size=0
    if not isinstance(references,list) or len(references)>12:raise ValueError('申请附件清单不合法')
    for ref in references:
        row=db.execute('SELECT * FROM rental_company_documents WHERE id=?',(ref['id'],)).fetchone()
        if not row or not row['enabled'] or row['sha256']!=ref['sha256']:raise ValueError('申请附件已停用或版本已变化，旧发送任务不能继续')
        if row['id'] in seen:continue
        seen.add(row['id']);size+=len(row['data'])
        if size>16*1024**2:raise ValueError('本次申请附件合计超过16MB，请协商分批提交')
        result.append({'filename':row['filename'],'content_type':row['content_type'],'data':bytes(row['data'])})
    return result


def document_payload(db,case):
    state=json.loads(case['state_json'])
    if not state.get('automation',{}).get('application_delivered') or case['outcome'] in {'leased','lost'}:return None
    from .rental_autonomy import decide
    from .rental_requirements import plan, state_style, append_note
    from .rentflow_agent.styles import reply_greeting
    decision,_=decide(state,plan(state),{},case['last_message_key'])
    if state['automation'].get('phase') not in {'awaiting_contract','awaiting_handover'}:return None
    pack=package(db,state,'',case)
    if not pack['references']:return None
    reply=reply_greeting(state_style(state))+'\n\nFor our existing rental application, '+package_note(db,pack)
    from .rental_business import contact_name, with_signature
    reply=with_signature(reply,contact_name({'tenant_contact_name':company_fields(db).get('tenant_contact_name','')}))
    return {'reply':reply,'application_documents':pack['references'],'profile_hash':hashlib.sha256(json.dumps(pack,sort_keys=True).encode()).hexdigest(),
        'source_message_key':case['last_message_key'],'state':state,'decision':decision}


def record_documents_delivered(db,account_id,thread_key,message_key,references):
    if not references:return
    rows=db.execute('SELECT id FROM rental_application_cases WHERE account_id=? AND thread_key=? AND last_message_key=?',(account_id,thread_key,str(message_key))).fetchall()
    # A shared reply cannot establish which office a document was submitted for.
    if len(rows)!=1:return
    for ref in references:
        db.execute('INSERT INTO rental_document_deliveries(case_id,document_id,message_key) VALUES(?,?,?) ON CONFLICT(case_id,document_id) DO NOTHING',(rows[0]['id'],ref['id'],str(message_key)))


def fill_pdf(data,fields):
    """Fill known text widgets only; never generate a signature or invent a field."""
    import pymupdf as fitz
    if len(data)>8*1024**2:raise ValueError('PDF过大')
    with fitz.open(stream=data,filetype='pdf') as doc:
        if doc.needs_pass or doc.page_count>30:raise ValueError('申请表加密或超过30页')
        text='\n'.join(page.get_text()[:12000] for page in list(doc)[:3])
        if not re.search(r'(?:rental|lease|tenant|guarantor)\s+application|租赁申请|承租申请',text,re.I):
            return data,{'filled':[],'missing_required':[],'signature_fields':[],'signed':False,'not_application':True}
        filled=[];missing=[];signature_fields=[];widgets=0
        for page in doc:
            for widget in list(page.widgets() or []):
                widgets+=1;name=widget.field_name or ''
                normalized=re.sub(r'[^a-z0-9]','',name.casefold())
                if widget.field_type==fitz.PDF_WIDGET_TYPE_SIGNATURE or re.search(r'signature|initials|agree|consent|certify|accept|签名|签署|同意',name,re.I):
                    signature_fields.append(name);continue
                if widget.field_flags & 1:continue
                field=FIELD_ALIASES.get(normalized)
                if field and fields.get(field) and widget.field_type==fitz.PDF_WIDGET_TYPE_TEXT:
                    widget.field_value=fields[field];widget.update();filled.append(name)
                elif widget.field_flags & 2:missing.append(name)
        if not widgets:raise ValueError('此PDF没有可填写字段，需要可填写申请表或明确的文字提交方式')
        return doc.tobytes(garbage=4,deflate=True),{'filled':filled,'missing_required':missing,'signature_fields':signature_fields,'signed':False}


def prepare_forms(db,inbound_id):
    """Bound parsing in a child process; cached result contains no original bytes."""
    fields=company_fields(db)
    if not fields or not inbound_id:return []
    cache_key='prepared_application_forms:v3:'+str(inbound_id)+':'+hashlib.sha256(json.dumps(fields,sort_keys=True).encode()).hexdigest()
    cached=db.execute('SELECT value FROM settings WHERE key=?',(cache_key,)).fetchone()
    if cached:return json.loads(cached['value'])
    results=[]
    import base64
    for row in db.execute("SELECT id,filename,content_type,data FROM external_attachments WHERE inbound_id=? AND direction='received' AND data IS NOT NULL ORDER BY id LIMIT 10",(inbound_id,)).fetchall():
        if len(row['data'])>8*1024**2:continue
        if not row['filename'].lower().endswith(('.pdf','.docx','.xlsx')) and row['content_type'] not in {'application/pdf','application/vnd.openxmlformats-officedocument.wordprocessingml.document','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}:continue
        try:
            from .attachment_detection import detect_type
            kind,_=detect_type(bytes(row['data']),row['filename'],row['content_type'])
            if kind not in {'pdf','docx','xlsx'}:continue
            output=subprocess.run([sys.executable,'-m','email_system.rental_fulfillment'],input=json.dumps({'data':base64.b64encode(bytes(row['data'])).decode(),'fields':fields,'format':kind}).encode(),capture_output=True,timeout=20,check=True)
            parsed=json.loads(output.stdout);report=parsed['report']
            if report.get('not_application'):continue
            if not report['filled'] and not report['missing_required']:
                report['missing_required']=['申请表没有可用的已授权文字字段，请提供可处理格式或接受邮件资料']
            # Unsigned is explicit. A required unknown field blocks submission.
            document=None
            if not report['missing_required']:
                document=save_document(db,'tenant','application_form','application-'+str(row['id'])+'-unsigned.'+kind,base64.b64decode(parsed['data']),generated=True)
            results.append({'attachment_id':row['id'],'document_id':document,**report})
        except (ValueError,KeyError,subprocess.SubprocessError):
            results.append({'attachment_id':row['id'],'document_id':None,'missing_required':['申请表无法完整读取'],'filled':[],'signature_fields':[],'signed':False})
    db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(cache_key,json.dumps(results,ensure_ascii=False)))
    return results


def refresh_cached_application(db,root,message_key,result,content,inbound_id):
    """A failed SMTP draft must not freeze revoked files or an old company profile."""
    auto=result.get('requirements',{}).get('automation',{})
    if not (auto.get('application_proposed') or result.get('application_documents')):return result
    if result.get('application_configuration_hash')==configuration_hash(db):
        authorized_attachments(db,result.get('application_documents',[]));return result
    rows=db.execute('SELECT * FROM rental_application_cases WHERE (root_key=? OR conversation_key=?) AND last_message_key=?',(root,root,str(message_key))).fetchall()
    if len(rows)!=1:return {**result,'action':'none','reply':'','reason':'多办公室申请改由当前资料版本逐个自动排队','application_documents':[]}
    case=rows[0];state=json.loads(case['state_json'])
    from .rental_autonomy import decide,outgoing_text
    from .rental_requirements import plan, append_note
    decision,_=decide(state,plan(state),{},message_key)
    pack=package(db,state,content,case)
    if state.get('automation',{}).get('application_proposed') or state.get('automation',{}).get('phase')=='awaiting_contract':
        forms=prepare_forms(db,inbound_id);state['automation']['application_forms']=forms;pack['forms']=forms
        for form in forms:
            if form['document_id']:
                row=db.execute('SELECT id,sha256 FROM rental_company_documents WHERE id=? AND enabled=1',(form['document_id'],)).fetchone()
                if row:pack['references'].append(dict(row))
    reply=outgoing_text(state,decision,'');note=package_note(db,pack)
    if note:reply=append_note(reply,note)
    decision['automation']=state['automation']
    result={**result,'action':'send_email' if reply else 'none','reply':reply,'requirements':decision,'application_documents':pack['references'],'application_configuration_hash':configuration_hash(db)}
    db.execute('UPDATE rental_application_cases SET state_json=?,plan_json=? WHERE id=?',(json.dumps(state,ensure_ascii=False),json.dumps(decision,ensure_ascii=False),case['id']))
    turn=db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',(root,str(message_key))).fetchone()
    saved=json.loads(turn['state_json']);office_id=case['conversation_key'].split('#office:',1)[1] if '#office:' in case['conversation_key'] else 'base'
    if office_id in saved.get('office_contexts',{}):saved['office_contexts'][office_id]['state']=state
    if saved.get('active_office','base')==office_id:saved['automation']=state['automation']
    if saved.get('history') and saved['history'][-1]['speaker']=='assistant':saved['history'][-1]['text']=reply
    db.execute('UPDATE rentflow_turns SET state_json=?,result_json=? WHERE conversation_key=? AND message_key=?',(json.dumps(saved,ensure_ascii=False),json.dumps(result,ensure_ascii=False),root,str(message_key)))
    db.commit();return result


if __name__=='__main__':
    import base64
    payload=json.loads(sys.stdin.buffer.read(12*1024**2))
    from .application_docx import fill_docx
    from .application_xlsx import fill_xlsx
    fill={'docx':fill_docx,'xlsx':fill_xlsx}.get(payload.get('format'),fill_pdf)
    data,report=fill(base64.b64decode(payload['data']),payload['fields'])
    sys.stdout.write(json.dumps({'data':base64.b64encode(data).decode(),'report':report},ensure_ascii=False))
