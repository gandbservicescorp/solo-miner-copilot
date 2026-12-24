import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.collectors import Reading
from app.main import App
from app.config import load_config
from app.summary import build_status


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = os.path.join(self.tmp, "c.yaml")
        with open(p, "w") as fh:
            fh.write("timezone: America/New_York\ntelegram: {owner_chat_id: 4242}\nnetwork: {enabled: false}\nminers:\n  - {name: B1, type: axeos, host: 192.168.1.53}\n")
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        self.app = App(load_config(p), self.tmp, dry_run=True)
        self.tz = ZoneInfo("America/New_York")

    def ts(self, y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=self.tz).timestamp()

    def test_daily_summary_fires_once_at_8am_ny(self):
        # first run at 3 PM: must NOT fire immediately
        self.assertFalse(self.app.maybe_daily_summary(self.ts(2026, 10, 11, 15, 0)))
        self.assertFalse(self.app.maybe_daily_summary(self.ts(2026, 10, 12, 7, 59)))
        self.assertTrue(self.app.maybe_daily_summary(self.ts(2026, 10, 12, 8, 0)))
        self.assertFalse(self.app.maybe_daily_summary(self.ts(2026, 10, 12, 8, 1)))
        self.assertTrue(self.app.maybe_daily_summary(self.ts(2026, 10, 13, 8, 0, )))
        self.assertIn("Daily mining summary", self.app.bot.sent[-1][1])

    def test_first_run_before_8_fires_same_day(self):
        self.assertFalse(self.app.maybe_daily_summary(self.ts(2026, 10, 11, 6, 0)))
        self.assertTrue(self.app.maybe_daily_summary(self.ts(2026, 10, 11, 8, 0)))

    def test_dst_boundary(self):
        # Nov 1 2026 is the DST end in the US; 8 AM local should still fire once
        self.app.maybe_daily_summary(self.ts(2026, 10, 31, 9, 0))
        self.assertTrue(self.app.maybe_daily_summary(self.ts(2026, 11, 1, 8, 0)))


class PollHoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = os.path.join(self.tmp, "c.yaml")
        with open(p, "w") as fh:
            fh.write(
                "timezone: UTC\nnetwork: {enabled: false}\n"
                "thresholds: {offline_after_failed_polls: 3}\n"
                "miners:\n  - {name: NerdQaxe-1, type: nerdqaxe, host: 192.168.1.51}\n"
            )
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        self.app = App(load_config(p), self.tmp, dry_run=True)
        self.ok = True
        self.t = 1_700_000_000.0

    def _collect(self, m, timeout, retries=1):
        r = Reading(m["name"], m["type"], m["host"], ok=self.ok)
        if self.ok:
            r.hashrate_ghs = r.hashrate_now_ghs = 4800.0
            r.temp_c = 63.0
            r.uptime_s = 5 * 86400
        else:
            r.error = "TimeoutError: timed out"
        return r

    def _poll(self):
        self.t += 60
        with patch("app.main.collect", side_effect=self._collect):
            self.app.poll_once(self.t)
        return build_status(self.app.snapshot(), self.app.cfg, self.app.store, self.t)

    def test_one_missed_poll_keeps_last_good_status_and_uptime(self):
        self.ok = True
        st = self._poll()
        self.assertIn("🟢 NerdQaxe-1", st)
        self.ok = False
        st = self._poll()
        self.assertIn("🟢 NerdQaxe-1", st)
        self.assertNotIn("OFFLINE", st)
        snap = self.app.snapshot()[0]
        self.assertTrue(snap.ok)
        stats = self.app.store.window_stats(self.t - 120, self.t)
        self.assertEqual(stats["NerdQaxe-1"]["uptime_pct"], 100.0)
        self.assertEqual(self.app.bot.sent, [])

    def test_first_miss_without_history_is_waiting_not_offline(self):
        self.ok = False
        st = self._poll()
        self.assertIn("waiting (missed poll)", st)
        self.assertNotIn("OFFLINE", st)
        self.assertTrue(self.app.snapshot()[0].pending)

    def test_three_misses_mark_offline_and_alert(self):
        self.ok = True
        self._poll()
        self.ok = False
        self._poll()
        self._poll()
        st = self._poll()
        self.assertIn("🔴 NerdQaxe-1: OFFLINE", st)
        self.assertFalse(self.app.snapshot()[0].ok)
        self.assertTrue(any("OFFLINE" in text for _, text in self.app.bot.sent))
        stats = self.app.store.window_stats(self.t - 300, self.t)
        # 1 good poll + 2 held misses + 1 confirmed miss
        self.assertAlmostEqual(stats["NerdQaxe-1"]["uptime_pct"], 75.0)

    def test_recovery_after_confirmed_offline(self):
        self.ok = True
        self._poll()
        self.ok = False
        self._poll(); self._poll(); self._poll()
        self.ok = True
        st = self._poll()
        self.assertIn("🟢 NerdQaxe-1", st)
        self.assertTrue(any("BACK ONLINE" in text for _, text in self.app.bot.sent))


if __name__ == "__main__":
    unittest.main()
