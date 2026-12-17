"""D2TZ API adapter. No Discord state or credentials are stored here."""
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp

D2TZ_URL = "https://api.d2tz.info/public/tz"
D2TZ_POLL_SECONDS = 600  # periodic health check during an active window
D2TZ_ROTATION_GRACE_SECONDS = 60  # allow provider ingestion/sync after expiration
IMMUNITIES = {
    "ph": "⚔️ Physical", "m": "✨ Magic", "p": "☠️ Poison",
    "l": "⚡ Lightning", "f": "🔥 Fire", "c": "❄️ Cold",
}


def retry_after_seconds(value, default=600):
    """Respect Retry-After, whether seconds or an HTTP date."""
    if not value:
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value) -
                       datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return default
    return max(default, seconds) if math.isfinite(seconds) else default


def next_d2tz_poll_delay(end, now):
    """Check regularly, except during the provider's rotation grace period."""
    if now + D2TZ_POLL_SECONDS < end:
        return D2TZ_POLL_SECONDS
    # If the ordinary check would land at/past expiry, target expiry + 60s
    # instead. This can be earlier or slightly later than the 10-minute check.
    return max(1.0, end + D2TZ_ROTATION_GRACE_SECONDS - now)


def rotation_grace_remaining(end, now):
    """Honor the previously reported expiry even after a process restart."""
    if type(end) is int and end <= now < end + D2TZ_ROTATION_GRACE_SECONDS:
        return end + D2TZ_ROTATION_GRACE_SECONDS - now
    return 0.0


def normalize_d2tz(payload, now):
    """Accept both the documented array and the observed single-object shape.

    Ignore prior/future windows and select the newest valid active one.
    A window may last weeks: its start time alone is not a freshness signal.
    """
    if isinstance(payload, dict):
        return _normalize_window(payload, now)
    if isinstance(payload, list):
        active = []
        for entry in payload:
            try:
                active.append(_normalize_window(entry, now))
            except ValueError:
                continue
        if active:
            return max(active, key=lambda window: window["start"])
        raise ValueError("no currently active zone window")
    raise ValueError("response is not an object or array")


def _normalize_window(payload, now):
    if not isinstance(payload, dict):
        raise ValueError("response is not an object")
    start = payload.get("time")
    if type(start) is not int:
        raise ValueError("missing or invalid start timestamp")
    # The API documentation specifies a one-hour default when this field
    # is omitted; a supplied end time always takes precedence (e.g. 30m).
    end = payload.get("end_time", start + 3600)
    if type(end) is not int:
        raise ValueError("invalid end timestamp")
    if not 0 < start <= now <= end or end <= start:
        raise ValueError("zone window is not currently active")
    if end > 253402300799:  # upper bound for Python/Discord timestamp formatting
        raise ValueError("end timestamp is out of range")
    names = payload.get("zone_name")
    if not isinstance(names, list) or not names:
        raise ValueError("missing zone names")
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("invalid zone name")
    zones = list(dict.fromkeys(name.replace("_", " ").strip() for name in names))
    # Bound text to keep the resulting Discord embed within its limits.
    if len(" • ".join(zones)) > 2200:
        raise ValueError("zone names exceed supported display length")
    raw_immunities = payload.get("immunities")
    immunities = []
    if isinstance(raw_immunities, list):
        immunities = list(dict.fromkeys(
            IMMUNITIES[code] for code in raw_immunities
            if isinstance(code, str) and code in IMMUNITIES
        ))
    return {"start": start, "end": end, "zones": zones, "immunities": immunities}


def d2tz_description(tz):
    lines = ["**Now terrorized**"]
    lines.extend(f"• {name}" for name in tz["zones"])
    if tz["immunities"]:
        lines.extend(["", "**Reported immunities**", " · ".join(tz["immunities"])])
    lines.extend([
        "",
        f"**Ends:** <t:{tz['end']}:F> (<t:{tz['end']}:R>)",
        f"**Started:** <t:{tz['start']}:F>",
        "",
        "Data courtesy of [d2tz.info](https://www.d2tz.info/)",
    ])
    return "\n".join(lines)


async def fetch_d2tz(token):
    """Return (normalized window, safe error description, retry delay)."""
    if not token:
        return None, "D2TZ_API_TOKEN not configured", 1800
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(D2TZ_URL, headers={
                "Authorization": token,
                "Accept": "application/json",
            }, allow_redirects=False) as response:
                if response.status != 200:
                    delay = 1800 if response.status in (401, 403) else 120
                    if response.status == 429:
                        delay = retry_after_seconds(response.headers.get("Retry-After"))
                    elif response.headers.get("Retry-After"):
                        delay = retry_after_seconds(response.headers.get("Retry-After"), delay)
                    return None, f"HTTP {response.status}", delay
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, TypeError):
                    return None, "invalid JSON", 120
                try:
                    tz = normalize_d2tz(payload, datetime.now(timezone.utc).timestamp())
                except ValueError as exc:
                    # The validator uses fixed messages, never raw response data.
                    return None, str(exc), 120
                return tz, None, D2TZ_POLL_SECONDS
    except (aiohttp.ClientError, TimeoutError) as exc:
        return None, f"request failed ({type(exc).__name__})", 120
