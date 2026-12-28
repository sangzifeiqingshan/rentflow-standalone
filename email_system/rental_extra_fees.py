"""Keep ancillary charges outside the user-authorized filming/mail budgets."""
import re

PATTERN=re.compile(r'\b(?:application|broker(?:age)?|processing|admin(?:istration)?|setup|move[- ]in|holding)\s+fees?\b|申请费|中介费|手续费|管理费|开户费',re.I)


def fee_key(text):
    key=' '.join(text.lower().split())
    key=re.sub(r'\bfees\b','fee',key)
    key=re.sub(r'\bbrokerage\b','broker',key)
    return re.sub(r'\badministration\b','admin',key)


def update(previous,text,message_key):
    charges={fee_key(k):v for k,v in (previous or {}).items()}
    for sentence in re.split(r'[\n!?。]|(?<=[A-Za-z])\.(?=\s|$)',text):
        for match in PATTERN.finditer(sentence):
            key=fee_key(match.group())
            waived=re.search(r'\bno\s+(?:\w+\s+){0,2}'+re.escape(match.group())+r'|'+re.escape(match.group())+r'.{0,25}\b(?:waived|free|USD\s*0(?:\.00)?(?![\d.]))\b|免(?:收)?[^。\n]{0,8}'+re.escape(match.group()),sentence,re.I)
            if waived:charges.pop(key,None)
            else:charges[key]={'evidence':sentence.strip(),'message_key':str(message_key),'authorized':False}
    return charges
