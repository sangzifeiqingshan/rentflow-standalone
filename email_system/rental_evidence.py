"""Conservative checks for explicit price qualifiers and conditional bills."""
import re


def boolean_contradiction(field, value, evidence):
    """Reject obvious polarity conflicts; uncertainty remains a clarification."""
    if value is not True:
        return False
    subjects = {
        'independent_water_bill': r'water|水', 'independent_electricity_bill': r'electric|power|电',
        'garbage_bill': r'garbage|waste|垃圾', 'internet_bill': r'internet|网费',
        'walkthrough_video': r'indoor|interior|inside|室内', 'exterior_video': r'outdoor|exterior|outside|室外',
        'door_sign_video': r'sign|company.name|门牌|公司名', 'mail_receiving': r'receiv|letters?|mail|收信',
        'mail_photo': r'photo|拍照', 'commercial_address': r'commercial|商业',
        'independent_office': r'independent|separate|独立', 'shared_office': r'shared|cowork|共享',
        'rental_available': r'available|rent|可租', 'sublease_allowed': r'sublea|转租',
        'b_tenant_a_guarantor': r'guarant|担保', 'deposit_one_pay_one': r'deposit|monthly|押|月付',
    }
    subject=subjects.get(field)
    if not subject:return False
    for clause in re.split(r'[.!?;。！？；\n]|\bbut\b|\bhowever\b',evidence,flags=re.I):
        if not re.search(subject,clause,re.I):continue
        text=re.sub(r'\bnot only\b','',clause,flags=re.I)
        negatives=(r"\b(?:cannot|can't|unable|unavailable|never)\b|\b(?:do|does|will|would|can|is|are)\s+not\b"
                   r"|\b(?:isn|aren|don|won|couldn|wouldn)['’]t\b"
                   r"|\bno\s+(?:separate\s+|independent\s+)?(?:water|electricity|internet|garbage|waste|sublease|bills?)\b"
                   r"|不能|无法|不提供|不接受|不是|并非")
        if field=='shared_office':
            # "no shared space / not shared" contradicts a shared-office confirmation,
            # but is consistent wording for an independent office or separate bill.
            negatives+=r"|\bno\s+(?:shared|cowork\w*|shared[- ]office)\b|\bnot\s+(?:a\s+)?(?:shared|cowork\w*)\b"
        if re.search(negatives,text,re.I):
            return True
    return False


def fee_scope_supported(field, targets, quote, question=''):
    patterns=({'walkthrough':r'indoor|interior|inside|室内','exterior':r'outdoor|exterior|outside|室外',
               'door_sign':r'company[ -]?name|company sign|door sign|signage|门牌|公司名'} if field=='video_fee'
              else {'receiving':r'receiv|收信|代收','photo':r'photo|拍照'})
    context=quote
    # Context can resolve a named bundle, never turn an indoor-only quote into all.
    if question and re.search(r'all (?:three|requested|agreed)|both|requested (?:videos|filming|services)|全部|两项',quote,re.I):
        context+='\n'+question
    return all(re.search(patterns[target],context,re.I) for target in targets)


def rent_total_uncertain(text, amount=None):
    """A base quote is not the total; never compute missing charges ourselves."""
    lines=re.split(r'[\n!?]|(?<=[a-zA-Z])\.(?=\s|$)',text)
    lines=[line for line in lines if not (
        re.search(r'video|filming|letters?|photos?|mail receiving|company.name sign',line,re.I)
        and not re.search(r'\brent\b|\blease\b|NNN|CAM|tax|operating expenses',line,re.I))]
    text='\n'.join(lines)
    nnn_mention = re.search(r'\b(?:NNN|CAM)\b', text, re.I)
    nnn_included = re.search(
        r'\b(?:including|includes?|included|inclusive of)\b[^\n.!?]{0,40}\b(?:NNN|CAM)\b'
        r'|\b(?:NNN|CAM)\b[^\n.!?]{0,20}\b(?:is\s+|are\s+)?(?:included|inclusive)\b', text, re.I)
    risk = re.search(
        r'\bbase rent\b|\b(?:plus|excluding|excludes?|additional|extra)\b[^\n.!?]{0,100}'
        r'(?:NNN|CAM|tax|insurance|maintenance|operating|fees?|charges?|utilities)|'
        r'\b(?:NNN|CAM|taxes|operating expenses)\b[^\n.!?]{0,60}'
        r'(?:extra|additional|not included|excluded|TBD)|'
        r'另[加付].{0,20}(?:费用|税|物业)',
        text, re.I) or (nnn_mention and not nnn_included)
    if not risk:
        return False
    if re.search(r'\b(?:NNN|CAM|fees?|charges?|taxes|operating expenses)\b[^\n]{0,60}'
                 r'\b(?:TBD|unknown|pending|undetermined)\b',text,re.I):
        return True
    # Only an explicit inclusive monthly total can supersede a base quote.
    for line in re.split(r'[\n!?]|(?<=[a-zA-Z])\.(?=\s|$)', text):
        if not re.search(r'\b(?:all[- ]in|total|gross)\b', line, re.I):
            continue
        if not re.search(r'per month|monthly|/mo\b', line, re.I):
            continue
        if not re.search(r'includ(?:es?|ing) all|all[- ]in|no (?:additional|extra|other) (?:mandatory )?(?:fees|charges)'
                         r'|\binclud(?:es?|ing)\b[^\n]{0,40}\b(?:NNN|CAM|taxes?|operating expenses?|mandatory)\b'
                         r'|\b(?:NNN|CAM|taxes?|operating expenses?)\b[^\n]{0,20}\b(?:is\s+|are\s+)?(?:included|inclusive)\b'
                         r'|\binclusive of\b', line, re.I):
            continue
        if re.search(r'\bplus\b|\bexclud|\bTBD\b|unknown|estimat|approximately|pending|subject to|\bbase rent\b', line, re.I):
            continue
        if amount is not None:
            numbers = re.findall(r'\d+(?:,\d{3})*(?:\.\d+)?', line)
            if not any(float(n.replace(',', '')) == amount for n in numbers):
                continue
        return False
    return True


def conditional_bills(text):
    """Catch explicit application prerequisites even if model conditions omit them."""
    results = {}
    for sentence in re.split(r'[\n!?]|(?<=[a-zA-Z])\.(?=\s|$)', text):
        if not re.search(r'bills?|账单', sentence, re.I):
            continue
        prerequisite = re.search(r'(?:only\s+)?after\s+(?:the\s+)?(?:application|approval|lease (?:approval|signing))[^.!?\n]*|申请.{0,12}后', sentence, re.I)
        if not prerequisite:
            continue
        for field, pattern in [('independent_water_bill', r'water|水'),
                               ('independent_electricity_bill', r'electric|power|电')]:
            if re.search(pattern, sentence, re.I):
                results[field] = {'field': field, 'evidence': sentence.strip(),
                                  'condition': prerequisite.group().strip(), 'source_id': 'current',
                                  'reference': '', 'kind': '', 'description': ''}
    return results
