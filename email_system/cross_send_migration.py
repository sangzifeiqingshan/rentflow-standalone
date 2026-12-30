"""Idempotent data migration for the 10-distinct-sender cross-send policy."""

import json

DEFAULT_TOTAL = 55910
DEFAULT_PER_ACCOUNT = 55910
DEFAULT_ENDS_AT = '2027-06-30 02:00:00'


def migrate(db, total=DEFAULT_TOTAL, per_account=DEFAULT_PER_ACCOUNT, ends_at=DEFAULT_ENDS_AT,
            campaign_id=None, apply=True):
    """Raise the current campaign caps/end time without touching queued jobs or sending mail."""
    from .launch_campaign import current, extend, summary
    if campaign_id is None:
        campaign = current(db)
    else:
        row = db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?', (campaign_id,)).fetchone()
        campaign = dict(row) if row else None
    if not campaign:
        raise ValueError('未找到首轮活动')
    campaign = dict(campaign)
    if campaign['status'] == 'expired':
        raise ValueError('活动已结束，不能直接延长')
    if campaign['status'] == 'paused':
        raise ValueError('活动处于暂停状态，请先核对暂停原因')
    before = {key: campaign[key] for key in ('max_openings', 'max_per_account', 'ends_at', 'status')}
    planned = {**before, 'max_openings': int(total), 'max_per_account': int(per_account), 'ends_at': str(ends_at)}
    changed = any(before[key] != planned[key] for key in ('max_openings', 'max_per_account', 'ends_at'))
    result = {'campaign_id': campaign['id'], 'before': before, 'after': planned,
              'changed': changed, 'applied': bool(apply)}
    if apply:
        updated = extend(db, campaign['id'], total=total, per_account=per_account, ends_at=ends_at)
        if changed:
            db.execute("INSERT INTO rental_events(kind,actor,payload_json) VALUES('launch_cross_send_migration','system',?)",
                       (json.dumps({'before': before, 'after': {key: updated[key] for key in before}},
                                   ensure_ascii=False),))
        result.update(
            summary=summary(db),
            openings=db.execute('SELECT COUNT(*) n FROM rental_launch_openings WHERE campaign_id=?',
                                (campaign['id'],)).fetchone()['n'],
            suppressions=db.execute('SELECT COUNT(*) n FROM rental_suppressions').fetchone()['n'],
            sender_identities=db.execute("SELECT COUNT(*) n FROM outreach_deliveries WHERE sender_identity<>''").fetchone()['n'],
            empty_sender_identities=db.execute("SELECT COUNT(*) n FROM outreach_deliveries WHERE sender_identity=''").fetchone()['n'],
        )
    return result
