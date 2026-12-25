"""Operator-confirmed conversation preferences; no company profiles or mail-derived settings."""
import json

KEY='rental_conversation_preferences'
FIELDS=('search_area','office_size','viewing_availability')


def load_preferences(db):
    row=db.execute('SELECT value FROM settings WHERE key=?',(KEY,)).fetchone()
    try:data=json.loads(row['value']) if row else {}
    except (ValueError,TypeError):data={}
    return {key:data.get(key,'') for key in FIELDS if isinstance(data.get(key,''),str)} if isinstance(data,dict) else {}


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
