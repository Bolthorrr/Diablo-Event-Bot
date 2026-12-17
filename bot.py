import asyncio
import json
import logging
import logging.handlers
import os
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord.ext import tasks

from config import (
    DISCORD_TOKEN,
    INTEGRATION_CHANNEL_ID,
    TRACKER_CHANNEL_ID,
    ALERT_CHANNEL_ID,
    STATE_FILE_PATH,
    D2TZ_API_TOKEN,
)
from storage import load_state, save_state
from tz_provider import (
    d2tz_description, fetch_d2tz, next_d2tz_poll_delay,
    retry_after_seconds, rotation_grace_remaining,
)

# ---------------------------
# LOGGING
# ---------------------------
logger = logging.getLogger("diablo_bot")
logger.setLevel(logging.INFO)

console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(console_handler)

_log_dir = os.path.dirname(STATE_FILE_PATH) or "."
os.makedirs(_log_dir, exist_ok=True)
file_handler = logging.handlers.RotatingFileHandler(
    os.path.join(_log_dir, "bot.log"), maxBytes=1_000_000, backupCount=3
)
file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(file_handler)

# ---------------------------
# DISCORD SETUP
# ---------------------------
intents = discord.Intents.default()
intents.message_content = True

bot = discord.Client(intents=intents)

state = load_state(STATE_FILE_PATH)
_send_locks = {"d2r": asyncio.Lock(), "d4": asyncio.Lock()}
_d2r_dirty = False

D2R_SLOT_ORDER = ["dclone", "terror_zone"]
D4_SLOT_ORDER = ["world_boss", "helltide", "legion_event"]

GROUP_HEADERS = {
    "d2r": "**Diablo II Resurrected Events**",
    "d4": "**Diablo IV Events**",
}

SLOT_LABELS = {
    "terror_zone": "Terror Zone",
    "dclone": "Diablo Clone",
    "helltide": "Helltide",
    "legion_event": "Legion Event",
    "world_boss": "World Boss",
}

# ---------------------------
# D2RUNEWIZARD API (D2R Terror Zone + Diablo Clone)
# ---------------------------
# No token needed - just three identifying headers. Fair-use rules from
# https://d2runewizard.com/integration :
#   - always show a disclaimer linking back to the response's providedBy URL
#     (done in the embed descriptions below)
#   - don't poll faster than the endpoint's cache TTL
#   - don't redistribute the data beyond this app
TZ_URL = "https://d2runewizard.com/api/trackers/terror-zone"
DCLONE_URL = "https://d2runewizard.com/api/trackers/diablo-clone"
TZ_PROVIDED_BY = "https://d2runewizard.com/terror-zone-tracker"
DCLONE_PROVIDED_BY = "https://d2runewizard.com/diablo-clone-tracker"
D2R_REPO_URL = "https://github.com/Bolthorrr/Diablo-Event-Bot"
DCLONE_POLL_SECONDS = 60  # documented cache TTL for the DClone endpoint

# The contact email is read from the environment instead of being hardcoded,
# since this repo is public. Set it with:
#   flyctl secrets set D2R_CONTACT=you@example.com
D2R_CONTACT = os.environ.get("D2R_CONTACT", "")


def d2r_headers() -> dict:
    return {
        "D2R-Contact": D2R_CONTACT,
        "D2R-Platform": "Discord",
        "D2R-Repo": D2R_REPO_URL,
    }


# How many recent messages to scan on startup to backfill anything missed
# while the bot was offline (deploys, crashes, restarts).
HISTORY_SCAN_LIMIT = 200

# If a slot hasn't updated within this long, something upstream is likely
# broken - alert instead of waiting for someone to notice by eye.
#
# D4 events are sourced from Discord's "Follow Channel" crossposting
# Helltides.com's alert channels into #event-integration (see identify_slot).
#
# Terror Zone polls D2TZ first, with D2Runewizard as fallback. "Last updated"
# means the most recent usable response (a long active window stays healthy).
# Diablo Clone retains its existing source-reported freshness policy.
STALE_THRESHOLDS = {
    "d4": {
        "helltide": timedelta(hours=3),
        "legion_event": timedelta(hours=1, minutes=30),
        "world_boss": timedelta(hours=10),
    },
    "d2r": {
        "terror_zone": timedelta(hours=3),
        "dclone": timedelta(days=7),
    },
}
STALENESS_CHECK_INTERVAL_MINUTES = 30

# Once an episode has been alerted, re-send a reminder every this-often while
# it's STILL stale, instead of going silent forever after the first alert.
STALE_REMINDER_INTERVAL = timedelta(days=1)


def embed_to_stored_dict(embed: discord.Embed) -> dict:
    """
    Converts an embed to a dict for storage, stripping the 'url' field.
    Discord's client silently merges embeds in one message that share an
    identical url into a single visual "gallery," dropping the others'
    visible content. Stripping url avoids that merge; titles just stop being
    clickable links, which is a fine tradeoff.
    """
    data = embed.to_dict()
    data.pop("url", None)
    return data


def identify_slot(embed: discord.Embed, author_name: str):
    """
    Maps an incoming #event-integration message to (group, slot).

    Only D4 events arrive this way now. Helltides.com's alert embeds always
    have a title (e.g. "Helltide Active", "Legion Starting Soon", "World Boss
    Spawning Soon") and the title text stays stable across whatever state the
    event is in, so a simple substring check is robust to wording changes.

    D2R Terror Zone / Diablo Clone are no longer read from followed channels
    - they're polled straight from the d2runewizard API (see poll_* below),
    so any leftover D2R follows in #event-integration are simply ignored.
    """
    title = (embed.title or "").lower()

    if "helltide" in title:
        return "d4", "helltide"
    if "legion" in title:
        return "d4", "legion_event"
    if "world boss" in title:
        return "d4", "world_boss"
    return None, None


async def catch_up_on_missed_events(integration_channel: discord.TextChannel) -> None:
    """
    Scans recent message history in the integration channel and backfills
    any D4 slot that's missing from state. Handles the case where a message
    arrived while the bot was offline (deploy, crash, restart) and would
    otherwise be permanently missed, since Discord doesn't replay gateway
    events for time the bot was disconnected. (D2R doesn't need this - the
    API pollers fetch fresh data immediately on startup.)
    """
    found = set()
    all_slots = {("d4", s) for s in D4_SLOT_ORDER}

    async for message in integration_channel.history(limit=HISTORY_SCAN_LIMIT):
        if not message.embeds:
            continue
        embed = message.embeds[0]
        author_name = message.author.name if message.author else ""
        group, slot = identify_slot(embed, author_name)
        if not group or (group, slot) in found:
            continue  # history is newest-first, so first match per slot is the latest

        state[f"{group}_embeds"][slot] = embed_to_stored_dict(embed)
        state[f"{group}_last_updated"][slot] = datetime.now(timezone.utc).isoformat()
        found.add((group, slot))
        logger.info("Catch-up: backfilled %s / %s from channel history", group, slot)

        if found == all_slots:
            break

    save_state(STATE_FILE_PATH, state)


async def rebuild_and_send(channel: discord.TextChannel, group: str) -> bool:
    # API polls can overlap. Serialize edits and rebuild from the latest
    # state only after taking the lock, so an older snapshot can't win.
    async with _send_locks[group]:
        return await _rebuild_and_send(channel, group)


async def _rebuild_and_send(channel: discord.TextChannel, group: str) -> bool:
    """
    Rebuilds the full embed list (plus header text) for a group from stored
    state and either edits the existing standing message or creates a new
    one if it's missing. Slots with no data yet get a placeholder embed
    instead of being omitted, so the message always shows the full expected
    layout.
    """
    slot_order = D2R_SLOT_ORDER if group == "d2r" else D4_SLOT_ORDER
    embeds_dict = state[f"{group}_embeds"]

    embeds = []
    for slot in slot_order:
        data = embeds_dict.get(slot)
        placeholder = discord.Embed(
            title=SLOT_LABELS[slot],
            description="_Waiting for the next update..._",
            color=discord.Color.dark_grey(),
        )

        # Everything - reconstruction AND the truthiness check right after it -
        # is inside this try/except. discord.Embed defines __len__, which
        # Python uses for truthiness when __bool__ isn't defined, so a plain
        # "if rebuilt:" check can itself raise for certain embed shapes.
        # This guarantees one embed (real or placeholder) always gets appended
        # per slot, no matter what.
        try:
            if data:
                rebuilt = discord.Embed.from_dict(data)
                embeds.append(rebuilt if len(rebuilt) > 0 else placeholder)
            else:
                embeds.append(placeholder)
        except Exception:
            logger.exception(
                "Failed to build embed for %s / %s | raw data: %r",
                group, slot, data,
            )
            embeds.append(placeholder)

    header = GROUP_HEADERS[group]

    logger.info(
        "About to send %s message with %d embeds: %s",
        group, len(embeds), [e.title for e in embeds],
    )

    message_id = state.get(f"{group}_message_id")
    message = None

    if message_id:
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            logger.warning("Standing message for %s missing (deleted?) - will recreate.", group)
        except discord.Forbidden:
            logger.error("Missing permission to fetch standing message for %s.", group)
            return False
        except discord.HTTPException as exc:
            logger.error("Discord API error fetching standing message for %s: %s", group, exc)
            return False

    try:
        if message:
            await message.edit(content=header, embeds=embeds)
        else:
            message = await channel.send(content=header, embeds=embeds)
            state[f"{group}_message_id"] = message.id
            save_state(STATE_FILE_PATH, state)
    except discord.Forbidden:
        logger.error("Missing permission to send/edit standing message for %s.", group)
        return False
    except discord.HTTPException as exc:
        logger.error("Discord API error sending/editing standing message for %s: %s", group, exc)
        return False
    return True


# ---------------------------
# D2R API POLLERS
# ---------------------------
async def fetch_d2r_json(url: str):
    """
    GETs a d2runewizard endpoint with the required headers. Returns
    (payload, retry_delay_seconds). payload is None on any failure, and
    retry_delay_seconds is how long to wait before trying again.
    """
    if not D2R_CONTACT:
        if url == TZ_URL:
            state["tz_errors"]["D2Runewizard"] = "D2R_CONTACT not configured"
        logger.error("D2R_CONTACT env var is not set - d2runewizard requires it. Skipping poll of %s.", url)
        return None, 600

    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(headers=d2r_headers(), timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    body = (await resp.text())[:300]
                    logger.error("d2runewizard %s returned HTTP %s: %s", url, resp.status, body)
                    if url == TZ_URL:
                        state["tz_errors"]["D2Runewizard"] = f"HTTP {resp.status}"
                    if resp.status == 429:
                        return None, retry_after_seconds(resp.headers.get("Retry-After"))
                    # A 401 (bad/missing headers) is cached for 600s upstream.
                    return None, 600 if resp.status == 401 else 120
                body = await resp.text()
                if not body.strip():
                    if url == TZ_URL:
                        state["tz_errors"]["D2Runewizard"] = "empty response"
                    # Seen on the Terror Zone endpoint: HTTP 200 with a
                    # zero-length body. Treat it as an upstream outage and
                    # back off - never fall through with no retry delay.
                    logger.warning(
                        "d2runewizard %s returned HTTP 200 with an EMPTY body "
                        "(upstream issue) - retrying in 120s.", url,
                    )
                    return None, 120
                return json.loads(body), None
    except Exception as exc:
        if url == TZ_URL:
            state["tz_errors"]["D2Runewizard"] = f"request failed ({type(exc).__name__})"
        logger.exception("Failed to fetch %s", url)
        return None, 120


async def apply_d2r_update(slot: str, embed: discord.Embed, last_ts) -> None:
    """
    Stores a freshly built D2R embed + the API's own last-update time, and
    re-renders the standing message only if the embed content changed.
    """
    global _d2r_dirty
    new_data = embed_to_stored_dict(embed)
    changed = state["d2r_embeds"].get(slot) != new_data
    state["d2r_embeds"][slot] = new_data

    if last_ts:
        state["d2r_last_updated"][slot] = datetime.fromtimestamp(last_ts, tz=timezone.utc).isoformat()
    elif not state["d2r_last_updated"].get(slot):
        state["d2r_last_updated"][slot] = datetime.now(timezone.utc).isoformat()

    save_state(STATE_FILE_PATH, state)

    if changed or _d2r_dirty:
        tracker_channel = bot.get_channel(TRACKER_CHANNEL_ID)
        if tracker_channel is None:
            _d2r_dirty = True
            logger.error("Tracker channel %s not found - check TRACKER_CHANNEL_ID and bot permissions.", TRACKER_CHANNEL_ID)
            return
        _d2r_dirty = not await rebuild_and_send(tracker_channel, "d2r")
        if not _d2r_dirty:
            logger.info("D2R %s updated and message re-rendered.", slot)


def act_label(act: str) -> str:
    act = act or ""
    return f"Act {act[3:]}" if act.lower().startswith("act") else act


def build_terror_zone_embed(tz: dict) -> discord.Embed:
    # New response format shown in the Fly logs
    current = tz.get("currentTerrorZone") or {}
    next_zone = tz.get("nextTerrorZone") or {}

    zone = (
        current.get("zone")
        or tz.get("current")
        or (tz.get("highestProbabilityZone") or {}).get("zone")
    )
    next_name = next_zone.get("zone") or tz.get("next")

    lines = [f"**{zone}**"] if zone else ["_Current Terror Zone unavailable._"]

    if next_name:
        lines.append(f"Next: **{next_name}**")

    # Keep the report details when the older response format provides them.
    best = tz.get("highestProbabilityZone") or {}
    amount = best.get("amount") or 0
    probability = best.get("probability")
    if amount:
        details = [f"{amount} report{'s' if amount != 1 else ''}"]
        if isinstance(probability, (int, float)):
            pct = probability * 100 if probability <= 1 else probability
            details.append(f"{pct:.0f}% confidence")
        lines.append(" · ".join(details))

    last_ts = (tz.get("lastUpdate") or {}).get("seconds")
    if last_ts:
        lines.append(f"Last reported <t:{int(last_ts)}:R>")
    else:
        lines.append("_Source report time unavailable._")

    link = f"[d2runewizard.com]({tz.get('providedBy') or TZ_PROVIDED_BY})"
    lines.append(f"Data: {link}")

    return discord.Embed(
        title="Terror Zone",
        description="\n".join(lines),
        color=discord.Color.dark_red(),
    )


def next_tz_poll_delay(tz: dict) -> float:
    # Respect the fallback provider's report-dependent cache TTL.
    amount = (tz.get("highestProbabilityZone") or {}).get("amount") or 0
    return max(120.0, float(amount * 60) if amount > 3 else 120.0)


def validate_rune_tz(payload, now):
    """Reject known-stale reports and malformed fallback responses."""
    if not isinstance(payload, dict):
        raise ValueError("invalid response")
    tz = payload.get("terrorZone") or payload
    if not isinstance(tz, dict):
        raise ValueError("invalid zone")
    current = tz.get("currentTerrorZone") or {}
    best = tz.get("highestProbabilityZone") or {}
    zone = current.get("zone") or tz.get("current") or best.get("zone")
    if not isinstance(zone, str) or not zone.strip():
        raise ValueError("missing current zone")
    report = (tz.get("lastUpdate") or {}).get("seconds")
    if report is not None:
        if type(report) not in (int, float) or not 0 < report <= now:
            raise ValueError("invalid report time")
        if now - report > STALE_THRESHOLDS["d2r"]["terror_zone"].total_seconds():
            raise ValueError("source report is stale")
    return tz


async def record_tz_provider(provider, embed, valid_until=None):
    """Record successful validation, even if a long event is unchanged."""
    state["tz_provider"] = provider
    state["tz_valid_until"] = valid_until
    if provider == "D2TZ":
        # Preserve the most recent D2TZ expiry even when a fallback later
        # replaces the displayed embed, so a restart cannot bypass grace.
        state["d2tz_last_end"] = valid_until
    state["tz_errors"].pop(provider, None)
    await apply_d2r_update("terror_zone", embed, datetime.now(timezone.utc).timestamp())

    # Persist transition notices across restarts. An unavailable alert channel
    # is logged, and the notice is retried during the next successful poll.
    previous = state.get("tz_announced_provider")
    if previous == provider:
        return
    text = None
    if provider == "D2Runewizard":
        reason = state["tz_errors"].get("D2TZ", "unavailable")
        text = (
            "⚠️ **Terror Zone (D2R) — using fallback**\n"
            f"D2TZ: {reason}. D2Runewizard returned usable zone data."
        )
    elif previous == "D2Runewizard":
        text = "✅ **Terror Zone (D2R) — D2TZ restored.** Resumed primary provider."

    if text:
        channel = bot.get_channel(ALERT_CHANNEL_ID)
        if channel is None:
            logger.error("Cannot send TZ provider notice: alert channel unavailable.")
            return
        try:
            await channel.send(text)
        except discord.HTTPException:
            logger.exception("Cannot send TZ provider notice; will retry.")
            return

    state["tz_announced_provider"] = provider
    save_state(STATE_FILE_PATH, state)


# Independent due times let the primary recover even if the fallback is
# rate-limited. Never call a provider before its own next permitted poll.
_tz_primary_due = 0.0
_tz_fallback_due = 0.0
_tz_primary_failed = False
_tz_primary_failures = 0


@tasks.loop(seconds=60)
async def poll_terror_zone():
    global _tz_primary_due, _tz_fallback_due, _tz_primary_failed, _tz_primary_failures
    tick_started = time.monotonic()
    try:
        previous_end = state.get("d2tz_last_end")
        # Migrate the first version of the stored D2TZ state.
        if previous_end is None and state.get("tz_provider") == "D2TZ":
            previous_end = state.get("tz_valid_until")
        remaining_grace = rotation_grace_remaining(previous_end, time.time())
        if remaining_grace:
            _tz_primary_due = max(_tz_primary_due, time.monotonic() + remaining_grace)
            logger.info("D2TZ rotation grace: waiting %.0fs before requesting fresh data.", remaining_grace)

        if time.monotonic() >= _tz_primary_due:
            logger.info("Polling D2TZ Terror Zone endpoint...")
            tz, error, delay = await fetch_d2tz(D2TZ_API_TOKEN)
            if tz is not None:
                _tz_primary_failed = False
                _tz_primary_failures = 0
                next_delay = next_d2tz_poll_delay(tz["end"], time.time())
                _tz_primary_due = time.monotonic() + next_delay
                logger.info("Next D2TZ check in %.0fs (rotation grace: 60s).", next_delay)
                embed = discord.Embed(
                    title="Terror Zone",
                    description=d2tz_description(tz),
                    color=discord.Color.dark_red(),
                )
                await record_tz_provider("D2TZ", embed, tz["end"])
            else:
                _tz_primary_failed = True
                _tz_primary_failures += 1
                delay = max(delay, min(900, 120 * 2 ** min(_tz_primary_failures - 1, 3)))
                _tz_primary_due = time.monotonic() + delay
                state["tz_errors"]["D2TZ"] = error
                logger.warning("D2TZ unavailable: %s; next primary poll in %ss", error, delay)

        if _tz_primary_failed and time.monotonic() >= _tz_fallback_due:
            logger.info("Polling D2Runewizard Terror Zone fallback...")
            payload, retry = await fetch_d2r_json(TZ_URL)
            _tz_fallback_due = time.monotonic() + max(120.0, float(retry or 120.0))
            if payload is not None:
                try:
                    tz = validate_rune_tz(payload, datetime.now(timezone.utc).timestamp())
                    _tz_fallback_due = time.monotonic() + next_tz_poll_delay(tz)
                    embed = build_terror_zone_embed(tz)
                except (ValueError, TypeError, AttributeError, OverflowError) as exc:
                    state["tz_errors"]["D2Runewizard"] = "unusable or stale zone response"
                    logger.warning("Fallback rejected: %s", type(exc).__name__)
                else:
                    await record_tz_provider("D2Runewizard", embed)

        if _tz_primary_failed:
            # An expired window must not be presented as live just because
            # neither replacement provider responded. Keep the last-known
            # details and its original freshness time.
            last = state["d2r_last_updated"].get("terror_zone")
            end = state.get("tz_valid_until")
            now = datetime.now(timezone.utc)
            if last and (
                (end is not None and now.timestamp() > end)
                or now - datetime.fromisoformat(last) > STALE_THRESHOLDS["d2r"]["terror_zone"]
            ):
                data = state["d2r_embeds"].get("terror_zone")
                if data and not data.get("title", "").endswith("— last known"):
                    old = discord.Embed.from_dict(data)
                    old.title = "Terror Zone — last known"
                    warning = "⚠️ **No fresh Terror Zone data.** The details below may no longer be current."
                    old.description = (warning + "\n\n" + (old.description or "").replace(
                        "**Now terrorized**", "**Previously reported zones**", 1
                    ))[:4096]
                    await apply_d2r_update("terror_zone", old, datetime.fromisoformat(last).timestamp())
        save_state(STATE_FILE_PATH, state)
    except Exception:
        logger.exception("poll_terror_zone failed")
        _tz_primary_due = max(_tz_primary_due, time.monotonic() + 120)
        _tz_fallback_due = max(_tz_fallback_due, time.monotonic() + 120)

    due = min(_tz_primary_due, _tz_fallback_due) if _tz_primary_failed else _tz_primary_due
    # discord.py measures relative intervals from the start of this tick.
    # A small scheduling cushion avoids an early wake-up just before grace ends.
    poll_terror_zone.change_interval(seconds=max(1.0, due - tick_started + 0.25))


def build_dclone_embed(payload: dict) -> discord.Embed:
    servers = payload.get("servers") or []
    link = f"[d2runewizard.com]({payload.get('providedBy') or DCLONE_PROVIDED_BY})"

    by_key = {}
    newest_ts = 0
    for s in servers:
        if not s.get("rotw"):
            continue  # Reign of the Warlock servers only
        region = (s.get("region") or "").replace("Rotw", "")  # "AmericasRotw" -> "Americas"
        key = (bool(s.get("ladder")), bool(s.get("hardcore")), region)
        by_key[key] = s.get("progress")
        ts = (s.get("lastUpdate") or {}).get("seconds") or 0
        newest_ts = max(newest_ts, ts)

    desc = []
    if newest_ts:
        desc.append(f"Last reported <t:{int(newest_ts)}:R>")
    desc.append(f"Data: {link}")

    embed = discord.Embed(
        title="Diablo Clone",
        description="\n".join(desc),
        color=discord.Color.dark_orange(),
    )

    for ladder, hardcore, label in [
        (True, False, "Ladder Softcore"),
        (True, True, "Ladder Hardcore"),
        (False, False, "Non-Ladder Softcore"),
        (False, True, "Non-Ladder Hardcore"),
    ]:
        rows = []
        for region in ("Americas", "Europe", "Asia"):
            progress = by_key.get((ladder, hardcore, region))
            rows.append(f"{region}: **{progress}/6**" if progress else f"{region}: —")
        embed.add_field(name=label, value="\n".join(rows), inline=True)

    return embed


def dclone_last_ts(payload: dict):
    stamps = [
        (s.get("lastUpdate") or {}).get("seconds") or 0
        for s in (payload.get("servers") or [])
        if s.get("rotw")
    ]
    return max(stamps) if stamps and max(stamps) else None


@tasks.loop(seconds=DCLONE_POLL_SECONDS)
async def poll_dclone():
    delay = float(DCLONE_POLL_SECONDS)
    try:
        payload, retry = await fetch_d2r_json(DCLONE_URL)
        if payload is None:
            delay = retry
        else:
            embed = build_dclone_embed(payload)
            await apply_d2r_update("dclone", embed, dclone_last_ts(payload))
    except Exception:
        logger.exception("poll_dclone failed")
        delay = 120.0
    # Never let the interval be None/0/tiny - that would hammer the API.
    poll_dclone.change_interval(seconds=max(float(DCLONE_POLL_SECONDS), float(delay or 120.0)))


STALE_HINTS = {
    "d2r": "the d2runewizard API may be unreachable, or no one has reported recently.",
    "d4": "the source webhook/feed may be down. Check `#event-integration`.",
}


@tasks.loop(minutes=STALENESS_CHECK_INTERVAL_MINUTES)
async def check_staleness():
    """
    Compares each tracker's last-updated time against its expected cadence.
    If something's gone quiet for way longer than normal, post an alert,
    then a reminder every STALE_REMINDER_INTERVAL for as long as it's still
    stale, and clear it automatically once fresh data comes back in.
    """
    logger.info("Running staleness check...")

    alert_channel = bot.get_channel(ALERT_CHANNEL_ID)
    if alert_channel is None:
        logger.error("Alert channel %s not found - check ALERT_CHANNEL_ID and permissions.", ALERT_CHANNEL_ID)
        return

    now = datetime.now(timezone.utc)
    # alerted: key -> ISO timestamp of the last alert sent for that episode.
    # (Migrates transparently from the old list-of-keys format.)
    raw_alerted = state.get("stale_alerted", {})
    if isinstance(raw_alerted, list):
        alerted = {key: now.isoformat() for key in raw_alerted}
    else:
        alerted = dict(raw_alerted)
    changed = False

    for group, thresholds in STALE_THRESHOLDS.items():
        for slot, threshold in thresholds.items():
            key = f"{group}/{slot}"
            last_str = state.get(f"{group}_last_updated", {}).get(slot)
            if not last_str:
                logger.info("Staleness check: %s has no data yet - skipping.", key)
                continue  # never received data for this slot yet - nothing to compare

            last_dt = datetime.fromisoformat(last_str)
            age = now - last_dt
            logger.info("Staleness check: %s last updated %s ago (threshold %s)", key, age, threshold)

            if age > threshold:
                last_alert_str = alerted.get(key)
                due = (
                    last_alert_str is None
                    or (now - datetime.fromisoformat(last_alert_str)) >= STALE_REMINDER_INTERVAL
                )
                if due:
                    verb = "still hasn't" if last_alert_str else "hasn't"
                    hint = STALE_HINTS[group]
                    if key == "d2r/terror_zone":
                        errors = state.get("tz_errors", {})
                        details = "; ".join(
                            f"{source}: {errors[source]}"
                            for source in ("D2TZ", "D2Runewizard") if source in errors
                        )
                        hint = "Neither provider has returned usable Terror Zone data recently."
                        if details:
                            hint += f" Last errors: {details}."
                    try:
                        await alert_channel.send(
                            f"⚠️ **{SLOT_LABELS[slot]}** ({group.upper()}) {verb} updated in "
                            f"{age.days}d {age.seconds // 3600}h - {hint}"
                        )
                    except discord.HTTPException:
                        logger.exception("Cannot send staleness alert for %s; will retry.", key)
                        continue
                    alerted[key] = now.isoformat()
                    changed = True
                    logger.warning("Staleness alert sent for %s (age: %s)", key, age)
            elif key in alerted:
                if key == "d2r/terror_zone":
                    try:
                        await alert_channel.send(
                            "✅ **Terror Zone (D2R) — feed restored.** "
                            f"Usable data received from {state.get('tz_provider') or 'the provider'}."
                        )
                    except discord.HTTPException:
                        logger.exception("Cannot send recovery alert for %s; will retry.", key)
                        continue
                del alerted[key]
                changed = True
                logger.info("Staleness cleared for %s - fresh data received.", key)

    if changed:
        state["stale_alerted"] = alerted
        save_state(STATE_FILE_PATH, state)


@check_staleness.error
async def check_staleness_error(error: Exception):
    # tasks.loop silently stops forever on an unhandled exception with no
    # log anywhere by default. Log it in full, then restart the loop so a
    # single bad tick doesn't permanently kill monitoring.
    logger.exception("check_staleness task crashed: %s", error)
    if not check_staleness.is_running():
        check_staleness.restart()


@bot.event
async def on_ready():
    logger.info("Logged in as %s (id: %s)", bot.user, bot.user.id)
    logger.info(
        "Watching channel %s, publishing to channel %s.",
        INTEGRATION_CHANNEL_ID,
        TRACKER_CHANNEL_ID,
    )

    integration_channel = bot.get_channel(INTEGRATION_CHANNEL_ID)
    tracker_channel = bot.get_channel(TRACKER_CHANNEL_ID)

    if integration_channel is None or tracker_channel is None:
        logger.error("Could not resolve integration/tracker channel - check IDs and permissions.")
        return

    await catch_up_on_missed_events(integration_channel)
    await rebuild_and_send(tracker_channel, "d2r")
    await rebuild_and_send(tracker_channel, "d4")

    if not poll_terror_zone.is_running():
        poll_terror_zone.start()
        logger.info("Terror Zone poller started.")
    if not poll_dclone.is_running():
        poll_dclone.start()
        logger.info("Diablo Clone poller started (every %ds).", DCLONE_POLL_SECONDS)

    if not check_staleness.is_running():
        check_staleness.start()
        logger.info("Staleness watchdog started (checks every %d min).", STALENESS_CHECK_INTERVAL_MINUTES)
    else:
        logger.info("Staleness watchdog already running.")


@bot.event
async def on_message(message: discord.Message):
    if message.channel.id != INTEGRATION_CHANNEL_ID:
        return
    if not message.embeds:
        return

    embed = message.embeds[0]
    author_name = message.author.name if message.author else ""

    logger.info(
        "Incoming message - author: %r, embed.title: %r",
        author_name,
        embed.title,
    )

    group, slot = identify_slot(embed, author_name)
    if not group:
        logger.info("No match for this message - ignored.")
        return

    logger.info("Matched: %s / %s", group, slot)

    state[f"{group}_embeds"][slot] = embed_to_stored_dict(embed)
    state[f"{group}_last_updated"][slot] = datetime.now(timezone.utc).isoformat()
    save_state(STATE_FILE_PATH, state)

    tracker_channel = bot.get_channel(TRACKER_CHANNEL_ID)
    if tracker_channel is None:
        logger.error(
            "Tracker channel %s not found - check TRACKER_CHANNEL_ID and bot permissions.",
            TRACKER_CHANNEL_ID,
        )
        return

    await rebuild_and_send(tracker_channel, group)


@bot.event
async def on_error(event_name, *args, **kwargs):
    logger.exception("Unhandled exception in event: %s", event_name)


def main():
    logger.info("Starting Diablo Event Bot...")
    bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
