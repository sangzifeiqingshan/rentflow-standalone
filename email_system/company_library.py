"""Private company reference library. Only explicit mailbox bindings select identity."""
import csv
import hashlib
import io
import json
import re
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS company_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL UNIQUE,
    legal_name TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS company_profile_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES company_profiles(id),
    filename TEXT NOT NULL,
    category TEXT NOT NULL,
    storage_key TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    UNIQUE(company_id,filename,sha256)
);
CREATE TABLE IF NOT EXISTS company_mailbox_bindings (
    account_id INTEGER PRIMARY KEY REFERENCES mail_accounts(id),
    company_id INTEGER NOT NULL REFERENCES company_profiles(id),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS company_conversation_bindings (
    conversation_key TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES mail_accounts(id),
    company_id INTEGER NOT NULL REFERENCES company_profiles(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

FIELD_LABELS = {
    'mandate_id':'委托编号','legal_name':'公司名称','website':'官网',
    'street':'街道地址','city':'城市','state':'州','postal_code':'邮编',
    'representative':'法人姓名','title':'职务','id_expiry':'证件到期日',
    'phone':'联系电话','email':'公司邮箱','entity_type':'企业类型','ein':'EIN',
    'registration_state':'注册州','registration_number':'注册文件号',
    'formed_on':'成立日期','business_activity':'主营业务','website_ready_on':'官网就绪时间',
    'id_back':'证件背面','attachment_count':'附件数','source_directory':'资料目录',
}
NOTE = '资料来自用户提供的历史档案；未实时核验官网、文件真实性或经营资格。附件仅保存供查阅，未授权自动发送。'


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _inside(root, path):
    root, path = Path(root).resolve(), Path(path).resolve()
    if not path.is_relative_to(root):
        raise ValueError('资料路径超出指定目录')
    return path


def _category(filename):
    if re.search('证件|身份证|护照', filename): return 'identity_private'
    if re.search('税|EIN', filename, re.I): return 'tax'
    if re.search('注册|章程', filename): return 'registration'
    if filename.endswith('.txt'): return 'source_profile'
    return 'reference'


def import_directory(db, source, storage, *, apply=False):
    """Idempotent import, retaining originals privately; never infers mailbox bindings."""
    source, storage = Path(source).resolve(), Path(storage).resolve()
    summary = _inside(source, source / '公司资料汇总.csv')
    raw = summary.read_bytes()
    rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'),newline='')))
    if not rows or not set(FIELD_LABELS.values()).issubset(rows[0]):
        raise ValueError('公司汇总表为空或缺少字段')
    prepared, seen = [], set()
    for number, row in enumerate(rows, 2):
        profile = {key: str(row[label] or '').strip() for key,label in FIELD_LABELS.items()}
        key, name = profile['mandate_id'], profile['legal_name']
        if not key or not name or key in seen:
            raise ValueError('委托编号或公司名称缺失，或委托编号重复')
        seen.add(key)
        # The CSV may use an original absolute path. Only its final folder name
        # is resolved within the explicitly supplied extraction root.
        folder_name = profile['source_directory'].replace('\\','/').rstrip('/').split('/')[-1]
        folder = _inside(source, source / folder_name)
        if folder == source or not folder.is_dir():
            raise ValueError('公司资料子目录不存在')
        files = []
        for item in sorted(folder.rglob('*')):
            if not item.is_file(): continue
            item = _inside(folder, item)
            data = item.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            files.append((item.relative_to(folder).as_posix(), data, digest))
        prepared.append((key, profile, number, files))
    result = {'companies':len(prepared),'files':sum(len(item[3]) for item in prepared),
              'attachments':sum(not name.endswith('.txt') for item in prepared for name,_,_ in item[3]),
              'bindings_created':0,'applied':apply}
    if not apply: return result
    digest = hashlib.sha256(raw).hexdigest()
    for key,profile,number,files in prepared:
        row = db.execute('''INSERT INTO company_profiles(source_key,legal_name,profile_json,source_file,source_row,source_sha256)
            VALUES(?,?,?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET legal_name=excluded.legal_name,
            profile_json=excluded.profile_json,source_file=excluded.source_file,source_row=excluded.source_row,
            source_sha256=excluded.source_sha256,updated_at=CURRENT_TIMESTAMP RETURNING id''',
            (key,profile['legal_name'],_json(profile),summary.name,number,digest)).fetchone()
        for filename,data,sha in files:
            storage_key = sha[:2]+'/'+sha
            target = _inside(storage, storage/storage_key)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if hashlib.sha256(target.read_bytes()).hexdigest()!=sha:
                    raise ValueError('已存资料的校验值不符')
            else:
                target.write_bytes(data)
            db.execute('''INSERT INTO company_profile_files(company_id,filename,category,storage_key,sha256,size_bytes)
                VALUES(?,?,?,?,?,?) ON CONFLICT(company_id,filename,sha256) DO NOTHING''',
                (row['id'],filename,_category(filename),storage_key,sha,len(data)))
    # Preserve the two top-level provenance files outside the code repository.
    for name in ('公司资料汇总.csv','资料说明.txt'):
        item = _inside(source, source/name)
        if item.is_file():
            data=item.read_bytes();sha=hashlib.sha256(data).hexdigest()
            target=_inside(storage,storage/'sources'/sha)
            target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data)
    from .rental_contacts import event
    event(db,'company.library_imported',{**result,'source_file':summary.name,'source_sha256':digest},actor='operator')
    return result


def bind_mailbox(db, account_id, company_id):
    """Explicit operator configuration only; existing conversations stay pinned."""
    if not db.execute('SELECT 1 FROM mail_accounts WHERE id=?',(account_id,)).fetchone():
        raise ValueError('发件邮箱不存在')
    if not db.execute('SELECT 1 FROM company_profiles WHERE id=?',(company_id,)).fetchone():
        raise ValueError('公司不存在')
    db.execute('''INSERT INTO company_mailbox_bindings(account_id,company_id) VALUES(?,?)
        ON CONFLICT(account_id) DO UPDATE SET company_id=excluded.company_id,updated_at=CURRENT_TIMESTAMP''',
        (account_id,company_id))
    from .rental_contacts import event
    event(db,'company.mailbox_bound',{'account_id':account_id,'company_id':company_id},actor='operator')


def assign_unbound_mailboxes(db, *, chooser=None):
    """User-authorized random one-to-one assignment, persisted and repeat-safe."""
    import random
    accounts=[r['id'] for r in db.execute('SELECT id FROM mail_accounts WHERE id NOT IN (SELECT account_id FROM company_mailbox_bindings) ORDER BY id')]
    available=[r['id'] for r in db.execute('SELECT id FROM company_profiles WHERE id NOT IN (SELECT company_id FROM company_mailbox_bindings) ORDER BY id')]
    if len(available)<len(accounts):raise ValueError('未分配公司数量不足，不能完成一对一绑定')
    (chooser or random.SystemRandom()).shuffle(available)
    result=[]
    for aid,cid in zip(accounts,available):
        bind_mailbox(db,aid,cid);result.append({'account_id':aid,'company_id':cid})
    return result


def company_for_conversation(db, conversation_key, *, pin=False):
    if not conversation_key: return None
    root = conversation_key.split('#office:',1)[0]
    saved = db.execute('SELECT company_id FROM company_conversation_bindings WHERE conversation_key=?',(root,)).fetchone()
    if saved:
        company_id = saved['company_id']
    else:
        match = re.fullmatch(r'mail:(\d+):.+',root)
        if match: account_id=int(match[1])
        elif root.startswith('case:'):
            row=db.execute('SELECT account_id FROM rentflow_cases WHERE id=?',(root[5:],)).fetchone()
            if not row: return None
            account_id=row['account_id']
        else: return None
        row=db.execute('SELECT company_id FROM company_mailbox_bindings WHERE account_id=?',(account_id,)).fetchone()
        if not row: return None
        company_id=row['company_id']
        if pin:
            db.execute('''INSERT INTO company_conversation_bindings(conversation_key,account_id,company_id)
                VALUES(?,?,?) ON CONFLICT(conversation_key) DO NOTHING''',(root,account_id,company_id))
            company_id=db.execute('SELECT company_id FROM company_conversation_bindings WHERE conversation_key=?',(root,)).fetchone()['company_id']
    row=db.execute('SELECT profile_json FROM company_profiles WHERE id=?',(company_id,)).fetchone()
    if not row: return None
    return {**json.loads(row['profile_json']),'id':company_id}


def conversational_fields(profile):
    """Explicit fact allowlist: personal identity documents never enter reply context.
    Phone numbers stay in the private archive but are never exposed or passed to replies."""
    if not profile: return {}
    keys=('legal_name','website','street','city','state','postal_code','entity_type',
          'ein','registration_state','registration_number','formed_on','business_activity','email')
    return {key:profile[key] for key in keys if profile.get(key)}


def registration_answer(profile):
    """Consistent registration disclosure using only the bound company profile."""
    profile = profile if isinstance(profile, dict) else {}
    parts = []
    if profile.get('entity_type'):
        parts.append(str(profile['entity_type']))
    if profile.get('registration_state'):
        parts.append('registered in ' + str(profile['registration_state']))
    if profile.get('registration_number'):
        parts.append('registration number ' + str(profile['registration_number']))
    if profile.get('formed_on'):
        parts.append('formed on ' + str(profile['formed_on']))
    if not parts:
        return ''
    legal = str(profile.get('legal_name') or '').strip()
    prefix = ('The tenant company is ' + legal + '. ') if legal else ''
    return prefix + 'Our registration details on file are: ' + ', '.join(parts) + '.'


_SIGN_CONTEXT = re.compile(
    r'\b(?:sign|signage|door|entrance|outside|outdoor|video|film|record|logo|plaque|parking)\b|门牌|招牌', re.I)
_EXPLICIT_IDENTITY = re.compile(
    r'\b(?:legal name|who are you|what(?:\'s| is) your company name|company details|company profile|'
    r'company identity|registered|registration|LLC|EIN)\b', re.I)


def company_answers(preferences, question, style_id='standard', *, exclude_topics=(), salt='', avoid_texts=()):
    from .rental_business import business_sentence, callback_sentence
    preferences = preferences if isinstance(preferences, dict) else {}
    profile=preferences.get('company_profile')
    profile=profile if isinstance(profile, dict) else {}
    if not profile: return []
    excluded=set(exclude_topics or ())
    answers=[]
    groups=(
        ('company_name',r'\bcompany name\b|\bname of (?:the|your) company\b|\bwhich company\b|\bwhat company\b|\bwhat(?:\'s| is) (?:your|the) company\b(?![\'’]?s?\s+(?:business|activity|do|work|industry))|\b(?:your|the) company(?:\'s)?\s+(?:name|registration|details|info|information|profile|entity|legal)\b|\bwho are you\b|\btenant company\b|\bcompany behind\b|\bwho is (?:the )?tenant\b|\blegal (?:name|entity)\b|identity.{0,30}tenant|公司名称|哪家|什么公司',('legal_name',),'The tenant company is'),
        ('website',r'website|web site|官网|网址',('website',),'Our company website on file is'),
        ('address',r'(?:company|business|registered|mailing).{0,12}address|公司地址|注册地址',('street','city','state','postal_code'),'Our company address on file is'),
        ('ein',r'\bEIN\b|tax (?:id|number)|税号',('ein',),'Our company EIN is'),
        ('registration',r'registration(?:\s+(?:number|state|date|details?|info))?|\bregistered\b|\bincorporat(?:ed|ion)\b|articles of (?:organization|incorporation)|certificate of formation|\bformation\b|\bformed\b|\bLLC\b|entity type|legal entity|legal structure|注册|成立|注册号|注册日期',(),''),
        ('email',r'(?:company|business).{0,15}(?:e-?mail)|公司.{0,6}邮箱',('email',),'Our company email is'),
    )
    for topic, pattern, keys, label in groups:
        if topic in excluded or not re.search(pattern,question,re.I):
            continue
        if topic=='company_name' and _SIGN_CONTEXT.search(question) and not _EXPLICIT_IDENTITY.search(question):
            continue
        if topic=='registration':
            answer=registration_answer(profile)
            if answer: answers.append(answer)
            continue
        values=[profile[key] for key in keys if profile.get(key)]
        if values: answers.append(label+': '+', '.join(values)+'.')
    if 'business' not in excluded and re.search(r'business (?:activity|type)|type of (?:business|company)|main business|what (?:type of )?business|what does (?:your|the) company do|what (?:is|\'s) (?:your|the) company(?:\'s)? business|what industry|what (?:kind|type) of (?:work|industry|sector)|line of business|主营业务|经营',question,re.I):
        sentence=business_sentence(profile.get('business_activity'),style_id,salt=salt or profile.get('legal_name',''))
        if sentence: answers.append(sentence)
    if 'contact_phone' not in excluded and re.search(r'(?:your|company|company\'s|business|tenant|our)\b[^?.\n]{0,25}\b(?:phone|telephone|contact number)\b|\bcontact (?:number|phone)\b|\b(?:phone|telephone) number\b(?=[^?.\n]{0,20}\b(?:reach|call|contact) (?:you|your company)\b)|联系电话',question,re.I):
        answers.append(callback_sentence(style_id,salt='company_answers_phone',avoid_texts=avoid_texts))
    if not answers and not excluded and re.search(r'company (?:info|details|profile)|公司资料|公司信息',question,re.I):
        if _SIGN_CONTEXT.search(question) and not _EXPLICIT_IDENTITY.search(question):
            return answers
        if profile.get('legal_name'): answers.append('The tenant company is '+profile['legal_name']+'.')
        sentence=business_sentence(profile.get('business_activity'),style_id,salt=salt or profile.get('legal_name',''))
        if sentence: answers.append(sentence)
        if profile.get('website'): answers.append('Our company website on file is '+profile['website']+'.')
    return answers


def library_page(db, query='', selected_id=None):
    rows=[dict(r) for r in db.execute('''SELECT c.id,c.source_key,c.legal_name,
        (SELECT COUNT(*) FROM company_profile_files f WHERE f.company_id=c.id) file_count,
        (SELECT COUNT(*) FROM company_mailbox_bindings b WHERE b.company_id=c.id) mailbox_count
        FROM company_profiles c WHERE LOWER(c.legal_name) LIKE ? OR c.source_key LIKE ? ORDER BY c.id''',
        ('%'+query.lower()+'%','%'+query+'%'))]
    selected=None
    if selected_id:
        row=db.execute('SELECT * FROM company_profiles WHERE id=?',(selected_id,)).fetchone()
        if row:
            selected={'id':row['id'],'legal_name':row['legal_name'],
                'fields':[{'label':label,'value':json.loads(row['profile_json']).get(key,'')} for key,label in FIELD_LABELS.items()],
                'source_file':row['source_file'],'source_row':row['source_row'],'source_sha256':row['source_sha256'],
                'files':[dict(r) for r in db.execute('SELECT id,filename,category,size_bytes,sha256 FROM company_profile_files WHERE company_id=? ORDER BY filename',(row['id'],))],
                'mailboxes':[r['email_address'] for r in db.execute('SELECT a.email_address FROM mail_accounts a JOIN company_mailbox_bindings b ON a.id=b.account_id WHERE b.company_id=?',(row['id'],))]}
    return {'companies':rows,'query':query,'selected':selected,'note':NOTE,
        'total':db.execute('SELECT COUNT(*) n FROM company_profiles').fetchone()['n'],
        'files_total':db.execute('SELECT COUNT(*) n FROM company_profile_files').fetchone()['n'],
        'bound_total':db.execute('SELECT COUNT(*) n FROM company_mailbox_bindings').fetchone()['n']}


def private_file(db, storage, file_id):
    row=db.execute('SELECT * FROM company_profile_files WHERE id=?',(file_id,)).fetchone()
    if not row: raise ValueError('资料文件不存在')
    path=_inside(storage,Path(storage)/row['storage_key'])
    data=path.read_bytes()
    if len(data)!=row['size_bytes'] or hashlib.sha256(data).hexdigest()!=row['sha256']:
        raise ValueError('资料文件校验失败')
    return row['filename'],data
