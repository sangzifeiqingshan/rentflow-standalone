"""Conservative checks for explicit price qualifiers and conditional bills."""
import re


def rent_total_uncertain(text, amount=None):
    """A base quote is not the total; never compute missing charges ourselves."""
    lines=re.split(r'[\n!?]|(?<=[a-zA-Z])\.(?=\s|$)',text)
    lines=[line for line in lines if not (
        re.search(r'video|filming|letters?|photos?|mail receiving|company.name sign',line,re.I)
        and not re.search(r'\brent\b|\blease\b|NNN|CAM|tax|operating expenses',line,re.I))]
    text='\n'.join(lines)
    risk = re.search(
        r'\bbase rent\b|\b(?:plus|excluding|excludes?|additional|extra)\b[^\n.!?]{0,100}'
        r'(?:NNN|CAM|tax|insurance|maintenance|operating|fees?|charges?|utilities)|'
        r'\b(?:NNN|CAM|taxes|operating expenses)\b[^\n.!?]{0,60}'
        r'(?:extra|additional|not included|excluded|TBD)|'
        r'\b(?:NNN|CAM)\b(?![^\n.!?]{0,20}\bincluded\b)|另[加付].{0,20}(?:费用|税|物业)',
        text, re.I)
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
        if not re.search(r'includ(?:es?|ing) all|all[- ]in|no (?:additional|extra|other) (?:mandatory )?(?:fees|charges)', line, re.I):
            continue
        if re.search(r'\bplus\b|\bexclud|\bTBD\b|unknown|estimat|approximately|pending|subject to', line, re.I):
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
