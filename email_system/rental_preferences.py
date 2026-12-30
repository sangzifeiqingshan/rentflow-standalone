"""Operator-confirmed conversation preferences; no company profiles or mail-derived settings."""
import json

KEY='rental_conversation_preferences'
FIELDS=('search_area','office_size','viewing_availability')


def load_preferences(db):
    row=db.execute('SELECT value FROM settings WHERE key=?',(KEY,)).fetchone()
    try:data=json.loads(row['value']) if row else {}
    except (ValueError,TypeError):data={}
    return {key:data.get(key,'') for key in FIELDS if isinstance(data.get(key,''),str)} if isinstance(data,dict) else {}


def reply_preferences(db, conversation_key=None, *, pin=False):
    from .rental_fulfillment import company_fields
    values=load_preferences(db);fields=company_fields(db)
    # Only approved conversational facts, not the full confidential application.
    for key in ('tenant_legal_name','tenant_business_activity','tenant_contact_name'):
        if fields.get(key):values[key]=fields[key]
    from .company_library import company_for_conversation, conversational_fields
    # A multi-company installation must never fall back to global A/B identity.
    if db.execute('SELECT 1 FROM company_profiles LIMIT 1').fetchone():
        values.pop('tenant_legal_name',None);values.pop('tenant_business_activity',None)
        profile=conversational_fields(company_for_conversation(db,conversation_key,pin=pin))
        values['company_profile']=profile
        if profile:
            values['tenant_legal_name']=profile.get('legal_name','')
            values['tenant_business_activity']=profile.get('business_activity','')
    return values


def save_preferences(db,values):
    clean={}
    for key in FIELDS:
        value=values.get(key,'')
        if not isinstance(value,str) or len(value)>300 or any(ord(c)<32 for c in value):
            raise ValueError('沟通偏好请填写单行文字，每项最多300字；未知留空')
        clean[key]=value.strip()
    db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (KEY,json.dumps(clean,ensure_ascii=False)))
    from .rental_contacts import event
    event(db,'preferences.updated',clean,actor='operator')
    return clean
