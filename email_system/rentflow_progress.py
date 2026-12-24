"""Persist and query RentFlow case progress for the progress-bar feature.

The intent-recognition module submits a per-turn snapshot (``statuses`` and
``facts`` from ``rentflow_agent``); this module projects it into the progress
tables. It never changes the reply workflow itself.
"""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json

STAGES = (
    ('quote', '报价'),
    ('rental_guarantee', '出租/担保'),
    ('bills', '账单'),
    ('video', '房屋视频'),
    ('door_sign', '门口视频'),
    ('payment', '付款'),
    ('receipt', '回执'),
)
STAGE_KEYS = tuple(stage for stage, _ in STAGES)

ITEMS = (
    'quote', 'rental', 'guarantee', 'bills', 'video', 'door_sign_video',
    'tip_bills', 'tip_video', 'payment', 'payment_receipt',
)
ITEM_STATUSES = ('pending', 'in_progress', 'completed', 'blocked')

# Items belonging to each display stage. Serial progression allows an item to be
# active only once its earliest stage is reached (tip_video is shared by video
# and door_sign, so it opens with the earlier video stage).
ITEM_STAGES = {
    'quote': ('quote',),
    'rental': ('rental_guarantee',),
    'guarantee': ('rental_guarantee',),
    'bills': ('bills',),
    'tip_bills': ('bills',),
    'video': ('video',),
    'tip_video': ('video', 'door_sign'),
    'door_sign_video': ('door_sign',),
    'payment': ('payment',),
    'payment_receipt': ('receipt',),
}

ARTIFACT_TYPES = (
    'utility_bill', 'internet_bill', 'garbage_bill',
    'video', 'door_sign_video', 'payment_receipt',
)
ARTIFACT_STAGE = {
    'utility_bill': 'bills',
    'internet_bill': 'bills',
    'garbage_bill': 'bills',
    'video': 'video',
    'door_sign_video': 'door_sign',
    'payment_receipt': 'receipt',
}
ARTIFACT_STATUSES = ('pending', 'requested', 'in_progress', 'received', 'blocked', 'not_required')
BRANCHES = (
    '', 'direct', 'tip_required', 'tip_negotiating', 'tip_agreed',
    'refused_even_with_tip', 'county_backup', 'manual',
)
TIP_STATUSES = ('none', 'negotiating', 'agreed', 'refused')
ACTIONS = ('none', 'courtesy', 'ask', 'clarify', 'send_payment_reminder', 'handoff', 'done')
AUDIENCES = ('customer', 'finance', 'none')
OVERALL_STATUSES = ('active', 'waiting', 'blocked', 'handoff', 'completed', 'failed')
STAGE_STATUSES = ('in_progress', 'waiting_customer', 'blocked', 'handoff', 'completed')
ACTORS = ('ai', 'manual', 'finance', 'system')

ARTIFACT_FIELDS = (
    'status', 'branch', 'branch_note', 'tip_amount', 'tip_status', 'evidence', 'source',
    'attachment_id', 'file_name', 'received_at', 'verified', 'verified_by', 'notes',
)
_ARTIFACT_STATUS_RANK = {'pending': 0, 'requested': 1, 'in_progress': 2, 'received': 3}


class ProgressError(ValueError):
    """Invalid progress payload or state."""


class ProgressConflict(ProgressError):
    """Version or idempotency conflict."""


class ProgressNotFound(ProgressError):
    """Progress or artifact row does not exist."""


def _utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _number(value, field, minimum=None):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ProgressError(f'{field} 必须是数字')
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ProgressError(f'{field} 必须是数字')
    if not amount.is_finite():
        raise ProgressError(f'{field} 必须是有限数字')
    if minimum is not None and amount < minimum:
        raise ProgressError(f'{field} 不能小于 {minimum}')
    return float(amount)


def _text(value, field, limit=1000, required=False):
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise ProgressError(f'{field} 必须是字符串')
    if required and not value.strip():
        raise ProgressError(f'{field} 不能为空')
    if len(value) > limit:
        raise ProgressError(f'{field} 超过长度上限 {limit}')
    return value


def _integer(value, field, minimum=None, maximum=None):
    if value is None or value == '':
        return None
    if type(value) is not int:
        raise ProgressError(f'{field} 必须是整数')
    if minimum is not None and value < minimum:
        raise ProgressError(f'{field} 不能小于 {minimum}')
    if maximum is not None and value > maximum:
        raise ProgressError(f'{field} 不能大于 {maximum}')
    return value


def _bool_flag(value, field):
    if value is None or value == '':
        return 0
    if isinstance(value, bool):
        return int(value)
    if type(value) is int and value in (0, 1):
        return value
    raise ProgressError(f'{field} 必须是 0/1 或布尔值')


def _validate_statuses(value):
    if not isinstance(value, dict):
        raise ProgressError('statuses 必须是对象')
    normalized = {item: 'pending' for item in ITEMS}
    for item, status in value.items():
        if item not in ITEMS:
            raise ProgressError(f'未知事项 {item}')
        if status not in ITEM_STATUSES:
            raise ProgressError(f'{item} 的状态非法')
        normalized[item] = status
    return normalized


def _validate_facts(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProgressError('facts 必须是对象')
    facts = {}
    for key in ('quote', 'quote_currency', 'rental', 'guarantee', 'bills', 'video',
                'tip_bills', 'tip_video', 'payment', 'payment_receipt'):
        if key in value and value[key] is not None:
            facts[key] = value[key]
    if 'quote' in facts:
        facts['quote'] = _number(facts['quote'], 'facts.quote', 0)
    for key in ('tip_bills', 'tip_video'):
        if key in facts:
            facts[key] = _number(facts[key], f'facts.{key}', 0)
    if 'rental' in facts and not isinstance(facts['rental'], bool):
        raise ProgressError('facts.rental 必须是布尔值')
    if 'payment_receipt' in facts:
        facts['payment_receipt'] = _integer(facts['payment_receipt'], 'facts.payment_receipt', 0)
    for key in ('quote_currency', 'guarantee', 'bills', 'video', 'payment'):
        if key in facts and not isinstance(facts[key], str):
            raise ProgressError(f'facts.{key} 必须是字符串')
    return facts


def _validate_updates(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProgressError('updates 必须是数组')
    updates = []
    for index, update in enumerate(value):
        if not isinstance(update, dict):
            raise ProgressError(f'updates[{index}] 必须是对象')
        item = update.get('item')
        status = update.get('status')
        if item not in ITEMS:
            raise ProgressError(f'updates[{index}].item 非法')
        if status not in ITEM_STATUSES:
            raise ProgressError(f'updates[{index}].status 非法')
        evidence = _text(update.get('evidence'), f'updates[{index}].evidence', 4000)
        correction = update.get('correction', False)
        if not isinstance(correction, bool):
            raise ProgressError(f'updates[{index}].correction 必须是布尔值')
        updates.append({
            'item': item, 'status': status, 'value': update.get('value'),
            'evidence': evidence, 'correction': correction,
        })
    return updates


def _validate_artifact_fields(source, prefix=''):
    """Validate and normalize optional artifact fields from hints or manual updates."""
    fields = {}
    if 'status' in source and source['status'] is not None:
        if source['status'] not in ARTIFACT_STATUSES:
            raise ProgressError(f'{prefix}status 非法')
        fields['status'] = source['status']
    if 'branch' in source and source['branch'] is not None:
        if source['branch'] not in BRANCHES:
            raise ProgressError(f'{prefix}branch 非法')
        fields['branch'] = source['branch']
    if 'tip_status' in source and source['tip_status'] is not None:
        if source['tip_status'] not in TIP_STATUSES:
            raise ProgressError(f'{prefix}tip_status 非法')
        fields['tip_status'] = source['tip_status']
    if 'tip_amount' in source and source['tip_amount'] is not None:
        fields['tip_amount'] = _number(source['tip_amount'], f'{prefix}tip_amount', 0)
    if 'attachment_id' in source and source['attachment_id'] is not None:
        fields['attachment_id'] = _integer(source['attachment_id'], f'{prefix}attachment_id', 1)
    if 'verified' in source and source['verified'] is not None:
        fields['verified'] = _bool_flag(source['verified'], f'{prefix}verified')
    for key, limit in (('branch_note', 2000), ('evidence', 4000), ('source', 100),
                       ('file_name', 500), ('received_at', 64), ('verified_by', 200), ('notes', 4000)):
        if key in source and source[key] is not None:
            fields[key] = _text(source[key], f'{prefix}{key}', limit)
    return fields


def _validate_hints(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProgressError('artifact_hints 必须是数组')
    hints = []
    for index, hint in enumerate(value):
        if not isinstance(hint, dict):
            raise ProgressError(f'artifact_hints[{index}] 必须是对象')
        artifact_type = hint.get('artifact_type')
        if artifact_type not in ARTIFACT_TYPES:
            raise ProgressError(f'artifact_hints[{index}].artifact_type 非法')
        hints.append({'artifact_type': artifact_type,
                      **(_validate_artifact_fields(hint, f'artifact_hints[{index}].'))})
    return hints


def validate_turn_payload(payload):
    """Validate one intent-recognition turn and return a normalized copy."""
    if not isinstance(payload, dict):
        raise ProgressError('需要 JSON 对象')
    conversation_key = _text(payload.get('conversation_key'), 'conversation_key', 200, required=True).strip()
    message_key = _text(payload.get('message_key'), 'message_key', 200, required=True).strip()
    turn_version = _integer(payload.get('turn_version'), 'turn_version', 1)
    if turn_version is None:
        raise ProgressError('turn_version 必填')
    action = payload.get('action', 'none')
    if action not in ACTIONS:
        raise ProgressError('action 非法')
    audience = payload.get('audience', 'none')
    if audience not in AUDIENCES:
        raise ProgressError('audience 非法')
    confidence = payload.get('confidence')
    if confidence is not None:
        confidence = _number(confidence, 'confidence')
        if confidence is None or not 0 <= confidence <= 1:
            raise ProgressError('confidence 必须在 0 到 1 之间')
    handoff = payload.get('handoff', False)
    if not isinstance(handoff, (bool, str)):
        raise ProgressError('handoff 必须是布尔值或字符串')
    completed = payload.get('completed', False)
    if not isinstance(completed, bool):
        raise ProgressError('completed 必须是布尔值')
    account_id = _integer(payload.get('account_id'), 'account_id', 1)
    last_inbound_id = _integer(payload.get('last_inbound_id'), 'last_inbound_id', 0) or 0
    facts = _validate_facts(payload.get('facts'))
    statuses = _serial_statuses(_validate_statuses(payload.get('statuses')), facts)
    updates = []
    for update in _validate_updates(payload.get('updates')):
        normalized_status = statuses[update['item']]
        if update['status'] != 'pending' and normalized_status == 'pending':
            continue  # Unreached stages stay pending; ignore premature progress updates.
        updates.append({**update, 'status': normalized_status})
    hints = _validate_hints(payload.get('artifact_hints'))
    stages = _raw_stage_states(statuses, facts)
    current = next((index for index, stage in enumerate(STAGE_KEYS)
                    if stages[stage] not in ('completed', 'not_required')), None)
    if current is not None:
        hints = [hint for hint in hints
                 if STAGE_KEYS.index(ARTIFACT_STAGE[hint['artifact_type']]) <= current]
    return {
        'conversation_key': conversation_key,
        'message_key': message_key,
        'turn_version': turn_version,
        'case_id': _text(payload.get('case_id'), 'case_id', 200).strip(),
        'property_id': _text(payload.get('property_id'), 'property_id', 200).strip(),
        'account_id': account_id,
        'recipient': _text(payload.get('recipient'), 'recipient', 320).strip(),
        'speaker': _text(payload.get('speaker'), 'speaker', 32).strip(),
        'action': action,
        'audience': audience,
        'confidence': confidence,
        'reason': _text(payload.get('reason'), 'reason', 4000),
        'handoff': handoff,
        'completed': completed,
        'last_inbound_id': last_inbound_id,
        'statuses': statuses,
        'facts': facts,
        'updates': updates,
        'artifact_hints': hints,
    }


def _raw_stage_states(statuses, facts):
    """Derive stage statuses from items/facts before serial ordering is applied."""
    def single(item):
        status = statuses.get(item, 'pending')
        if status == 'completed':
            return 'completed'
        if status == 'blocked':
            return 'blocked'
        if status == 'in_progress':
            return 'in_progress'
        return 'pending'

    rental = single('rental')
    guarantee = single('guarantee')
    if rental == 'completed':
        if facts.get('rental') is False:
            rental_stage = 'completed' if guarantee == 'completed' else guarantee
        else:
            rental_stage = 'completed'
    elif 'blocked' in (rental, guarantee):
        rental_stage = 'blocked'
    elif 'in_progress' in (rental, guarantee):
        rental_stage = 'in_progress'
    else:
        rental_stage = 'pending'

    payment = single('payment')
    if facts.get('payment') == 'skipped':
        payment = 'completed'
    if facts.get('payment') == 'skipped':
        receipt = 'not_required'
    else:
        receipt = single('payment_receipt')

    return {
        'quote': single('quote'),
        'rental_guarantee': rental_stage,
        'bills': single('bills'),
        'video': single('video'),
        'door_sign': single('door_sign_video'),
        'payment': payment,
        'receipt': receipt,
    }


def _serial_stage_states(stages):
    """Only the first unfinished stage may be active; later stages stay pending."""
    current = next((index for index, stage in enumerate(STAGE_KEYS)
                    if stages[stage] not in ('completed', 'not_required')), None)
    if current is None:
        return dict(stages)
    result = dict(stages)
    for stage in STAGE_KEYS[current + 1:]:
        result[stage] = 'pending'
    return result


def _serial_statuses(statuses, facts):
    """Clamp items of unreached stages to pending so flow advances one stage at a time."""
    stages = _raw_stage_states(statuses, facts)
    current = next((index for index, stage in enumerate(STAGE_KEYS)
                    if stages[stage] not in ('completed', 'not_required')), None)
    if current is None:
        return dict(statuses)
    normalized = dict(statuses)
    for item, item_stages in ITEM_STAGES.items():
        if min(STAGE_KEYS.index(stage) for stage in item_stages) > current:
            normalized[item] = 'pending'
    return normalized


def _stage_states(statuses, facts):
    """Return a serial status per display stage: completed / not_required / in_progress / pending / blocked."""
    return _serial_stage_states(_raw_stage_states(statuses, facts))


def _compute_overview(statuses, facts, payload):
    stages = _stage_states(statuses, facts)
    current = next((stage for stage in STAGE_KEYS if stages[stage] not in ('completed', 'not_required')), 'completed')
    handoff = payload.get('handoff')
    handoff_reason = ''
    if handoff is True:
        handoff_reason = payload.get('reason') or '转人工'
    elif isinstance(handoff, str) and handoff.strip():
        handoff_reason = handoff.strip()

    if handoff_reason or payload.get('action') == 'handoff':
        overall = 'handoff'
    elif any(status == 'blocked' for status in statuses.values()):
        overall = 'blocked'
    elif payload.get('action') == 'done' or payload.get('completed') or current == 'completed':
        overall = 'completed'
    else:
        overall = 'active'

    if overall == 'handoff':
        stage_status = 'handoff'
    elif current == 'completed' or overall == 'completed':
        stage_status = 'completed'
    elif stages.get(current) == 'blocked':
        stage_status = 'blocked'
    else:
        stage_status = 'in_progress'

    scores = {'completed': 1.0, 'not_required': 1.0, 'in_progress': 0.5, 'pending': 0.0, 'blocked': 0.0}
    percent = round(100 * sum(scores[stages[stage]] for stage in STAGE_KEYS) / len(STAGE_KEYS))
    blocked = [item for item in ITEMS if statuses.get(item) == 'blocked']
    next_item = ''
    try:
        from .rentflow_agent.progress import progress_context
        next_item = progress_context(statuses, facts).get('next_item') or ''
    except Exception:  # Progress projection must never break the API on import issues.
        next_item = next((item for item in ITEMS if statuses.get(item) != 'completed'), '')
    return {
        'current_stage': current,
        'stage_status': stage_status,
        'overall_status': overall,
        'progress_percent': percent,
        'next_item': next_item,
        'blocked_reason': ', '.join(blocked) if blocked else '',
        'handoff_reason': handoff_reason,
        'stages': stages,
    }


def _derive_item_artifact(item_status, tip_status, tip_value, fact_value, is_required=True):
    """Map one item (bills/video/door_sign_video) to artifact status and branch."""
    if not is_required and item_status == 'pending':
        return {'status': 'pending', 'branch': '', 'tip_status': 'none', 'tip_amount': None}
    tip_amount = _number(tip_value, 'tip_value', 0) if tip_value is not None else None
    if item_status == 'pending':
        return {'status': 'pending', 'branch': '', 'tip_status': 'none', 'tip_amount': tip_amount}
    if item_status == 'blocked' or tip_status == 'blocked':
        return {'status': 'blocked', 'branch': 'refused_even_with_tip',
                'tip_status': 'refused', 'tip_amount': tip_amount}
    if tip_status == 'completed':
        return {'status': 'in_progress', 'branch': 'tip_agreed',
                'tip_status': 'agreed', 'tip_amount': tip_amount}
    if tip_status == 'in_progress':
        branch = 'tip_negotiating' if tip_amount is not None else 'tip_required'
        return {'status': 'in_progress', 'branch': branch,
                'tip_status': 'negotiating', 'tip_amount': tip_amount}
    if tip_status in ('blocked', 'refused'):
        return {'status': 'blocked', 'branch': 'refused_even_with_tip',
                'tip_status': 'refused', 'tip_amount': tip_amount}
    if item_status == 'completed' and tip_status == 'pending' and fact_value in (
            'declined', 'hesitant', 'fee_requested'):
        return {'status': 'in_progress', 'branch': 'tip_required',
                'tip_status': 'negotiating', 'tip_amount': tip_amount}
    return {'status': 'in_progress', 'branch': 'direct', 'tip_status': 'none', 'tip_amount': tip_amount}


def derive_artifacts(statuses, facts, hints=()):
    """Build one artifact row per type from the recognition snapshot and optional hints."""
    now = _utc()
    derived = {}
    bills = _derive_item_artifact(statuses.get('bills', 'pending'), statuses.get('tip_bills', 'pending'),
                                  facts.get('tip_bills'), facts.get('bills'))
    for artifact_type in ('utility_bill', 'internet_bill', 'garbage_bill'):
        derived[artifact_type] = dict(bills)
    derived['video'] = _derive_item_artifact(statuses.get('video', 'pending'), statuses.get('tip_video', 'pending'),
                                             facts.get('tip_video'), facts.get('video'))
    derived['door_sign_video'] = _derive_item_artifact(
        statuses.get('door_sign_video', 'pending'), statuses.get('tip_video', 'pending'),
        facts.get('tip_video'), None, is_required=statuses.get('door_sign_video', 'pending') != 'pending')
    receipt_status = statuses.get('payment_receipt', 'pending')
    if receipt_status == 'completed':
        derived['payment_receipt'] = {'status': 'received', 'branch': '', 'tip_status': 'none',
                                      'tip_amount': None, 'source': 'feishu_receipt', 'received_at': now}
    elif receipt_status == 'in_progress':
        derived['payment_receipt'] = {'status': 'in_progress', 'branch': '', 'tip_status': 'none', 'tip_amount': None}
    elif receipt_status == 'blocked':
        derived['payment_receipt'] = {'status': 'blocked', 'branch': '', 'tip_status': 'none', 'tip_amount': None}
    else:
        derived['payment_receipt'] = {'status': 'pending', 'branch': '', 'tip_status': 'none', 'tip_amount': None}

    artifacts = {}
    for artifact_type in ARTIFACT_TYPES:
        row = {
            'artifact_type': artifact_type,
            'stage': ARTIFACT_STAGE[artifact_type],
            'status': 'pending', 'branch': '', 'branch_note': '', 'tip_amount': None,
            'tip_status': 'none', 'evidence': '', 'source': '', 'attachment_id': None,
            'file_name': '', 'received_at': '', 'verified': 0, 'verified_by': '', 'notes': '',
        }
        row.update({key: value for key, value in derived[artifact_type].items() if value is not None or key == 'tip_amount'})
        artifacts[artifact_type] = row

    for hint in hints:
        row = artifacts[hint['artifact_type']]
        for field in ARTIFACT_FIELDS:
            if field in hint:
                row[field] = hint[field]
        if row['status'] == 'received' and not row['received_at']:
            row['received_at'] = now
    return artifacts


def _progress_row_values(payload, overview, now):
    statuses = payload['statuses']
    facts = payload['facts']
    tip_bills = facts.get('tip_bills') or 0
    tip_video = facts.get('tip_video') or 0
    rental_value = facts.get('rental')
    return {
        'last_message_key': payload['message_key'],
        'case_id': payload['case_id'],
        'property_id': payload['property_id'],
        'account_id': payload['account_id'],
        'recipient': payload['recipient'],
        'current_stage': overview['current_stage'],
        'stage_status': overview['stage_status'],
        'overall_status': overview['overall_status'],
        'progress_percent': overview['progress_percent'],
        'next_item': overview['next_item'],
        'blocked_reason': overview['blocked_reason'],
        'handoff_reason': overview['handoff_reason'],
        'state_version': payload['turn_version'],
        'last_inbound_id': payload['last_inbound_id'],
        'quote_amount': facts.get('quote'),
        'quote_currency': facts.get('quote_currency') or '',
        'rental_value': None if rental_value is None else int(bool(rental_value)),
        'guarantee_type': facts.get('guarantee') or '',
        'tip_bills_amount': facts.get('tip_bills'),
        'tip_video_amount': facts.get('tip_video'),
        'tip_total': float(tip_bills) + float(tip_video),
        'payment_method': facts.get('payment') or '',
        'payment_receipt_id': facts.get('payment_receipt'),
        'last_turn_at': now,
        'updated_at': now,
        **{f'{item}_status': statuses[item] for item in ITEMS},
    }


def _insert_event(db, conversation_key, case_id, event_type, *, item='', artifact_type='',
                  old_status='', new_status='', old_value='', new_value='', old_branch='',
                  new_branch='', evidence='', actor='ai', turn_version=0, now=None):
    db.execute(
        """INSERT INTO rentflow_case_progress_events(
               conversation_key,case_id,event_type,item,artifact_type,old_status,new_status,
               old_value,new_value,old_branch,new_branch,evidence,actor,turn_version,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (conversation_key, case_id, event_type, item, artifact_type, old_status, new_status,
         old_value, new_value, old_branch, new_branch, evidence, actor, turn_version, now or _utc()),
    )


def _json_value(value):
    if value is None:
        return ''
    if isinstance(value, str):
        return value[:4000]
    return json.dumps(value, ensure_ascii=False)[:4000]


def apply_turn(db, payload):
    """Project one recognition turn into progress tables. Caller owns the transaction."""
    data = validate_turn_payload(payload)
    conversation_key = data['conversation_key']
    message_key = data['message_key']
    existing = db.execute('SELECT * FROM rentflow_case_progress WHERE conversation_key=?',
                          (conversation_key,)).fetchone()
    if existing:
        if existing['last_message_key'] == message_key:
            return get_progress(db, conversation_key=conversation_key)
        if data['turn_version'] <= existing['state_version']:
            raise ProgressConflict('turn_version 必须大于当前进度版本')

    now = _utc()
    overview = _compute_overview(data['statuses'], data['facts'], data)
    values = _progress_row_values(data, overview, now)
    if existing:
        assignments = ','.join(f'{column}=?' for column in values)
        db.execute(f'UPDATE rentflow_case_progress SET {assignments} WHERE conversation_key=?',
                   (*values.values(), conversation_key))
    else:
        columns = ('conversation_key', *values.keys(), 'created_at')
        placeholders = ','.join('?' for _ in columns)
        db.execute(f'INSERT INTO rentflow_case_progress({",".join(columns)}) VALUES({placeholders})',
                   (conversation_key, *values.values(), now))

    new_artifacts = derive_artifacts(data['statuses'], data['facts'], data['artifact_hints'])
    hint_types = {hint['artifact_type']: hint for hint in data['artifact_hints']}
    existing_artifacts = {
        row['artifact_type']: dict(row) for row in db.execute(
            'SELECT * FROM rentflow_case_artifacts WHERE conversation_key=?', (conversation_key,))
    }
    for artifact_type in ARTIFACT_TYPES:
        artifact = new_artifacts[artifact_type]
        previous = existing_artifacts.get(artifact_type)
        hint = hint_types.get(artifact_type, {})
        if previous:
            if previous['status'] == 'received' and 'status' not in hint:
                for field in ('status', 'received_at', 'source', 'attachment_id', 'file_name',
                              'verified', 'verified_by', 'notes'):
                    artifact[field] = previous[field]
            if previous['source'] == 'mail_intent_analysis' and 'source' not in hint:
                for field in ('source', 'notes'):
                    artifact[field] = previous[field]
                if previous['evidence']:
                    artifact['evidence'] = previous['evidence']
                if artifact['attachment_id'] is None:
                    artifact['attachment_id'] = previous['attachment_id']
                if not artifact['file_name']:
                    artifact['file_name'] = previous['file_name']
                if _ARTIFACT_STATUS_RANK.get(previous['status'], 0) > _ARTIFACT_STATUS_RANK.get(artifact['status'], 0):
                    artifact['status'] = previous['status']
            if previous['branch'] == 'county_backup' and 'branch' not in hint:
                artifact['branch'] = previous['branch']
                artifact['branch_note'] = previous['branch_note']
            if previous['tip_amount'] is not None and 'tip_amount' not in hint and artifact['tip_amount'] is None:
                artifact['tip_amount'] = previous['tip_amount']
        row_values = {
            'artifact_type': artifact_type,
            'case_id': data['case_id'], 'stage': ARTIFACT_STAGE[artifact_type],
            'status': artifact['status'], 'branch': artifact['branch'],
            'branch_note': artifact['branch_note'], 'tip_amount': artifact['tip_amount'],
            'tip_status': artifact['tip_status'], 'evidence': artifact['evidence'],
            'source': artifact['source'], 'attachment_id': artifact['attachment_id'],
            'file_name': artifact['file_name'], 'received_at': artifact['received_at'],
            'verified': artifact['verified'], 'verified_by': artifact['verified_by'],
            'notes': artifact['notes'], 'updated_at': now,
        }
        if previous:
            assignments = ','.join(f'{column}=?' for column in row_values)
            db.execute(f'UPDATE rentflow_case_artifacts SET {assignments} WHERE id=?',
                       (*row_values.values(), previous['id']))
            if previous['branch'] != artifact['branch']:
                _insert_event(db, conversation_key, data['case_id'], 'branch_changed',
                              artifact_type=artifact_type, old_status=previous['status'],
                              new_status=artifact['status'], old_branch=previous['branch'],
                              new_branch=artifact['branch'], evidence=artifact['evidence'],
                              turn_version=data['turn_version'], now=now)
        else:
            row_values_full = {'conversation_key': conversation_key, **row_values, 'created_at': now}
            columns = tuple(row_values_full.keys())
            placeholders = ','.join('?' for _ in columns)
            db.execute(f'INSERT INTO rentflow_case_artifacts({",".join(columns)}) VALUES({placeholders})',
                       tuple(row_values_full[column] for column in columns))

    updates = data['updates']
    actor = 'finance' if data['speaker'] == 'finance' else 'ai'
    if not updates:
        updates = [
            {'item': item, 'status': data['statuses'][item], 'value': data['facts'].get(item),
             'evidence': '', 'correction': False}
            for item in ITEMS
            if not existing or existing[f'{item}_status'] != data['statuses'][item]
        ]
    for update in updates:
        item = update['item']
        old_status = existing[f'{item}_status'] if existing else 'pending'
        old_value = _json_value(data['facts'].get(item) if existing else None)
        new_value = _json_value(update.get('value') if update.get('value') is not None
                                else data['facts'].get(item))
        event_type = 'status_changed' if old_status != update['status'] else 'update_recorded'
        _insert_event(db, conversation_key, data['case_id'], event_type, item=item,
                      artifact_type=item if item in ARTIFACT_TYPES else '',
                      old_status=old_status, new_status=update['status'],
                      old_value=old_value, new_value=new_value, evidence=update.get('evidence', ''),
                      actor=actor, turn_version=data['turn_version'], now=now)
    return get_progress(db, conversation_key=conversation_key)


def _artifact_dict(row):
    return {key: row[key] for key in (
        'id', 'conversation_key', 'case_id', 'artifact_type', 'stage', 'status', 'branch',
        'branch_note', 'tip_amount', 'tip_status', 'evidence', 'source', 'attachment_id',
        'file_name', 'received_at', 'verified', 'verified_by', 'notes', 'created_at', 'updated_at',
    )}


def _progress_dict(row):
    return {
        'conversation_key': row['conversation_key'],
        'case_id': row['case_id'],
        'property_id': row['property_id'],
        'account_id': row['account_id'],
        'recipient': row['recipient'],
        'current_stage': row['current_stage'],
        'stage_status': row['stage_status'],
        'overall_status': row['overall_status'],
        'progress_percent': row['progress_percent'],
        'next_item': row['next_item'],
        'blocked_reason': row['blocked_reason'],
        'handoff_reason': row['handoff_reason'],
        'state_version': row['state_version'],
        'last_inbound_id': row['last_inbound_id'],
        'last_turn_at': row['last_turn_at'],
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
        'statuses': {item: row[f'{item}_status'] for item in ITEMS},
        'facts': {
            'quote': row['quote_amount'],
            'quote_currency': row['quote_currency'],
            'rental': None if row['rental_value'] is None else bool(row['rental_value']),
            'guarantee': row['guarantee_type'],
            'tip_bills': row['tip_bills_amount'],
            'tip_video': row['tip_video_amount'],
            'payment': row['payment_method'],
            'payment_receipt': row['payment_receipt_id'],
        },
    }


def get_progress(db, conversation_key=None, case_id=None):
    """Return progress, stages and artifacts for one case, or None when missing."""
    if conversation_key:
        row = db.execute('SELECT * FROM rentflow_case_progress WHERE conversation_key=?',
                         (conversation_key,)).fetchone()
    elif case_id:
        row = db.execute('SELECT * FROM rentflow_case_progress WHERE case_id=? '
                         'ORDER BY updated_at DESC, conversation_key DESC LIMIT 1', (case_id,)).fetchone()
    else:
        raise ProgressError('需要 conversation_key 或 case_id')
    if not row:
        return None
    artifacts = [_artifact_dict(artifact) for artifact in db.execute(
        """SELECT * FROM rentflow_case_artifacts WHERE conversation_key=?
           ORDER BY CASE artifact_type
               WHEN 'utility_bill' THEN 1 WHEN 'internet_bill' THEN 2
               WHEN 'garbage_bill' THEN 3 WHEN 'video' THEN 4
               WHEN 'door_sign_video' THEN 5 WHEN 'payment_receipt' THEN 6 ELSE 7 END""",
        (row['conversation_key'],),
    )]
    statuses = {item: row[f'{item}_status'] for item in ITEMS}
    facts = {
        'rental': None if row['rental_value'] is None else bool(row['rental_value']),
        'payment': row['payment_method'],
    }
    stages = _stage_states(statuses, facts)
    return {
        'progress': _progress_dict(row),
        'stages': [{'stage': stage, 'label': label, 'status': stages[stage]} for stage, label in STAGES],
        'artifacts': artifacts,
    }


def update_artifact(db, payload):
    """Update one artifact row manually or from an external event. Caller owns the transaction."""
    if not isinstance(payload, dict):
        raise ProgressError('需要 JSON 对象')
    conversation_key = _text(payload.get('conversation_key'), 'conversation_key', 200, required=True).strip()
    artifact_type = payload.get('artifact_type')
    if artifact_type not in ARTIFACT_TYPES:
        raise ProgressError('artifact_type 非法')
    actor = payload.get('actor', 'manual')
    if actor not in ACTORS:
        raise ProgressError('actor 非法')
    if not db.execute('SELECT 1 FROM rentflow_case_progress WHERE conversation_key=?',
                      (conversation_key,)).fetchone():
        raise ProgressNotFound('进度记录不存在')
    previous = db.execute('SELECT * FROM rentflow_case_artifacts WHERE conversation_key=? AND artifact_type=?',
                          (conversation_key, artifact_type)).fetchone()
    if not previous:
        raise ProgressNotFound('产物记录不存在')
    fields = _validate_artifact_fields(payload)
    now = _utc()
    if fields.get('status') == 'received' and not fields.get('received_at') and not previous['received_at']:
        fields['received_at'] = now
    if not fields:
        return _artifact_dict(previous)
    fields['updated_at'] = now
    assignments = ','.join(f'{column}=?' for column in fields)
    db.execute(f'UPDATE rentflow_case_artifacts SET {assignments} WHERE id=?',
               (*fields.values(), previous['id']))
    _insert_event(
        db, conversation_key,
        previous['case_id'] or _text(payload.get('case_id'), 'case_id', 200).strip(),
        'manual_update',
        artifact_type=artifact_type,
        old_status=previous['status'], new_status=fields.get('status', previous['status']),
        old_branch=previous['branch'], new_branch=fields.get('branch', previous['branch']),
        evidence=fields.get('evidence', '') or fields.get('branch_note', ''),
        actor=actor, now=now,
    )
    updated = db.execute('SELECT * FROM rentflow_case_artifacts WHERE id=?', (previous['id'],)).fetchone()
    return _artifact_dict(updated)


def list_events(db, conversation_key, limit=100):
    conversation_key = _text(conversation_key, 'conversation_key', 200, required=True).strip()
    limit = _integer(limit, 'limit', 1, 500) or 100
    rows = db.execute(
        """SELECT * FROM (
               SELECT * FROM rentflow_case_progress_events
               WHERE conversation_key=? ORDER BY id DESC LIMIT ?
           ) ORDER BY id ASC""",
        (conversation_key, limit),
    ).fetchall()
    return [dict(row) for row in rows]
