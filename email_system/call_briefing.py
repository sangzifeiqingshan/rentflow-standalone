"""Read-only sales handoff from existing broker, mail and property records.

Document candidates are explicitly unconfirmed. Broker office addresses never
become rental addresses; this projection cannot call, send mail or update facts.
"""
import json
import re

FIELDS={'broker_name':200,'broker_company':300,'additional_phone':300,
    'property_address':500,'suite':200,'area':200,'rent_quote':1500,'talking_points':3000}
STATUS_LABELS={'pending':'待分配','assigned':'已分配','done':'已跟进'}
ADDRESS=re.compile(r'^\d{1,6}[A-Za-z]?\s+(?:[A-Za-z0-9.\'-]+\s+){1,8}(?:Road|Rd\.?|Street|St\.?|Drive|Dr\.?|Avenue|Ave\.?|Boulevard|Blvd\.?|Way|Lane|Ln\.?|Parkway|Pkwy\.?|Court|Ct\.?)(?:\s*[,#].*)?$',re.I)
SUITE=re.compile(r'^(?:Suite\s+)?([A-Z]-?\d{1,4})\s+[–—-]?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:SF|sq\.?\s*ft\.?)(?:\s|$)',re.I)


def load(value,fallback):
    try:
        parsed=json.loads(value) if value else fallback
        return parsed if isinstance(parsed,type(fallback)) else fallback
    except (ValueError,TypeError):return fallback


def unique(values):
    return list(dict.fromkeys(str(v).strip() for v in values if str(v or '').strip()))


def reference(value):
    text=str(value or '').strip()
    return '' if text.startswith(('CONTACT:','mail:','case:')) else text


def property_item(address='',suite='',area='',quote='',source='',evidence='',case_id=None):
    return {'address':address,'suite':suite,'area':area,'rent_quote':quote,
        'source':source,'evidence':evidence,'case_id':case_id,'verification':'资料线索，待对方确认'}


def document_properties(source):
    """Only explicit street lines near a listing heading, never a signature scan."""
    text=str(source.get('text') or '');lines=[line.strip() for line in text.splitlines() if line.strip()]
    found=[]
    for i,line in enumerate(lines):
        if not ADDRESS.fullmatch(line):continue
        context='\n'.join(lines[max(0,i-8):i+1])
        if not re.search(r'(?i)for lease|property address|listing address|available spaces|房源地址',context):continue
        address=line
        if i+1<len(lines) and re.fullmatch(r"[A-Za-z .'-]+,\s*[A-Za-z ]+\s+\d{5}(?:-\d{4})?",lines[i+1]):address+=', '+lines[i+1]
        found.append(address)
    addresses=unique(found)
    # Multiple locations in one document require explicit per-suite association.
    # Do not pair every suite with every address.
    def quote_line(line):
        if re.search(r'(?i)population|income|house\s+value|home\s+value|demograph|median|households|ethnicity',line):return False
        return bool(re.search(r'\$|\bUSD\b',line,re.I) and (SUITE.match(line) or re.search(
            r'(?i)lease|rent|\bNNN\b|\bnets\b|\bCAM\b|\bPSF\b|/\s*SF|per\s+month|monthly|fee|charge|deposit|租|费用|押金',line)))
    suites=[]
    for line in lines:
        match=SUITE.match(line)
        if match:suites.append((match.group(1),match.group(2).replace(',','')+' SF',line if quote_line(line) else ''))
    quote='\n'.join(line for line in lines if quote_line(line) and not SUITE.match(line))[:1500]
    result=[]
    for address in addresses:
        for suite,area,own_quote in (list(dict.fromkeys(suites)) if len(addresses)==1 and suites else [('','','')]):
            scoped_quote=(own_quote or quote) if len(addresses)==1 else ''
            result.append(property_item(address,suite,area,' '.join(scoped_quote.split()),'附件/网页：'+str(source.get('label') or '已保存资料'),
                address+'\n'+scoped_quote))
    return result


def enrich(db,row,directory=(),profile=None):
    item=dict(row);item['phone_numbers']=load(item.pop('phone_numbers_json'),[])
    if not isinstance(item['phone_numbers'],list):item['phone_numbers']=[]
    details=load(item.pop('details_json',None),{})
    if not isinstance(details,dict):details={}
    item['manual_details']=details
    profile=profile or {}
    names=unique([r['data'].get('full_name','') for r in directory]+load(profile.get('names_json'),[]))
    companies=unique([r['data'].get('company_name','') for r in directory]+load(profile.get('companies_json'),[]))
    item['broker_name']=details.get('broker_name') or ' / '.join(names)
    item['broker_company']=details.get('broker_company') or ' / '.join(companies)
    warnings=[]
    if len(names)>1:warnings.append('同一邮箱对应多个中介姓名，通话前核对具体联系人。')
    phones=[{'number':v,'label':'来信原始提取（未核验）'} for v in item['phone_numbers']]
    for r in directory:
        for key,label in [('mobile_phone','来源表手机'),('direct_phone','来源表直线'),('office_phone','来源表办公电话'),('unknown_phone','来源表其他电话')]:
            if r['data'].get(key):phones.append({'number':r['data'][key],'label':label+'（未核验）'})
    if details.get('additional_phone'):phones.insert(0,{'number':details['additional_phone'],'label':'人工补充（需核实）'})
    seen=set();phone_rows=[]
    for phone in phones:
        normalized=re.sub(r'\D','',phone['number'])
        if len(normalized)==11 and normalized.startswith('1'):normalized=normalized[1:]
        if normalized and normalized not in seen:phone_rows.append(phone);seen.add(normalized)
    item['phone_details']=phone_rows
    item['phone_numbers']=[p['number'] for p in phone_rows]
    item['broker_office_address']=' / '.join(unique(r['data'].get('office_address','') for r in directory))
    root=f"mail:{item['account_id']}:{item['thread_key']}"
    cases=[dict(r) for r in db.execute('''SELECT id,office_reference,property_id,state_json,plan_json FROM rental_application_cases
        WHERE account_id=? AND LOWER(recipient)=? AND ((thread_key=? AND thread_key<>'') OR root_key=? OR conversation_key=?) ORDER BY id''',
        (item['account_id'],item['recipient'].lower(),item['thread_key'],root,root))]
    properties=[];pending=[]
    from .rental_requirements import LABELS
    from .rental_location_policy import active_field
    for case in cases:
        state=load(case['state_json'],{});decision=load(case['plan_json'],{})
        pending.extend(LABELS.get(f,f) for f in decision.get('missing',[]) if active_field(f))
        address=reference(case['office_reference']) or reference(case['property_id'])
        rent=state.get('facts',{}).get('monthly_rent',{})
        if address:properties.append(property_item(address,quote=rent.get('evidence',''),source='已保存房源会话',
            evidence=rent.get('evidence',''),case_id=case['id']))
        for quote in state.get('quotes',[]):
            address=reference(quote.get('reference'))
            if not address:continue
            for suite in quote.get('suites') or [{}]:
                properties.append(property_item(address,suite.get('label',''),
                    str(suite['area_sf'])+' SF' if suite.get('area_sf') else '',quote.get('evidence',''),
                    '已保存报价（非全包月租确认）',quote.get('evidence',''),case['id']))
    resource=db.execute('SELECT result_json FROM reply_resources WHERE reply_id=?',(item.get('reply_id'),)).fetchone()
    attachment=db.execute('''SELECT a.result_json FROM inbound_attachment_analysis a JOIN external_inbound i ON i.id=a.inbound_id
        WHERE i.account_id=? AND i.message_id=?''',(item['account_id'],item['message_id'])).fetchone()
    for saved in (resource,attachment):
        result=load(saved['result_json'],{}) if saved else {}
        for source in result.get('sources',[]):properties.extend(document_properties(source))
        if result.get('warnings'):warnings.append('资料存在部分识别警告，通话前可打开来源邮件查看原附件。')
    if any(details.get(k) for k in ('property_address','suite','area','rent_quote')):
        properties.insert(0,property_item(details.get('property_address',''),details.get('suite',''),details.get('area',''),
            details.get('rent_quote',''),'人工补充，待核实'))
    kept={}
    for prop in properties:
        key=(prop['address'].casefold(),prop['suite'].casefold())
        if key not in kept:kept[key]=prop
        else:
            for f in ('area','rent_quote','evidence'):
                if not kept[key][f]:kept[key][f]=prop[f]
    item['properties']=list(kept.values())
    item['talking_points']=details.get('talking_points') or ('待确认：'+'、'.join(unique(pending)) if pending else
        '确认具体房源地址、房号、当前可租情况及整套月费；月租预算5000美元，城市、面积和租期不限。后续分阶段确认独立办公、账单、视频及代收信条件。')
    item['source_href']=f"/inbox/replies/{item['reply_id']}" if item.get('reply_id') else ''
    item['status_label']=STATUS_LABELS.get(item['status'],item['status'])
    from .company_library import company_for_conversation
    company=company_for_conversation(db,root)
    item['tenant_company']=company.get('legal_name','') if company else ''
    if not item['broker_name']:warnings.append('中介姓名尚未提供，需核对或补录。')
    if not item['properties']:warnings.append('尚无可明确关联的房源地址；中介办公地址不作为租赁地址。')
    item['warnings']=unique(warnings)
    return item
