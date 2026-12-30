"""Estimate a contact's time zone from the listing address and decide working hours."""

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# 地址识别：国家/地区 → 时区（再按州/省细分美国、加拿大、澳洲）
_COUNTRY_ZONES = {
    "united states": ("America/New_York",),
    "usa": ("America/New_York",),
    "美国": ("America/New_York",),
    "united states of america": ("America/New_York",),
    "canada": ("America/Toronto",),
    "加拿大": ("America/Toronto",),
    "united kingdom": ("Europe/London",),
    "uk": ("Europe/London",),
    "england": ("Europe/London",),
    "英国": ("Europe/London",),
    "australia": ("Australia/Sydney",),
    "澳大利亚": ("Australia/Sydney",),
    "new zealand": ("Pacific/Auckland",),
    "新西兰": ("Pacific/Auckland",),
    "china": ("Asia/Shanghai",),
    "中国": ("Asia/Shanghai",),
    "hong kong": ("Asia/Hong_Kong",),
    "香港": ("Asia/Hong_Kong",),
    "singapore": ("Asia/Singapore",),
    "新加坡": ("Asia/Singapore",),
    "japan": ("Asia/Tokyo",),
    "日本": ("Asia/Tokyo",),
    "germany": ("Europe/Berlin",),
    "德国": ("Europe/Berlin",),
    "france": ("Europe/Paris",),
    "法国": ("Europe/Paris",),
    "netherlands": ("Europe/Amsterdam",),
    "spain": ("Europe/Madrid",),
    "italy": ("Europe/Rome",),
    "mexico": ("America/Mexico_City",),
    "brazil": ("America/Sao_Paulo",),
    "india": ("Asia/Kolkata",),
    "south korea": ("Asia/Seoul",),
    "korea": ("Asia/Seoul",),
    "taiwan": ("Asia/Taipei",),
    "malaysia": ("Asia/Kuala_Lumpur",),
    "thailand": ("Asia/Bangkok",),
    "vietnam": ("Asia/Ho_Chi_Minh",),
    "philippines": ("Asia/Manila",),
    "indonesia": ("Asia/Jakarta",),
    "united arab emirates": ("Asia/Dubai",),
    "uae": ("Asia/Dubai",),
    "saudi arabia": ("Asia/Riyadh",),
    "south africa": ("Africa/Johannesburg",),
    "switzerland": ("Europe/Zurich",),
    "sweden": ("Europe/Stockholm",),
    "norway": ("Europe/Oslo",),
    "denmark": ("Europe/Copenhagen",),
    "poland": ("Europe/Warsaw",),
    "ireland": ("Europe/Dublin",),
}

# 美国州 → 时区（一个州跨多时区时给多个候选，无法唯一确定）
_US_STATE_ZONES = {
    "AL": ("America/Chicago",), "AK": ("America/Anchorage",), "AZ": ("America/Phoenix",),
    "AR": ("America/Chicago",), "CA": ("America/Los_Angeles",), "CO": ("America/Denver",),
    "CT": ("America/New_York",), "DE": ("America/New_York",), "DC": ("America/New_York",),
    "FL": ("America/New_York", "America/Chicago"), "GA": ("America/New_York",),
    "HI": ("Pacific/Honolulu",), "ID": ("America/Denver", "America/Los_Angeles"),
    "IL": ("America/Chicago",), "IN": ("America/Indiana/Indianapolis", "America/Chicago"),
    "IA": ("America/Chicago",), "KS": ("America/Chicago", "America/Denver"),
    "KY": ("America/New_York", "America/Chicago"), "LA": ("America/Chicago",),
    "ME": ("America/New_York",), "MD": ("America/New_York",), "MA": ("America/New_York",),
    "MI": ("America/Detroit",), "MN": ("America/Chicago",), "MS": ("America/Chicago",),
    "MO": ("America/Chicago",), "MT": ("America/Denver",), "NE": ("America/Chicago", "America/Denver"),
    "NV": ("America/Los_Angeles",), "NH": ("America/New_York",), "NJ": ("America/New_York",),
    "NM": ("America/Denver",), "NY": ("America/New_York",), "NC": ("America/New_York",),
    "ND": ("America/Chicago", "America/Denver"), "OH": ("America/New_York",),
    "OK": ("America/Chicago",), "OR": ("America/Los_Angeles",), "PA": ("America/New_York",),
    "RI": ("America/New_York",), "SC": ("America/New_York",), "SD": ("America/Chicago", "America/Denver"),
    "TN": ("America/Chicago", "America/New_York"), "TX": ("America/Chicago", "America/Denver"),
    "UT": ("America/Denver",), "VT": ("America/New_York",), "VA": ("America/New_York",),
    "WA": ("America/Los_Angeles",), "WV": ("America/New_York",), "WI": ("America/Chicago",),
    "WY": ("America/Denver",),
}

# 城市/信区等明显的时区线索（拉丁字母城市，覆盖常见美国城市；其它国家走国家名）
_CITY_ZONES = {
    "new york": ("America/New_York",), "boston": ("America/New_York",),
    "washington": ("America/New_York",), "philadelphia": ("America/New_York",),
    "atlanta": ("America/New_York",), "miami": ("America/New_York",),
    "chicago": ("America/Chicago",), "dallas": ("America/Chicago",),
    "houston": ("America/Chicago",), "denver": ("America/Denver",),
    "phoenix": ("America/Phoenix",), "los angeles": ("America/Los_Angeles",),
    "san francisco": ("America/Los_Angeles",), "seattle": ("America/Los_Angeles",),
    "las vegas": ("America/Los_Angeles",), "san diego": ("America/Los_Angeles",),
    "portland": ("America/Los_Angeles",), "toronto": ("America/Toronto",),
    "vancouver": ("America/Vancouver",), "montreal": ("America/Toronto",),
    "mexico city": ("America/Mexico_City",), "london": ("Europe/London",),
    "paris": ("Europe/Paris",), "berlin": ("Europe/Berlin",), "madrid": ("Europe/Madrid",),
    "tokyo": ("Asia/Tokyo",), "seoul": ("Asia/Seoul",), "singapore": ("Asia/Singapore",),
    "hong kong": ("Asia/Hong_Kong",), "shanghai": ("Asia/Shanghai",),
    "beijing": ("Asia/Shanghai",), "sydney": ("Australia/Sydney",),
    "melbourne": ("Australia/Melbourne",), "auckland": ("Pacific/Auckland",),
    "dubai": ("Asia/Dubai",), "mumbai": ("Asia/Kolkata",), "delhi": ("Asia/Kolkata",),
    "bangalore": ("Asia/Kolkata",), "bangkok": ("Asia/Bangkok",),
}

_CA_POSTAL_RE = re.compile(r"\b([A-Z])\d[A-Z]\s*\d[A-Z]\d\b", re.I)
_US_STATE_ZIP_RE = re.compile(r"\b([A-Z]{2})\s+\d{5}(?:-\d{4})?\b", re.I)
_US_STATE_SUFFIX_RE = re.compile(r",\s*([A-Z]{2})\s*$", re.I)
_MULTI_ZONE_COUNTRIES = {
    "united states", "united states of america", "usa", "美国", "canada", "加拿大",
    "australia", "澳大利亚", "mexico", "brazil", "indonesia",
}
_US_NAMES = {"united states", "united states of america", "usa", "美国"}
_CANADIAN_REGIONS = {
    "A": "America/St_Johns", "B": "America/Halifax", "C": "America/Halifax",
    "E": "America/Moncton", "K": "America/Toronto", "L": "America/Toronto",
    "M": "America/Toronto", "N": "America/Toronto", "S": "America/Regina",
    "T": "America/Edmonton", "V": "America/Vancouver", "Y": "America/Whitehorse",
}


def _address_zones(address):
    """Prefer state, postal region or city over a multi-zone country's default."""
    text = " ".join(str(address or "").casefold().split()).rstrip(",.")
    country = next((
        name for name in sorted(_COUNTRY_ZONES, key=len, reverse=True)
        if re.search(r"(?<!\w)" + re.escape(name) + r"$", text)
    ), None)
    address_body = text[:-len(country)].rstrip(", ") if country else text
    city_zone = next((
        _CITY_ZONES[city] for city in sorted(_CITY_ZONES, key=len, reverse=True)
        if re.search(r"(?<!\w)" + re.escape(city) + r"(?!\w)", address_body)
    ), ())
    if not country or country in _US_NAMES:
        state = _US_STATE_ZIP_RE.search(address_body) or _US_STATE_SUFFIX_RE.search(address_body)
        if state:
            state_zones = _US_STATE_ZONES.get(state[1].upper(), ())
            if len(state_zones) > 1 and city_zone and city_zone[0] in state_zones:
                return city_zone
            if state_zones:
                return state_zones
    if not country or country in ("canada", "加拿大"):
        postal = _CA_POSTAL_RE.search(address_body)
        if postal and (zone := _CANADIAN_REGIONS.get(postal[1].upper())):
            return (zone,)
    if country and country not in _MULTI_ZONE_COUNTRIES:
        return _COUNTRY_ZONES[country]
    return city_zone


@lru_cache(maxsize=4096)
def _zones_for_address(address):
    return _address_zones(address)


def estimate_contact_timezone(record):
    """Return one estimated zone, multiple candidates, or an unknown result."""
    configured=str(record.get('timezone') or '').strip()
    if configured:
        try:
            ZoneInfo(configured)
        except (ValueError,ZoneInfoNotFoundError):
            return {'status':'unknown','timezone':None,'candidates':[],'source':'invalid_contact_setting'}
        return {'status':'configured','timezone':configured,'candidates':[configured],'source':'contact'}
    address = str(record.get("address") or "").strip()
    candidates = _zones_for_address(address) if address else ()
    if len(candidates) == 1:
        status = "estimated"
    elif candidates:
        status = "ambiguous"
    else:
        status = "unknown"
    return {"status": status, "timezone": candidates[0] if status == "estimated" else None,
            "candidates": list(candidates), "source": "address"}


def timezone_preview(estimate):
    """Explain the estimate on the campaign review screen."""
    if estimate['status']=='configured':
        return '联系人时区：'+estimate['timezone']
    if estimate["status"] == "estimated":
        return f"地址时区估计：{estimate['timezone']}"
    if estimate["status"] == "ambiguous":
        return "地址时区有多个候选：" + "、".join(estimate["candidates"])
    return "地址时区未识别"


def fixed_california_hours(config):
    """The live bounded deployment has no operator time-window bypass."""
    return bool(config.get('RENTAL_LAUNCH_REQUIRED')) and not config.get('MAIL_TEST_MODE',False)


def working_hours_config(config):
    """Read the working-hour window from app config (local wall-clock time)."""
    if fixed_california_hours(config):return 8,18
    start = config.get("MAIL_WORK_START_HOUR", 8)
    end = config.get("MAIL_WORK_END_HOUR", 18)
    try:
        start = int(start)
        end = int(end)
    except (TypeError, ValueError):
        start, end = 8, 18
    start = max(0, min(23, start))
    end = max(0, min(24, end))
    return start, end


def is_within_working_hours(zone_name, moment=None, start_hour=8, end_hour=18, *, weekdays_only=False):
    """True when the local time in the given zone is inside the working window."""
    if not zone_name or end_hour <= start_hour:
        return not weekdays_only
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError, TypeError):
        return not weekdays_only
    local = (moment or datetime.now(timezone.utc)).astimezone(zone)
    return (not weekdays_only or local.weekday() < 5) and start_hour <= local.hour < end_hour


def next_working_window(zone_name, moment=None, start_hour=8, end_hour=18, *, weekdays_only=False):
    """Return the UTC datetime of the next working window start in the zone."""
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError, TypeError):
        return moment or datetime.now(timezone.utc)
    local = (moment or datetime.now(timezone.utc)).astimezone(zone)
    if end_hour <= start_hour or (
        (not weekdays_only or local.weekday() < 5) and start_hour <= local.hour < end_hour
    ):
        return local.astimezone(timezone.utc)
    start = local.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    if local.hour >= end_hour:
        start = start + timedelta(days=1)
    while weekdays_only and start.weekday() >= 5:
        start += timedelta(days=1)
    return start.astimezone(timezone.utc)
