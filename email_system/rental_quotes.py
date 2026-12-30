"""Per-property / per-suite rate quotes and assumption-labelled estimates.

Quotes are evidence for replying to the broker, never a confirmed total monthly
rent. Only an explicitly stated whole-premises monthly rent (``monthly_rent``
fact) may drive hard budget decisions; estimates here are labelled assumptions.
"""
import math
import re
from decimal import Decimal, InvalidOperation

PRICE_NUMBER = re.compile(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?')
MONTH_MARKERS = re.compile(
    r'per\s*(?:sq\.?\s*(?:ft|foot|feet)|square\s*foot|sf)\s*(?:per|/|a)\s*month'
    r'|/\s*(?:sf|sq\.?\s*ft|square\s*foot)\s*(?:/|per\s*)?(?:month|mo)\b'
    r'|\bpsf\s*(?:/|per\s*)?(?:month|mo)\b'
    r'|per\s*month[^.\n]{0,25}(?:per\s*(?:sf|sq|square)|/\s*sf)'
    r'|每月.{0,6}(?:每)?(?:平方|尺|sf)|(?:每)?(?:平方英尺|平方尺|sf).{0,6}(?:/|每)\s*月', re.I)
YEAR_MARKERS = re.compile(
    r'per\s*(?:sq\.?\s*(?:ft|foot|feet)|square\s*foot|sf)\s*(?:per|/|a)\s*(?:year|yr|annum)'
    r'|/\s*(?:sf|sq\.?\s*ft|square\s*foot)\s*(?:/|per\s*)?(?:year|yr)\b'
    r'|\bpsf\s*(?:/|per\s*)?(?:year|yr)\b|\bper\s+year\b|\bannual(?:ly)?\b|每年', re.I)
MONTHLY_TOTAL = re.compile(r'per\s+month|monthly|a\s+month|/\s*mo\b|每月|月租', re.I)


def _norm(text):
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', str(text or '').casefold())


def _finite(value, low=0.0, high=100000000.0):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _numbers(text):
    found = []
    for token in PRICE_NUMBER.findall(str(text or '')):
        try:
            found.append(Decimal(token.replace(',', '')))
        except InvalidOperation:
            continue
    return found


def _number_in(number, evidence):
    try:
        target = Decimal(str(number))
    except InvalidOperation:
        return False
    return any(value == target for value in _numbers(evidence))


def _basis_marker(evidence, pattern):
    return bool(pattern.search(str(evidence or '')))


def _detect_basis(evidence, claimed):
    if claimed == 'sf_month' and _basis_marker(evidence, MONTH_MARKERS):
        return 'sf_month'
    if claimed == 'sf_year' and _basis_marker(evidence, YEAR_MARKERS):
        return 'sf_year'
    return 'unknown'


def normalize_quotes(items, sources, message_key):
    """Validate model-extracted quotes; drop anything not grounded in the source text."""
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        sid = item.get('source_id', 'current')
        evidence = item.get('evidence')
        if not isinstance(sid, str) or sid not in sources or not isinstance(evidence, str) or not evidence:
            continue
        source = str(sources[sid])
        if evidence not in source or len(evidence) > 6000:
            continue
        reference = item.get('reference')
        if not isinstance(reference, str) or not reference.strip() or len(reference) > 240:
            continue
        reference = ' '.join(reference.split())
        if _norm(reference) not in _norm(source):
            continue
        base_rate = item.get('base_rate')
        nnn_rate = item.get('nnn_rate')
        if base_rate is not None and not _finite(base_rate, 0.0001, 1000000):
            continue
        if nnn_rate is not None and not _finite(nnn_rate, 0.0001, 1000000):
            continue
        if base_rate is not None and not _number_in(base_rate, evidence):
            continue
        if nnn_rate is not None and not _number_in(nnn_rate, evidence):
            continue
        currency = item.get('currency') if isinstance(item.get('currency'), str) else ''
        currency = currency.strip().upper()[:3]
        if not currency:
            currency = 'USD' if re.search(r'\$|\bUSD\b', evidence, re.I) else ''
        if currency and not re.fullmatch('[A-Z]{3}', currency):
            continue
        suites = []
        raw_suites = item.get('suites') if isinstance(item.get('suites'), list) else []
        for suite in raw_suites[:16]:
            if not isinstance(suite, dict):
                continue
            label = suite.get('label') if isinstance(suite.get('label'), str) else ''
            label = ' '.join(label.split())[:60]
            area = suite.get('area_sf')
            if not label or _norm(label) not in _norm(evidence):
                continue
            if not _finite(area, 1, 10000000) or not _number_in(area, evidence):
                continue
            if any(_norm(existing['label']) == _norm(label) for existing in suites):
                continue
            suites.append({'label': label, 'area_sf': float(area)})
        area_sf = item.get('area_sf')
        if suites:
            area_sf = None
        elif area_sf is not None:
            if not _finite(area_sf, 1, 10000000) or not _number_in(area_sf, evidence):
                area_sf = None
            else:
                area_sf = float(area_sf)
        area_range = item.get('area_range') if isinstance(item.get('area_range'), str) else ''
        area_range = ' '.join(area_range.split())[:80]
        if area_range and (area_range not in evidence or not re.search(r'\d', area_range)):
            area_range = ''
        if base_rate is None and nnn_rate is None and not suites and area_sf is None and not area_range:
            continue
        nnn_evidence = item.get('nnn_evidence') if isinstance(item.get('nnn_evidence'), str) else ''
        if nnn_evidence and (nnn_evidence not in source or nnn_rate is None or not _number_in(nnn_rate, nnn_evidence)):
            nnn_evidence = ''
        quote = {
            'reference': reference,
            'source_id': sid,
            'evidence': evidence,
            'currency': currency or 'USD',
            'base_rate': float(base_rate) if base_rate is not None else None,
            'base_basis': _detect_basis(evidence, item.get('base_basis')) if base_rate is not None else '',
            'nnn_rate': float(nnn_rate) if nnn_rate is not None else None,
            'nnn_basis': (_detect_basis(nnn_evidence, item.get('nnn_basis'))
                          if nnn_rate is not None and nnn_evidence else 'unknown'),
            'suites': suites,
            'area_sf': area_sf,
            'area_range': area_range,
            'electricity_separate': bool(re.search(r'electric|电费', evidence, re.I)
                                         and re.search(r'\+\s*electric|electric(?:ity)?\s*(?:separate|extra|excluded|not included|billed)|另计|不含', evidence, re.I)),
            'message_key': str(message_key),
        }
        result.append(quote)
    return result


def _signature(quote):
    labels = tuple(sorted(_norm(suite['label']) for suite in quote.get('suites', [])))
    return (_norm(quote.get('reference', '')), labels)


def merge_quotes(state, quotes):
    """Store quotes per property/suite; newest evidence replaces the same scope."""
    if not quotes:
        return state.get('quotes', [])
    existing = list(state.get('quotes') or [])
    for quote in quotes:
        signature = _signature(quote)
        for index, current in enumerate(existing):
            if _signature(current) == signature:
                existing[index] = quote
                break
        else:
            existing.append(quote)
    state['quotes'] = existing[-24:]
    return state['quotes']


def _money(value):
    return f"{value:,.2f}"


def _area(value):
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}".rstrip('0').rstrip('.')


def _basis_label(basis):
    return {'sf_month': 'per square foot per month', 'sf_year': 'per square foot per year'}.get(basis, '')


def estimate(quote):
    """Assumption-labelled monthly estimate; never a confirmed whole-premises rent."""
    base_rate, nnn_rate = quote.get('base_rate'), quote.get('nnn_rate')
    basis = quote.get('base_basis')
    if base_rate is None or basis not in {'sf_month', 'sf_year'}:
        return None
    entries = quote.get('suites') or ([{'label': '', 'area_sf': quote['area_sf']}] if quote.get('area_sf') else [])
    if not entries:
        return None
    divisor = 1.0 if basis == 'sf_month' else 12.0
    nnn_basis = quote.get('nnn_basis')
    assumptions = []
    nnn_divisor = divisor
    if nnn_rate is not None:
        if nnn_basis in {'sf_month', 'sf_year'}:
            nnn_divisor = 1.0 if nnn_basis == 'sf_month' else 12.0
        else:
            assumptions.append('assuming the NNN charge uses the same area and billing period as the base rent')
    rows = []
    for entry in entries:
        area = float(entry['area_sf'])
        base_month = base_rate * area / divisor
        nnn_month = nnn_rate * area / nnn_divisor if nnn_rate is not None else 0.0
        rows.append({'label': entry.get('label', ''), 'area_sf': area, 'base_month': base_month,
                     'nnn_month': nnn_month, 'total_month': base_month + nnn_month})
    return {'basis': basis, 'nnn_basis': nnn_basis, 'rows': rows,
            'assumptions': assumptions, 'has_nnn': nnn_rate is not None}


def _rate_text(quote):
    currency = quote.get('currency') or 'USD'
    parts = []
    if quote.get('base_rate') is not None:
        suffix = {'sf_month': '/month', 'sf_year': '/year'}.get(quote.get('base_basis'), '')
        parts.append(f"{currency} {_money(quote['base_rate'])}/SF{suffix}")
    if quote.get('nnn_rate') is not None:
        suffix = {'sf_month': '/month', 'sf_year': '/year'}.get(quote.get('nnn_basis'), '')
        parts.append(f"NNN {currency} {_money(quote['nnn_rate'])}/SF{suffix}")
    text = ' plus '.join(parts)
    if quote.get('electricity_separate'):
        text += (', with electricity billed separately' if text else 'electricity billed separately')
    return text


def _target_names(quotes):
    names = []
    for quote in quotes:
        labels = [suite['label'] for suite in quote.get('suites', [])]
        if labels:
            names.append(quote['reference'] + ' (' + ', '.join(labels) + ')')
        else:
            names.append(quote['reference'])
    return names


def quote_notes(state):
    """Acknowledge quotes introduced in the current message, with assumption-labelled estimates."""
    state = state if isinstance(state, dict) else {}
    current_key = str(state.get('current_message_key') or '')
    quotes = [quote for quote in state.get('quotes') or [] if not current_key or quote.get('message_key') == current_key]
    if not quotes:
        return []
    notes = []
    for quote in quotes[:3]:
        reference = quote['reference']
        estimate_data = estimate(quote)
        has_rate = quote.get('base_rate') is not None or quote.get('nnn_rate') is not None
        if not has_rate:
            details = []
            for suite in quote.get('suites', [])[:8]:
                details.append(f"Suite {suite['label']} ({_area(suite['area_sf'])} SF)")
            if not details and quote.get('area_sf'):
                details.append(f"{_area(quote['area_sf'])} SF")
            if not details and quote.get('area_range'):
                details.append(quote['area_range'])
            text = f"We have noted the listing information for {reference}"
            if details:
                text += ': ' + ', '.join(details)
            text += '.'
            if quote.get('electricity_separate'):
                text += ' Electricity is listed as separate.'
            notes.append(text)
            continue
        if estimate_data:
            rows = estimate_data['rows']
            pieces = []
            for row in rows[:4]:
                label = (f"Suite {row['label']} ({_area(row['area_sf'])} SF)" if row['label'] else f"{_area(row['area_sf'])} SF")
                if estimate_data['has_nnn']:
                    pieces.append(f"{label}: about {quote['currency']} {_money(row['base_month'])} base rent plus "
                                  f"{quote['currency']} {_money(row['nnn_month'])} NNN = {quote['currency']} {_money(row['total_month'])} per month")
                else:
                    pieces.append(f"{label}: about {quote['currency']} {_money(row['total_month'])} per month base rent")
            sentence = (f"Based on the figures you provided for {reference} ({_rate_text(quote)}), "
                        + '; '.join(pieces) + '.')
            if estimate_data['assumptions']:
                sentence += ' This is an estimate only, ' + estimate_data['assumptions'][0] + '.'
            else:
                sentence += ' This is an estimate only and is not a confirmed total monthly rent.'
            within = [row for row in rows if row['total_month'] <= 5000]
            above = [row for row in rows if row['total_month'] > 5000]
            if len(rows) > 1 and within and above:
                sentence += (' On that assumption, '
                             + ', '.join((f"Suite {row['label']}" if row['label'] else f"{_area(row['area_sf'])} SF") for row in within[:5])
                             + ' would be within our USD 5,000 monthly budget, while '
                             + ', '.join((f"Suite {row['label']}" if row['label'] else f"{_area(row['area_sf'])} SF") for row in above[:3])
                             + ' would be above it; please confirm the final figures.')
            notes.append(sentence)
        else:
            text = f"We have noted the quote for {reference}: {_rate_text(quote)}."
            if quote.get('base_rate') is not None and quote.get('base_basis') == 'unknown':
                text += ' The billing period is not stated, so we have not treated it as a confirmed monthly total.'
            elif quote.get('nnn_rate') is not None and quote.get('nnn_basis') == 'unknown':
                text += ' The NNN billing period is not stated, so we have not treated this as a confirmed total monthly rent.'
            if quote.get('suites'):
                text += ' Suites mentioned: ' + ', '.join(suite['label'] for suite in quote['suites'][:8]) + '.'
            notes.append(text)
    return notes


def quote_followup_question(state):
    """One or two concrete asks about the quoted properties instead of a generic checklist."""
    state = state if isinstance(state, dict) else {}
    quotes = state.get('quotes') or []
    if not quotes:
        return ''
    facts = state.get('facts', {})
    if 'monthly_rent' in facts and facts['monthly_rent'].get('message_key') == str(state.get('current_message_key', '')):
        return ''
    names = _target_names(quotes[:3])
    targets = '; '.join(names)
    unknown_basis = any(quote.get('base_rate') is not None and quote.get('base_basis') not in {'sf_month', 'sf_year'}
                        for quote in quotes)
    missing_area = any(not quote.get('suites') and not quote.get('area_sf') for quote in quotes)
    has_rate = any(quote.get('base_rate') is not None or quote.get('nnn_rate') is not None for quote in quotes)
    single = len(quotes) == 1 and not quotes[0].get('suites') and not quotes[0].get('area_sf') and not quotes[0].get('area_range')
    if unknown_basis:
        question = (f"Could you confirm whether the quoted rate for {targets} is per square foot per year or per month")
        if missing_area:
            question += ', the size of the specific available suite(s)'
        question += ', and the total monthly rent' + ('' if single else ' for each suite') + ' including NNN and any other charges?'
        return question
    question = f"Could you confirm whether {targets} {'is' if single else 'are'} currently available"
    if missing_area:
        question += ', the size of the specific available suite(s)'
    question += ', and the total monthly rent' + ('' if single else ' for each')
    question += ', including NNN and any other charges?' if has_rate else ', including any mandatory charges?'
    question += ' Any figures above are estimates only until you confirm them.'
    return question
