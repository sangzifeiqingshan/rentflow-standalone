"""Evidence-checked automatic classification of actual received attachments."""
import json
import re

KINDS={'water':'water_bill','electricity':'electricity_bill','internet':'internet_bill','waste':'garbage_bill'}
FIELDS=['provider','service_address','billing_period','account_holder','invoice_number']


def normalized(text):
    # Normalize spelling only; retain all numbers, suite identifiers and ZIPs.
    text=re.sub(r'#\s*(?=\d)',' suite ',str(text).casefold())
    aliases={'street':'st','avenue':'ave','road':'rd','boulevard':'blvd','drive':'dr',
             'lane':'ln','suite':'ste'}
    return ''.join(aliases.get(word,word) for word in re.findall(r'\w+',text))


def process(db,inbound_id,cases,context,raw):
    if not inbound_id:return []
    materials=raw.get('materials',[]) if isinstance(raw,dict) else []
    if not isinstance(materials,list):materials=[]
    sources=context.get('sources',[]) if context else []
    sources_by_id={f'attachment_{i}':s for i,s in enumerate(sources[:10])}
    reports=[]
    from .intent_analysis import prepare_message,validate_result,IntentValidationError
    for item in materials[:20]:
        if not isinstance(item,dict) or item.get('source_id') not in sources_by_id:continue
        source=sources_by_id[item['source_id']];source_id=source.get('id','')
        if not re.fullmatch(r'attachment-\d+',source_id):continue
        attachment=db.execute("SELECT * FROM external_attachments WHERE id=? AND inbound_id=? AND direction='received' AND data IS NOT NULL",(int(source_id.split('-')[1]),inbound_id)).fetchone()
        if not attachment:continue
        mapped={**item,'source_id':source_id}
        mapped['evidence']=[{**q,'source_id':source_id} for q in item.get('evidence',[]) if isinstance(q,dict) and q.get('source_id')==item['source_id']] if isinstance(item.get('evidence'),list) else []
        mapped['fields']={k:{**v,'source_id':source_id} for k,v in item.get('fields',{}).items() if isinstance(v,dict) and v.get('source_id')==item['source_id']} if isinstance(item.get('fields'),dict) else {}
        try:
            complete=source.get('analysis',{}).get('status')=='success' and not context.get('warnings')
            message=prepare_message({'body':''},attachment_sources=[{**source,'complete':complete}])
            evidence=mapped['evidence']
            output=validate_result({'intents':[{'type':'bill_submitted','subjects':[],'polarity':'neutral','evidence':evidence}],
                'materials':[mapped],'facts':[],'uncertainties':[]},message)
            parsed=output['materials'][0];fields=parsed['fields']
            address=fields.get('service_address',{}).get('value','')
            matching=[c for c in cases if address and normalized(address)==normalized(c['office_reference'] or c['property_id'])]
            case=matching[0] if len(matching)==1 else cases[0] if len(cases)==1 else None
            if case is None:
                reports.append({'attachment_id':attachment['id'],'status':'office_unclear','question':'Please identify the exact office and service address for each attached bill.'});continue
            field_complete=all(fields.get(k,{}).get('value') for k in FIELDS)
            matched=len(matching)==1 and field_complete and parsed['status']=='parsed'
            status='content_matched' if matched else 'needs_clarification'
            note='账单内容字段与办公室地址匹配；尚无账单发行方的真实性核验' if matched else '账单地址、必要字段或完整性待补充；系统自动请求清晰完整版本'
            for kind in parsed['covers']:
                if kind not in KINDS:continue
                db.execute('''INSERT INTO rental_materials(case_id,material_type,status,attachment_id,filename,evidence,note)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(case_id,material_type,filename) DO UPDATE SET status=excluded.status,attachment_id=excluded.attachment_id,evidence=excluded.evidence,note=excluded.note,verified_by='' ''',
                    (case['id'],KINDS[kind],status,attachment['id'],attachment['filename'],json.dumps(fields,ensure_ascii=False),note))
            # Replace the generic received record only for this exact case/file.
            db.execute("DELETE FROM rental_materials WHERE case_id=? AND attachment_id=? AND material_type='unclassified'",(case['id'],attachment['id']))
            from .rental_contacts import event
            event(db,'material.automatically_parsed',{'attachment_id':attachment['id'],'fields':fields,'status':status},case['root_key'],case['id'])
            reports.append({'attachment_id':attachment['id'],'case_id':case['id'],'status':status,'question':'' if matched else 'Could you send a complete, readable bill showing the provider, exact service address, billing period, account holder and invoice number for this office?'})
        except (IntentValidationError,ValueError,TypeError,KeyError):
            reports.append({'attachment_id':attachment['id'],'status':'needs_clarification','question':'Could you resend the complete readable bill for this office? We could not reliably match its contents and address.'})
    return reports


EXTRACTION_EXTENSION='''
Optional materials ONLY for actual readable bill attachments: [{"source_id":"attachment_N", "kinds":["water|electricity|internet|waste|unknown_bill"], "fields":{"provider|service_address|billing_period|account_holder|invoice_number|amount|currency":{"value":"verbatim string","source_id":"attachment_N","quote":"verbatim quote"}}, "evidence":[{"source_id":"attachment_N","quote":"verbatim quote showing service type and bill information"}]}]. Use each attachment only once. Values must appear inside their quoted evidence. Do not classify a promise, a filename or a forwarded description as a submitted bill. Omit unknown fields. No authenticity or video-content claims. No body/history source is a received attachment. Company A/B application documents are not landlord utility bills.
'''
