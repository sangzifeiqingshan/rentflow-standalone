"""Validate customer rent evidence before accepting a monthly USD quote."""

from decimal import Decimal, InvalidOperation
import re

LIMIT = Decimal('5000')
NUMBER = r'\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?'
MONTH = re.compile(r'(?:per|a|each)\s+month|/\s*(?:month|mo)\b|\bmonthly\b|每月|月租|/月', re.I)
UNSUPPORTED = re.compile(
    r'\bpsf\b|\bsq\.?\s*(?:ft|m)\b|\bsf\b|\bsqm\b|square\s+(?:foot|feet|metre|meter)|per\s+(?:year|annum|week|day)|'
    r'/\s*(?:year|yr|week|day|sf|sq)|\bannual(?:ly)?\b|每年|每周|每天|每平方|'
    r'\b(?:CAD|AUD|HKD|SGD|NZD|CNY|RMB|EUR|GBP|Canadian|Australian)\b|[€£¥]|\b[CASHN]\$', re.I)


def amount(value):
    try:
        result = Decimal(str(value).replace(',', ''))
        return result if result.is_finite() and result >= 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def assess_quote(value, evidence, history=()):
    """No unit conversions or model-provided currency assumptions."""
    price = amount(value)
    text = str(evidence or '').strip()
    numbers = [amount(token) for token in re.findall(NUMBER, text)]
    # The quoted amount must literally occur in customer evidence, not just in
    # an LLM value. Ranges and alternative amounts need explicit clarification.
    if price is None or price not in numbers or len(set(numbers)) != 1 or UNSUPPORTED.search(text):
        return 'unclear'
    if re.search(r'\b(?:from|starting|between|about|approximately)\b|起|左右|大约|[~–—]|\d\s*-\s*\d', text, re.I):
        return 'unclear'
    usd = bool(re.search(r'\bUSD\b|US\s*\$|\$|美元|美金', text, re.I))
    monthly = bool(MONTH.search(text))
    # A bare amount may answer the immediately preceding question only when
    # that question explicitly establishes USD and a monthly total.
    previous = next((turn.get('text', '') for turn in reversed(list(history))
                     if turn.get('speaker') == 'assistant'), '')
    if not UNSUPPORTED.search(previous):
        usd = usd or bool(re.search(r'\bUSD\b|US\s*\$|美元', previous, re.I))
        monthly = monthly or bool(MONTH.search(previous))
    if not usd or not monthly:
        return 'unclear'
    return 'acceptable' if price < LIMIT else 'over_budget'


def quote_policy(facts, history):
    if facts.get('quote') is None:
        return 'missing'
    # Revalidate stored facts against actual customer messages, including legacy
    # conversations created before this policy. Never trust a cached status.
    turns = list(history)
    for index in range(len(turns) - 1, -1, -1):
        turn = turns[index]
        if turn.get('speaker') != 'customer':
            continue
        text = turn.get('text', '')
        if amount(facts['quote']) in [amount(x) for x in re.findall(NUMBER, text)]:
            return assess_quote(facts['quote'], text, turns[:index])
    return 'unclear'


def budget_reply(policy):
    if policy == 'over_budget':
        return ('Hello,\n\nThe quoted rent is outside our budget. '
                'Could you offer a total monthly rent below US$5,000?')
    return ('Hello,\n\nCould you confirm the total monthly rent in USD for the entire office? '
            'We can only consider rent below US$5,000 per month.')


def enforce_budget(result, state, content):
    """Final deterministic check, after every model wording/repair path."""
    facts = state.get('facts', {})
    history = state.get('history', [])
    if re.search(r'do not contact|don.t contact|stop emailing|unsubscribe|no more emails|不要再联系|退订', content, re.I):
        # A budget question must never turn an opt-out into another sales ask.
        reply = 'Hello,\n\nUnderstood. We will not contact you further.'
        if history and history[-1].get('speaker') == 'assistant':
            history[-1] = {'speaker': 'assistant', 'text': reply}
        state.update(last_reply=reply, last_action='courtesy', last_audience='customer', handoff='')
        return dict(result, action='send_email', reply=reply, finance_pending=False,
                    handoff=False, completed=False, budget_check='opt_out')
    policy = quote_policy(facts, history)
    # Do not let the model ignore a new price and retain a previously acceptable
    # quote. This uses the actual incoming text, never generated reply text.
    rent_context = re.search(r'\brent\b|\basking\b|\bpsf\b|月租', content, re.I) or MONTH.search(content)
    if rent_context or re.fullmatch(r'\s*(?:' + NUMBER + r')\s*[.!]?\s*', content):
        money = re.search(r'(?:US\s*\$|[$€£¥]|\b(?:USD|EUR|GBP|CAD|AUD|CNY)\s*)\s*(' + NUMBER + r')', content, re.I)
        if not money:
            money = re.search('(' + NUMBER + ')', content)
        if money:
            quoted = amount(money.group(1))
            policy = assess_quote(quoted, content, history[:-2])
            facts = dict(facts, quote=int(quoted) if quoted == quoted.to_integral() else str(quoted))
            state['facts'] = facts
    acceptance = re.search(
        r'\b(?:accept|agree|agreed|commit|work(?:s)? for us|rent (?:is |sounds )?(?:fine|acceptable)|'
        r'(?:can|will|would) (?:pay|proceed)|happy to proceed|that works|sounds good)\b', result.get('reply', ''), re.I)
    if acceptance:
        for token in re.findall(r'(?:US\s*\$|\$|\bUSD\s*)\s*(' + NUMBER + r')', result.get('reply', ''), re.I):
            if amount(token) >= LIMIT:
                policy = 'over_budget'
    if policy == 'acceptable' or (policy == 'missing' and not acceptance and not result.get('finance_pending')):
        return result
    # Preserve stop/wait acknowledgements; finance and acceptance never bypass
    # the budget check, even when old statuses say everything is completed.
    if state.get('last_action') == 'courtesy' and not acceptance and not result.get('finance_pending'):
        return result
    from .progress import waiting_message
    if waiting_message(content) and not acceptance and not result.get('finance_pending'):
        return result
    reply = budget_reply(policy)
    statuses = dict(state.get('statuses', {}), quote='in_progress')
    history = list(history)
    if history and history[-1].get('speaker') == 'assistant':
        history[-1] = {'speaker': 'assistant', 'text': reply}
    else:
        history.append({'speaker': 'assistant', 'text': reply})
    state.update(statuses=statuses, history=history, last_reply=reply,
                 last_action='ask', last_audience='customer', handoff='')
    return dict(result, action='send_email', reply=reply, statuses=statuses,
                finance_pending=False, completed=False, handoff=False,
                rental_progress={'next_item': 'quote', 'next_question': reply.split('\n\n')[-1]},
                budget_check=policy)
