"""Keep ancillary charges outside the user-authorized filming/mail budgets."""
import re

PATTERN=re.compile(r'\b(?:application|broker(?:age)?|processing|admin(?:istration)?|setup|move[- ]in|holding)\s+fees?\b|申请费|中介费|手续费|管理费|开户费',re.I)


def update(previous,text,message_key):
    charges=dict(previous or {})
    for sentence in re.split(r'[\n!?。]|(?<=[A-Za-z])\.(?=\s|$)',text):
        for match in PATTERN.finditer(sentence):
            key=' '.join(match.group().lower().split())
            waived=re.search(r'\bno\s+(?:\w+\s+){0,2}'+re.escape(match.group())+r'|'+re.escape(match.group())+r'.{0,25}\b(?:waived|free|USD\s*0(?:\.00)?(?![\d.]))\b|免(?:收)?[^。\n]{0,8}'+re.escape(match.group()),sentence,re.I)
            if waived:charges.pop(key,None)
            else:charges[key]={'evidence':sentence.strip(),'message_key':str(message_key),'authorized':False}
    return charges
