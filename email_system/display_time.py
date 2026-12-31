"""Display-only conversion of stored UTC timestamps to California wall time."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

CALIFORNIA_ZONE = ZoneInfo('America/Los_Angeles')


def california_time(value):
    """Convert a stored UTC 'YYYY-MM-DD HH:MM:SS' value to America/Los_Angeles.

    The IANA zone database applies PST (UTC-8) and PDT (UTC-7) automatically,
    including daylight-saving transitions. Non-UTC text is returned unchanged.
    """
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        moment = datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
    except ValueError:
        return text
    return moment.astimezone(CALIFORNIA_ZONE).strftime('%Y-%m-%d %H:%M:%S')
