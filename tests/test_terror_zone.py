"""Run with python -m unittest discover -s tests -v (no live API calls)."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

# These are dummy values; the bot is never connected in these tests.
tmp = tempfile.TemporaryDirectory()
os.environ.update({
    "DISCORD_TOKEN": "test-not-a-token",
    "INTEGRATION_CHANNEL_ID": "1",
    "TRACKER_CHANNEL_ID": "2",
    "ALERT_CHANNEL_ID": "3",
    "D2TZ_API_TOKEN": "test-not-a-token",
    "STATE_FILE_PATH": os.path.join(tmp.name, "state.json"),
})

import discord
import bot
from storage import _fresh_default, load_state, save_state
from tz_provider import (
    normalize_d2tz, d2tz_description, retry_after_seconds,
    next_d2tz_poll_delay, rotation_grace_remaining,
)

HOLIDAY = {
    "time": 1797361200, "end_time": 1799261999,
    "zone_name": ["Tristram", "Inner_Cloister", "Chaos_Sanctuary"],
    "immunities": ["ph", "m", "p", "l", "f", "c"],
}
NOW = 1797500000


class ProviderTests(unittest.TestCase):
    def test_extended_window_is_current(self):
        tz = normalize_d2tz(HOLIDAY, NOW)
        self.assertEqual(tz["zones"][1], "Inner Cloister")
        self.assertEqual(len(tz["immunities"]), 6)
        self.assertIn("<t:1799261999:R>", d2tz_description(tz))
        self.assertIn("Data courtesy of", d2tz_description(tz))

    def test_expired_future_empty_and_bad_types(self):
        for payload, now in (
            (HOLIDAY, HOLIDAY["end_time"] + 1),
            (HOLIDAY, HOLIDAY["time"] - 1),
            ({**HOLIDAY, "zone_name": []}, NOW),
            ({**HOLIDAY, "time": True}, NOW),
            ([], NOW),
        ):
            with self.subTest(payload=payload, now=now), self.assertRaises(ValueError):
                normalize_d2tz(payload, now)

    def test_documented_array_selects_current_window(self):
        old = {"time": NOW - 1800, "end_time": NOW, "zone_name": ["Old"]}
        current = {"time": NOW, "end_time": NOW + 1800, "zone_name": ["Current"]}
        future = {"time": NOW + 1800, "end_time": NOW + 3600, "zone_name": ["Future"]}
        tz = normalize_d2tz([old, future, current], NOW)
        self.assertEqual(tz["zones"], ["Current"])
        with self.assertRaises(ValueError):
            normalize_d2tz([old, future], NOW + 1)

    def test_omitted_end_uses_documented_default(self):
        tz = normalize_d2tz({"time": NOW - 100, "zone_name": ["Tristram"]}, NOW)
        self.assertEqual(tz["end"], NOW - 100 + 3600)

    def test_schedule_targets_sixty_seconds_after_expiry(self):
        end = NOW + 1800
        self.assertEqual(next_d2tz_poll_delay(end, NOW), 600)
        self.assertEqual(next_d2tz_poll_delay(end, NOW + 600), 600)
        # The next ten-minute check would hit expiry exactly: delay 60s.
        self.assertEqual(next_d2tz_poll_delay(end, NOW + 1200), 660)
        # A check shortly before expiry also jumps to expiry + 60.
        self.assertEqual(next_d2tz_poll_delay(end, end - 10), 70)
        self.assertEqual(next_d2tz_poll_delay(end, end - 300), 360)

    def test_grace_at_restart_and_holiday(self):
        end = HOLIDAY["end_time"]
        self.assertEqual(next_d2tz_poll_delay(end, NOW), 600)
        self.assertEqual(rotation_grace_remaining(end, end - 1), 0)
        self.assertEqual(rotation_grace_remaining(end, end + 1), 59)
        self.assertEqual(rotation_grace_remaining(end, end + 60), 0)

    def test_retry_after(self):
        self.assertEqual(retry_after_seconds("1800"), 1800)
        self.assertEqual(retry_after_seconds("NaN"), 600)

    def test_fallback_variants(self):
        old = {"highestProbabilityZone": {"zone": "Tristram"},
               "lastUpdate": {"seconds": NOW - 30}}
        self.assertEqual(bot.validate_rune_tz(old, NOW), old)
        new = {"currentTerrorZone": {"zone": "Tristram"}}
        self.assertEqual(bot.validate_rune_tz(new, NOW), new)
        self.assertIn("report time unavailable", bot.build_terror_zone_embed(new).description)
        with self.assertRaises(ValueError):
            bot.validate_rune_tz({**old, "lastUpdate": {"seconds": NOW - 10801}}, NOW)

    def test_load_previous_state(self):
        old = _fresh_default()
        old["d2r_message_id"] = 123
        for key in ("tz_provider", "tz_announced_provider", "tz_errors", "tz_valid_until", "d2tz_last_end"):
            old.pop(key)
        path = os.path.join(tmp.name, "old.json")
        save_state(path, old)
        restored = load_state(path)
        self.assertEqual(restored["d2r_message_id"], 123)
        self.assertEqual(restored["tz_errors"], {})


class PollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot.state = _fresh_default()
        bot.state["d2r_message_id"] = 99
        bot._tz_primary_due = bot._tz_fallback_due = 0
        bot._tz_primary_failed = False
        bot._tz_primary_failures = 0
        bot._d2r_dirty = False
        self.primary = normalize_d2tz(HOLIDAY, NOW)
        self.channel = AsyncMock()
        self.message = AsyncMock()
        self.channel.fetch_message.return_value = self.message
        self.audit = AsyncMock()
        self.get = patch.object(bot.bot, "get_channel",
                              side_effect=lambda n: self.audit if n == 3 else self.channel)
        self.get.start()
        self.addCleanup(self.get.stop)

    async def test_primary_fallback_recovery_and_static_message(self):
        with patch.object(bot, "fetch_d2tz", new_callable=AsyncMock) as primary, \
             patch.object(bot, "fetch_d2r_json", new_callable=AsyncMock) as fallback:
            primary.return_value = self.primary, None, 120
            await bot.poll_terror_zone.coro()
            fallback.assert_not_awaited()
            self.assertEqual(bot.state["tz_provider"], "D2TZ")
            self.message.edit.assert_awaited_once()
            self.channel.send.assert_not_awaited()
            self.assertEqual(bot.state["d2r_message_id"], 99)
            self.audit.send.assert_not_awaited()

            # Same data refreshes the source health timestamp, without a
            # second Discord edit.
            bot._tz_primary_due = 0
            await bot.poll_terror_zone.coro()
            self.message.edit.assert_awaited_once()

            # Failed primary, usable fallback, one audit notice.
            bot._tz_primary_due = 0
            primary.return_value = None, "HTTP 503", 120
            fallback.return_value = {"currentTerrorZone": {"zone": "Tristram"}}, None
            await bot.poll_terror_zone.coro()
            self.assertEqual(bot.state["tz_provider"], "D2Runewizard")
            self.audit.send.assert_awaited_once()
            bot._tz_fallback_due = 0
            await bot.poll_terror_zone.coro()
            self.audit.send.assert_awaited_once()

            # Automatic failback.
            bot._tz_primary_due = 0
            primary.return_value = self.primary, None, 120
            await bot.poll_terror_zone.coro()
            self.assertEqual(bot.state["tz_provider"], "D2TZ")
            self.assertEqual(self.audit.send.await_count, 2)
            self.channel.send.assert_not_awaited()

    async def test_restart_during_rotation_grace_does_not_request_early(self):
        end = NOW
        bot.state["d2tz_last_end"] = end
        # Simulate startup 30 seconds after expiration.
        with patch.object(bot.time, "time", return_value=end + 30), \
             patch.object(bot, "fetch_d2tz", new_callable=AsyncMock) as primary:
            await bot.poll_terror_zone.coro()
            primary.assert_not_awaited()
            remaining = bot._tz_primary_due - bot.time.monotonic()
            self.assertGreater(remaining, 28)
            self.assertLessEqual(remaining, 30)
        # Simulate the first check after grace has elapsed.
        bot._tz_primary_due = 0
        next_window = {**self.primary, "start": end, "end": end + 1800}
        with patch.object(bot.time, "time", return_value=end + 60), \
             patch.object(bot, "fetch_d2tz", AsyncMock(return_value=(next_window, None, 600))) as primary:
            await bot.poll_terror_zone.coro()
            primary.assert_awaited_once()
            self.assertEqual(bot.state["d2tz_last_end"], end + 1800)

    async def test_both_fail_keep_data_and_freshness(self):
        embed = discord.Embed(title="Terror Zone", description="**Now terrorized**")
        last = datetime.now(timezone.utc).isoformat()
        bot.state["d2r_last_updated"]["terror_zone"] = last
        bot.state["d2r_embeds"]["terror_zone"] = embed.to_dict()
        bot.state["tz_valid_until"] = 1
        with patch.object(bot, "fetch_d2tz", AsyncMock(return_value=(None, "HTTP 503", 120))), \
             patch.object(bot, "fetch_d2r_json", AsyncMock(return_value=(None, 120))):
            await bot.poll_terror_zone.coro()
        self.assertEqual(bot.state["d2r_last_updated"]["terror_zone"], last)
        self.assertTrue(bot.state["d2r_embeds"]["terror_zone"]["title"].endswith("last known"))


if __name__ == "__main__":
    unittest.main()
