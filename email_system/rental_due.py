"""Resolve explicit promise dates/times without guessing ambiguous local instants."""
import re
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError


def parse_due(evidence,zone,now=None):
    if re.search(r'\b(?:CST|IST|BST)\b',evidence,re.I):return None
    absolute=re.search(r'\b20\d\d-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})\b',evidence)
    if absolute:
        try:return datetime.fromisoformat(absolute[0].replace('Z','+00:00')).astimezone(timezone.utc)
        except ValueError:return None
    try:tz=ZoneInfo(zone) if zone else None
    except (ValueError,ZoneInfoNotFoundError):tz=None
    for label,name in [('ET','America/New_York'),('PT','America/Los_Angeles'),('CT','America/Chicago'),('MT','America/Denver')]:
        if re.search(r'\b'+label+r'\b',evidence):tz=ZoneInfo(name)
    if re.search(r'\b(?:UTC|GMT)\b',evidence):tz=timezone.utc
    for label,offset in [('EST',-5),('EDT',-4),('PST',-8),('PDT',-7),('MST',-7),('MDT',-6)]:
        if re.search(r'\b'+label+r'\b',evidence):tz=timezone(timedelta(hours=offset))
    if tz is None:return None
    local=(now or datetime.now(timezone.utc)).astimezone(tz)
    date=re.search(r'\b(20\d\d)-(\d{1,2})-(\d{1,2})',evidence)
    if date:
        try:day=datetime(*map(int,date.groups()))
        except ValueError:return None
    elif re.search(r'\btomorrow\b|明天',evidence,re.I):day=(local+timedelta(days=1)).replace(tzinfo=None)
    else:
        days={'monday':0,'tuesday':1,'wednesday':2,'thursday':3,'friday':4,'saturday':5,'sunday':6}
        target=next((day for name,day in days.items() if re.search(r'\b'+name+r'\b',evidence,re.I)),None)
        if target is None:return None
        delta=(target-local.weekday())%7 or 7
        day=(local+timedelta(days=delta)).replace(tzinfo=None)
    clock=re.search(r'(?<!\d)(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\b',evidence,re.I)
    if clock:
        hour,minute=int(clock[1]),int(clock[2] or 0)
        if not 1<=hour<=12 or minute>59:return None
        hour=hour%12+(12 if clock[3].lower().startswith('p') else 0)
    else:
        clock=re.search(r'(?:T|\bat\s+|\s)(\d{1,2}):(\d{2})(?!\d)',evidence,re.I)
        hour,minute=(int(clock[1]),int(clock[2])) if clock else (17,0)
        if hour>23 or minute>59:return None
        if not clock and re.search(r'\bat\s+\d|\d\s*(?:点|时)|between|morning|afternoon|evening|上午|下午',evidence,re.I):return None
    naive=day.replace(hour=hour,minute=minute,second=0,microsecond=0)
    instants={naive.replace(tzinfo=tz,fold=fold).astimezone(timezone.utc) for fold in (0,1)
              if naive.replace(tzinfo=tz,fold=fold).astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)==naive}
    return next(iter(instants)) if len(instants)==1 else None
