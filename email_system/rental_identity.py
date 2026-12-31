"""Deterministic answers for tenant-identity questions and identity preconditions.

Only facts supplied by the bound company profile / operator preferences may be
stated. Missing details become an explicit "pending confirmation" branch instead
of a vague delay or invented identity. The legal representative is never used as
the enquiry contact person.
"""
import re

from .rental_business import business_sentence, callback_sentence, handler_sentence

TOPICS = (
    ('sender', r'\bwho are you\b|\bwhat are you\b(?=\s*(?:\?|$|please\b))|\b(?:is this|are you) (?:an? )?(?:ai|bot|automated|robot)\b|你是.{0,5}(?:谁|机器人|ai)'),
    ('company_name', r'\bcompany name\b|\bname of (?:the|your) company\b|\bwhich company\b|\bwhat company\b|\bwhat(?:\'s| is) (?:your|the) company\b(?![\'’]?s?\s+(?:business|activity|do|work|industry))|\b(?:your|the) company(?:\'s)?\s+(?:name|registration|details|info|information|profile|entity|legal)\b|\byour company\b(?=\s*please\b)|\bwho are you\b[^?.\n]{0,40}\byour company\b|\btenant company\b|\blegal (?:name|entity)\b|\bcompany behind\b|\bwho is (?:the )?tenant\b|\bcompany (?:details|info|information|profile)\b|公司名称|哪家公司'),
    ('website', r'\bwebsite\b|\bweb site\b|官网|网址'),
    ('business', r"\btype of (?:business|use|company|occupancy)\b|\bwhat (?:type of )?business\b|\bbusiness (?:activity|type|conduct|occup|you|that)\b|\bwhat (?:will|would) you (?:use|do)\b|\bwhat does (?:your|the) company do\b|\bwhat (?:is|'s) (?:your|the) company(?:'s)? business\b|\bwhat industry\b|\bwhat (?:kind|type) of (?:work|industry|sector)\b|\bline of business\b|主营业务|经营|用途"),
    ('contact_name', r'\bcontact (?:name|person)\b|\bpoint of contact\b|\bprovide a contact\b|\bconfirm your name\b|\byour name\b|\bwho (?:should|can|do) we (?:contact|speak)\b|联系人姓名'),
    ('contact_phone', r'\bcontact (?:number|phone)\b|\btelephone number\b|\b(?:your|company|company\'s|business|tenant|our)\b[^?.\n]{0,30}\b(?:phone|telephone|number)\b|\bnumber to discuss\b|\ba number to discuss\b|联系电话'),
)

PRECONDITION = re.compile(
    r"(?:before\s+(?:discussing|we\s+(?:can|proceed|share|talk|send)|sharing|providing|moving\s+forward)[^.\n]{0,140}(?:confirm|provide|know|tell|send|share|let\s+us\s+know))"
    r"|(?:(?:cannot|can't|can\s+not|unable\s+to|won't\s+be\s+able\s+to)\s+(?:proceed|continue|help|share|discuss|assist|move)[^.\n]{0,140}(?:without|until|unless)[^.\n]{0,140}(?:know|identity|company|business|information|details|who))"
    r"|(?:without\s+knowing\s+(?:the\s+)?(?:identity|tenant|company|business|who))"
    r"|(?:once\s+(?:we|you)\s+(?:know|have|receive)[^.\n]{0,80}(?:identity|company|business|details))"
    r"|(?:need\s+to\s+know[^.\n]{0,60}(?:identity|who|tenant|company|business))", re.I)

ADDRESS_ONLY = re.compile(r'\baddress\b|\bmailing\b|\blocated\b|地址', re.I)
SIGN_CONTEXT = re.compile(
    r'\b(?:sign|signage|door|entrance|outside|outdoor|video|film|record|logo|plaque|parking)\b|门牌|招牌', re.I)
EXPLICIT_IDENTITY = re.compile(
    r'\b(?:legal name|who are you|what(?:\'s| is) your company name|company details|company profile|'
    r'company identity|registered|registration|LLC|EIN)\b', re.I)


def _avoided(text, avoid):
    norm = ' '.join(str(text or '').split()).casefold()
    return bool(norm) and any(norm in prior for prior in avoid)


def request_text(text):
    """Keep only question/request sentences so statements are not read as identity questions."""
    segments = []
    for segment in re.split(r'(?<=[?？])\s+|[\r\n]+|(?<=[.!])\s+', str(text or '')):
        segment = segment.strip()
        if not segment:
            continue
        if ('?' in segment or '？' in segment
                or re.match(r'(?i)^(?:please|kindly|can you|could you|would you|let me know|tell me|provide|confirm|share|send)\b', segment)
                or re.search(r'(?i)\b(?:please|kindly)\s+(?:confirm|provide|tell|share|send|advise|let me know)\b', segment)):
            segments.append(segment)
    return '\n'.join(segments)


def classify(text):
    """Return {kind, topics, precondition} when the text asks for tenant identity."""
    text = str(text or '')
    if not text.strip():
        return {}
    requested = request_text(text)
    topics = {name for name, pattern in TOPICS if re.search(pattern, requested, re.I)}
    precondition = bool(PRECONDITION.search(text))
    if precondition:
        if re.search(r'\b(?:company|tenant|identity|who)\b|公司|身份', text, re.I):
            topics.add('company_name')
        if re.search(r'\bbusiness\b|\buse\b|\boccup\w*|经营|用途', text, re.I):
            topics.add('business')
        if re.search(r'\bname\b|\bcontact\b|姓名|联系人', text, re.I):
            topics.add('contact_name')
    # "company name on the door/sign" is a signage question, not an identity question.
    if 'company_name' in topics and SIGN_CONTEXT.search(text) and not EXPLICIT_IDENTITY.search(text):
        topics.discard('company_name')
    # "company address" belongs to the company address answer, not identity.
    if 'company_name' in topics and ADDRESS_ONLY.search(text) and not re.search(
            r'\b(?:name|who|website|business|type of use|intended use|details|profile)\b|公司名称', text, re.I):
        topics.discard('company_name')
    if not topics and not precondition:
        return {}
    if precondition:
        kind = 'precondition'
    elif topics <= {'contact_name', 'contact_phone'}:
        kind = 'contact'
    else:
        kind = 'identity'
    return {'kind': kind, 'topics': sorted(topics), 'precondition': precondition}


def _value(preferences, profile, profile_key, preference_key):
    for source, key in ((profile, profile_key), (preferences, preference_key)):
        value = source.get(key) if isinstance(source, dict) else ''
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def answer(text, preferences=None, *, style_id='standard', salt='', avoid_texts=()):
    """Answer identity questions only from configured values; list what is pending."""
    preferences = preferences if isinstance(preferences, dict) else {}
    info = classify(text)
    if not info:
        return None
    profile = preferences.get('company_profile') if isinstance(preferences.get('company_profile'), dict) else {}
    legal_name = _value(preferences, profile, 'legal_name', 'tenant_legal_name')
    business = _value(preferences, profile, 'business_activity', 'tenant_business_activity')
    website = _value(preferences, profile, 'website', 'tenant_website')
    contact = _value(preferences, profile, 'contact_name', 'tenant_contact_name')
    topics = set(info['topics'])
    answers, pending = [], []
    avoid = [' '.join(str(item).split()).casefold() for item in avoid_texts or () if str(item or '').strip()]

    def add(message):
        if message and message not in answers:
            answers.append(message)

    if 'sender' in topics:
        add(handler_sentence(style_id, salt='identity'))
    if 'company_name' in topics or info['precondition']:
        if legal_name:
            add('The tenant company is ' + legal_name + '.')
        else:
            pending.append('the tenant company name')
    if 'website' in topics:
        if website:
            add('Our company website on file is ' + website + '.')
        else:
            pending.append('the company website')
    if 'business' in topics or info['precondition']:
        sentence = ''
        for attempt in range(4):
            use_salt = f'{salt}:{attempt}' if attempt else str(salt or '')
            sentence = business_sentence(business, style_id, salt=use_salt or legal_name)
            if not sentence or not _avoided(sentence, avoid):
                break
        if sentence:
            add(sentence)
        else:
            pending.append('the tenant business activity')
    if 'contact_name' in topics:
        if contact:
            add('Our contact for this enquiry is ' + contact + '.')
        else:
            pending.append('a named contact person')
    if 'contact_phone' in topics:
        # No public phone number is shared; the sender is told we will follow up to arrange a call.
        add(callback_sentence(style_id, salt='identity_phone', avoid_texts=avoid))
    if pending:
        add('The following tenant identity details are still pending confirmation on our side: '
            + ', '.join(dict.fromkeys(pending))
            + '. We cannot provide or confirm them yet and will not invent them; we will share them once they are confirmed.')
    # Bound-company facts that identity topics do not cover (EIN, registration,
    # address, company email) come only from the conversation's bound company.
    from .company_library import company_answers
    for message in company_answers(preferences, text, style_id=style_id, exclude_topics=topics,
                                   salt=salt, avoid_texts=avoid):
        add(message)
    bound = bool(legal_name or business or website or contact)
    info.update(bound=bound, answers=answers, pending=list(dict.fromkeys(pending)),
                legal_name=legal_name, business=business, website=website, phone='', contact=contact)
    return info


def suppresses_questions(info, state):
    """Identity preconditions pause rental questioning until the details are settled."""
    if not info:
        return False
    state = state if isinstance(state, dict) else {}
    if info['kind'] == 'precondition':
        return True
    if info['kind'] != 'identity':
        return False
    if info.get('pending'):
        # Still progress concrete property/quotes the broker already supplied.
        return not state.get('quotes')
    return not state.get('facts') and not state.get('quotes')
