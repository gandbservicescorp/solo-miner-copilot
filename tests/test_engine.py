import os
import tempfile
import unittest

from app.collectors import Reading, parse_axeos
from app.config import load_config
from app.engine import Monitor, expected_share_interval_s
from app.store import Store
from app.summary import build_daily_summary, build_status, expected_blocks_per_day, solo_odds

CFG_YAML = """
poll_interval_seconds: 60
network: {enabled: false}
# These cases cover the floor and the learned gap. Difficulty-based windows
# are in AdaptiveStallTests, with the production fallback left on.
thresholds: {shares_stall_fallback_difficulty: 0}
miners:
  - {name: B1, type: axeos, host: 192.168.1.53}
  - {name: AQ, type: avalon, host: 192.168.1.54, temp_max_c: 85}
"""


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = os.path.join(self.tmp, "c.yaml")
        with open(p, "w") as fh:
            fh.write(CFG_YAML)
        self.cfg = load_config(p)
        self.store = Store(os.path.join(self.tmp, "db.sqlite3"))
        self.msgs = []
        self.mon = Monitor(self.cfg, self.store, lambda t, k, m: self.msgs.append((k, m, t)))
        self.t = 1_700_000_000.0

    def kinds(self):
        return [k for k, _, _ in self.msgs]

    def rd(self, ok=True, hr=1000.0, temp=60, vr=50, acc=None, best=None, name="B1"):
        r = Reading(name, "axeos", "192.168.1.53", ok=ok)
        if ok:
            r.hashrate_ghs = r.hashrate_now_ghs = hr
            r.temp_c, r.vr_temp_c, r.accepted, r.best_diff, r.power_w = temp, vr, acc, best, 15.0
        else:
            r.error = "timeout"
        return r

    def step(self, r, dt=60):
        self.t += dt
        self.mon.process([r], self.t)

    def test_offline_after_3_and_recovery(self):
        self.step(self.rd())
        self.step(self.rd(ok=False)); self.step(self.rd(ok=False))
        self.assertEqual(self.kinds(), [])
        self.step(self.rd(ok=False))
        self.assertEqual(self.kinds(), ["offline"])
        self.step(self.rd(ok=False))  # no repeat
        self.assertEqual(self.kinds(), ["offline"])
        self.step(self.rd())
        self.assertEqual(self.kinds(), ["offline", "recovered"])

    def test_single_blip_no_alert(self):
        self.step(self.rd()); self.step(self.rd(ok=False)); self.step(self.rd())
        self.assertEqual(self.kinds(), [])

    def test_overheat_cooldown(self):
        self.step(self.rd(temp=72))
        self.assertEqual(self.kinds(), ["overheat_asic"])
        self.assertIn("ASIC/chip temp 72°C", self.msgs[0][2])
        self.assertNotIn("chips", self.msgs[0][2])
        for _ in range(29):
            self.step(self.rd(temp=73))
        self.assertEqual(self.kinds(), ["overheat_asic"])   # cooldown 30 min
        self.step(self.rd(temp=73))
        self.assertEqual(self.kinds(), ["overheat_asic", "overheat_asic"])
        self.step(self.rd(temp=64))
        self.assertEqual(self.kinds()[-1], "cooled_asic")

    def test_vr_overheat(self):
        self.step(self.rd(vr=90))
        self.assertEqual(self.kinds(), ["overheat_vr"])

    def test_avalon_threshold_override(self):
        r = Reading("AQ", "avalon", "192.168.1.54", ok=True)
        r.temp_c = 80
        self.mon.process([r], self.t)
        self.assertEqual(self.kinds(), [])
        r.temp_c = 86
        self.mon.process([r], self.t + 60)
        self.assertEqual(self.kinds(), ["overheat_asic"])

    def test_hashrate_drop_needs_10_min(self):
        for _ in range(90):  # 1.5 h baseline at 1000 GH/s
            self.step(self.rd(hr=1000))
        for i in range(10):
            self.step(self.rd(hr=600))
        self.assertNotIn("hashrate_drop", self.kinds())  # 9 min below so far
        self.step(self.rd(hr=600))
        self.assertIn("hashrate_drop", self.kinds())
        self.step(self.rd(hr=600))
        self.assertEqual(self.kinds().count("hashrate_drop"), 1)
        self.step(self.rd(hr=990))
        self.assertEqual(self.kinds()[-1], "hashrate_ok")

    def test_no_drop_alert_without_baseline(self):
        for _ in range(5):
            self.step(self.rd(hr=1000))
        for _ in range(15):
            self.step(self.rd(hr=100))
        self.assertNotIn("hashrate_drop", self.kinds())

    def test_shares_stalled(self):
        self.step(self.rd(acc=100))
        for i in range(19):
            self.step(self.rd(acc=100))
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(self.rd(acc=100))
        self.assertIn("shares_stalled", self.kinds())
        self.step(self.rd(acc=100))
        self.assertEqual(self.kinds().count("shares_stalled"), 1)
        self.step(self.rd(acc=101))
        self.assertEqual(self.kinds()[-1], "shares_ok")

    def test_shares_counter_reset_is_not_stall(self):
        self.step(self.rd(acc=500))
        self.step(self.rd(acc=3))     # reboot
        for _ in range(10):
            self.step(self.rd(acc=3 + _ + 1))
        self.assertNotIn("shares_stalled", self.kinds())

    def test_best_diff(self):
        self.step(self.rd(best=1e6))
        self.assertEqual(self.kinds(), [])   # first observation is silent
        self.step(self.rd(best=1e6))
        self.step(self.rd(best=5e6))
        self.assertEqual(self.kinds(), ["best_diff"])
        self.step(self.rd(best=2e6))         # lower (e.g. cgminer restart) -> silent
        self.assertEqual(self.kinds(), ["best_diff"])

    def test_state_survives_restart(self):
        for _ in range(4):
            self.step(self.rd(ok=False))
        mon2 = Monitor(self.cfg, self.store, lambda t, k, m: self.msgs.append((k, m, t)))
        self.t += 60
        mon2.process([self.rd(ok=False)], self.t)
        self.assertEqual(self.kinds().count("offline"), 1)

    def test_odds_math(self):
        # 1 TH/s vs difficulty 1e14: 1e12*86400/(1e14*2^32)
        lam = expected_blocks_per_day(1000, 1e14)
        self.assertAlmostEqual(lam, 1e12 * 86400 / (1e14 * 2 ** 32))
        o = solo_odds(1000, 1e14)
        self.assertAlmostEqual(o["per_day"], lam, places=10)
        self.assertGreater(o["per_year"], o["per_day"])

    def test_summary_and_status_render(self):
        for _ in range(30):
            self.step(self.rd(hr=1000, temp=62, best=2e9, acc=_))
        self.store.set("network_difficulty", {"value": 1.36e14, "ts": self.t, "source": "test"})
        txt = build_daily_summary(self.cfg, self.store, None, self.t)
        self.assertIn("B1", txt)
        self.assertIn("DEFAULT rate", txt)
        self.assertIn("per year", txt)
        self.assertIn("AQ: no data", txt)
        st = build_status([self.rd(hr=1000)], self.cfg, self.store, self.t)
        self.assertIn("Online 1/1", st)
        self.assertIn("max 62°C/VR 50°C", txt)
        self.assertNotIn("ASIC", txt)

    def _axe(self, payload):
        return parse_axeos(payload, Reading("B1", "axeos", "192.168.1.53"))

    def test_dual_asic_second_chip_overheat_and_recovery(self):
        hot = self._axe({"temp": 50, "temp2": 75, "hashRate": 1000, "power": 18})
        self.step(hot)
        self.assertEqual(self.kinds(), ["overheat_asic"])
        self.assertIn("ASIC/chip temp 75°C (chips 50/75°C)", self.msgs[-1][2])
        self.assertIn("> limit 70°C", self.msgs[-1][2])
        cool = self._axe({"temp": 48, "temp2": 60, "hashRate": 1000, "power": 18})
        self.step(cool)
        self.assertEqual(self.kinds()[-1], "cooled_asic")
        self.assertIn("60°C (chips 48/60°C)", self.msgs[-1][2])

    def test_dual_asic_under_limit_does_not_alert(self):
        self.step(self._axe({"temp": 49.9, "temp2": 59.8, "vrTemp": 75, "hashRate": 4400}))
        self.assertEqual(self.kinds(), [])

    def test_missing_temp2_does_not_change_single_chip_alert(self):
        self.step(self._axe({"temp": 72, "temp2": 0, "hashRate": 1000}))
        self.assertEqual(self.kinds(), ["overheat_asic"])
        self.assertIn("ASIC/chip temp 72°C", self.msgs[-1][2])
        self.assertNotIn("chips", self.msgs[-1][2])

    def test_status_shows_both_chips_only_when_present(self):
        dual = self._axe({"temp": 49.9, "temp2": 59.8, "vrTemp": 75, "hashRate": 4400})
        st = build_status([dual], self.cfg, self.store, self.t)
        self.assertIn("ASIC 50/60°C/VR 75°C", st)
        for payload in (
            {"temp": 61.25, "temp2": 0, "vrTemp": 52, "hashRate": 1000},
            {"temp": 61.25, "vrTemp": 52, "hashRate": 1000},
            {"temp": 61.25, "temp2": None, "vrTemp": 52, "hashRate": 1000},
        ):
            st = build_status([self._axe(payload)], self.cfg, self.store, self.t)
            self.assertIn("61°C/VR 52°C", st)
            self.assertNotIn("ASIC", st)
        avalon = Reading("AQ", "avalon", "192.168.1.54", ok=True, hashrate_ghs=4000)
        avalon.temp_c = 94
        st = build_status([avalon], self.cfg, self.store, self.t)
        self.assertIn("94°C", st)
        self.assertNotIn("ASIC", st)
        nerd = parse_axeos({"temp": 63.5, "vrTemp": 58, "hashRate": 4812.7},
                           Reading("N", "nerdqaxe", "192.168.1.55"))
        st = build_status([nerd], self.cfg, self.store, self.t)
        self.assertIn("64°C/VR 58°C", st)
        self.assertNotIn("ASIC", st)

    def test_summary_ignores_stored_hashrate_spikes(self):
        # Rows already in the DB (previous release stored raw hashRate).
        # 40 sane samples and 4 spikes at 100x must not average out near 44 TH/s.
        for i in range(40):
            self.store.add_sample(self.t + i * 60, self.rd(hr=4400, temp=61, best=1e9))
        for i in range(4):
            self.store.add_sample(self.t + (40 + i) * 60, self.rd(hr=4400 * 100, temp=61, best=1e9))
        txt = build_daily_summary(self.cfg, self.store, None, self.t + 50 * 60)
        self.assertIn("avg 4.40 TH/s", txt)
        self.assertNotIn("44.00 TH/s", txt)
        self.assertNotIn("440.00 TH/s", txt)

    def test_median_guard_drops_spike_but_keeps_a_real_increase(self):
        for _ in range(40):
            self.step(self.rd(hr=4400))
        self.step(self.rd(hr=4400 * 100))
        row = self.store.db.execute(
            "SELECT hashrate FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        self.assertIsNone(row[0])
        txt = build_daily_summary(self.cfg, self.store, None, self.t)
        self.assertIn("avg 4.40 TH/s", txt)
        self.assertNotIn("440.00 TH/s", txt)
        self.step(self.rd(hr=8000))  # < 20x the 4400 median: a real step up
        row = self.store.db.execute(
            "SELECT hashrate FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        self.assertEqual(row[0], 8000)

    def test_daily_summary_uses_corrected_axeos_hashrate(self):
        payload = {
            "hashRate": 429760,
            "hashRate_1m": 4430,
            "hashRate_10m": 4430,
            "hashRate_1h": 4402,
            "expectedHashrate": 4402,
            "temp": 61,
            "vrTemp": 76,
            "power": 64,
            "bestDiff": "97.72G",
        }
        for _ in range(12):
            self.step(self._axe(payload))
        txt = build_daily_summary(self.cfg, self.store, None, self.t)
        self.assertIn("avg 4.43 TH/s", txt)
        self.assertNotIn("429.76", txt)
        self.assertIn("max 61°C/VR 76°C", txt)

    def test_daily_max_uses_hotter_asic(self):
        self.step(self._axe({"temp": 49.9, "temp2": 59.8, "vrTemp": 76, "hashRate": 4400, "power": 20}))
        self.step(self._axe({"temp": 55, "temp2": 52, "vrTemp": 70, "hashRate": 4400, "power": 20}))
        txt = build_daily_summary(self.cfg, self.store, None, self.t)
        self.assertIn("max 60°C/VR 76°C", txt)
        self.assertNotIn("ASIC", txt)

    def test_slow_miner_learns_gap_and_does_not_alert_repeatedly(self):
        # No learned gap yet, so the first long wait still uses the 20 min floor.
        self.step(self.rd(acc=10), dt=60)
        for _ in range(19):
            self.step(self.rd(acc=10))
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(self.rd(acc=10))
        self.assertEqual(self.kinds().count("shares_stalled"), 1)
        # The share lands 45 min after the counter froze. That gap is learned,
        # and 8x it is 6 h, which is under the 12 h cap.
        self.step(self.rd(acc=11), dt=25 * 60)
        self.assertEqual(self.kinds()[-1], "shares_ok")
        gap = self.store.get("state:B1")["share_gap_s"]
        self.assertAlmostEqual(gap, 45 * 60, delta=1)
        # A new process must see the same gap. The key is just another field
        # on the existing per-miner state blob.
        self.mon = Monitor(self.cfg, self.store, lambda t, k, m: self.msgs.append((k, m, t)))
        self.step(self.rd(acc=11), dt=45 * 60)
        self.assertEqual(self.kinds().count("shares_stalled"), 1)
        self.step(self.rd(acc=12), dt=60)
        self.step(self.rd(acc=12), dt=5 * 3600)
        self.assertEqual(self.kinds().count("shares_stalled"), 1)
        self.step(self.rd(acc=12), dt=2 * 3600)
        self.assertEqual(self.kinds().count("shares_stalled"), 2)
        self.step(self.rd(acc=12), dt=3600)
        self.assertEqual(self.kinds().count("shares_stalled"), 2)

    def test_fast_miner_still_alerts_at_20_min(self):
        self.step(self.rd(acc=1))
        for n in range(2, 16):
            self.step(self.rd(acc=n))
        gap = self.store.get("state:B1")["share_gap_s"]
        self.assertLess(gap * 8, 20 * 60)
        for _ in range(19):
            self.step(self.rd(acc=15))
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(self.rd(acc=15))
        self.assertEqual(self.kinds(), ["shares_stalled"])

    def test_per_miner_shares_stall_override(self):
        path = os.path.join(self.tmp, "override.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "poll_interval_seconds: 60\n"
                "network: {enabled: false}\n"
                "miners:\n"
                "  - {name: B1, type: axeos, host: 192.168.1.53, shares_stall_minutes: 30}\n"
            )
        cfg = load_config(path)
        msgs = []
        mon = Monitor(cfg, self.store, lambda t, k, m: msgs.append((k, m, t)))
        t = self.t

        def step(acc, dt=60):
            nonlocal t
            t += dt
            mon.process([self.rd(acc=acc)], t)

        step(1)
        for _ in range(29):
            step(1)
        self.assertNotIn("shares_stalled", [k for k, _, _ in msgs])
        step(1)
        self.assertEqual([k for k, _, _ in msgs].count("shares_stalled"), 1)
        # The accepted counter moved ~31 min later, which would stretch the
        # learned window to hours. The per-miner value still wins.
        step(2, dt=60)
        self.assertGreater(self.store.get("state:B1")["share_gap_s"], 30 * 60)
        for _ in range(29):
            step(2)
        self.assertEqual([k for k, _, _ in msgs].count("shares_stalled"), 1)
        step(2)
        self.assertEqual([k for k, _, _ in msgs].count("shares_stalled"), 2)

    def test_stall_message_uses_short_window_rate_and_rejected(self):
        first = self.rd(acc=4, hr=100)
        first.hashrate_ghs = 8000
        first.hashrate_now_ghs = 1250
        first.rejected = 1
        self.step(first)
        stuck = self.rd(acc=4, hr=100)
        stuck.hashrate_ghs = 8000
        stuck.hashrate_now_ghs = 1250
        stuck.rejected = 4
        for _ in range(20):
            self.step(stuck)
        text = [t for k, _, t in self.msgs if k == "shares_stalled"][-1]
        self.assertIn("1.25 TH/s", text)
        self.assertNotIn("8.00 TH/s", text)
        self.assertIn("3 shares rejected since then", text)
        phone = self.msgs[-1]
        self.assertEqual(phone[0], "shares_stalled")

    def test_stall_message_falls_back_when_short_window_missing(self):
        first = self.rd(acc=5, hr=100)
        first.hashrate_ghs = 1500
        first.hashrate_now_ghs = None
        first.rejected = 2
        self.step(first)
        stuck = self.rd(acc=5, hr=100)
        stuck.hashrate_ghs = 1500
        stuck.hashrate_now_ghs = None
        stuck.rejected = 2
        for _ in range(20):
            self.step(stuck)
        text = [t for k, _, t in self.msgs if k == "shares_stalled"][-1]
        self.assertIn("1.50 TH/s", text)
        self.assertIn("0 shares rejected since then", text)

    def test_stall_message_keeps_a_zero_one_minute_rate(self):
        first = self.rd(acc=7, hr=100)
        first.hashrate_ghs = 5000
        first.hashrate_now_ghs = 0
        self.step(first)
        stuck = self.rd(acc=7, hr=100)
        stuck.hashrate_ghs = 5000
        stuck.hashrate_now_ghs = 0
        for _ in range(20):
            self.step(stuck)
        text = [t for k, _, t in self.msgs if k == "shares_stalled"][-1]
        self.assertIn("0.0 GH/s", text)
        self.assertNotIn("5.00 TH/s", text)

    def test_counter_decrease_keeps_learned_gap_and_resets_timer(self):
        self.step(self.rd(acc=1))
        for n in range(2, 6):
            self.step(self.rd(acc=n), dt=30 * 60)
        self.step(self.rd(acc=1))  # reboot / pool switch drops the counter
        for _ in range(20):
            self.step(self.rd(acc=1))
        self.assertNotIn("shares_stalled", self.kinds())
        self.assertGreater(self.store.get("state:B1")["share_gap_s"], 20 * 60)


class ShareStallFleetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = 1_700_000_000.0
        self.msgs = []

    def build(self, n):
        lines = ["poll_interval_seconds: 60", "network: {enabled: false}",
                 "thresholds: {shares_stall_fallback_difficulty: 0}", "miners:"]
        for i in range(n):
            lines.append(f"  - {{name: M{i}, type: axeos, host: 192.168.1.{10 + i}}}")
        path = os.path.join(self.tmp, "c.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        cfg = load_config(path)
        store = Store(os.path.join(self.tmp, "db.sqlite3"))
        mon = Monitor(cfg, store, lambda t, k, m: self.msgs.append((k, m, t)))
        return mon

    def poll(self, mon, accepted, hr=1000.0):
        self.t += 60
        readings = []
        for i, acc in enumerate(accepted):
            r = Reading(f"M{i}", "axeos", f"192.168.1.{10 + i}", ok=True)
            r.hashrate_ghs = r.hashrate_now_ghs = hr
            r.temp_c, r.vr_temp_c, r.accepted, r.power_w = 60, 50, acc, 15.0
            readings.append(r)
        mon.process(readings, self.t)

    def kinds(self):
        return [k for k, _, _ in self.msgs]

    def test_six_miners_stalling_together_one_fleet_alert(self):
        mon = self.build(6)
        frozen = [1] * 6
        self.poll(mon, frozen)
        for _ in range(19):
            self.poll(mon, frozen)
        self.assertFalse(any(k.startswith("shares_stall") for k in self.kinds()))
        self.poll(mon, frozen)
        self.assertEqual(self.kinds(), ["shares_stalled_fleet"])
        text = self.msgs[-1][2]
        self.assertIn("MANY MINERS NOT SUBMITTING", text)
        self.assertIn("A shared cause is likely: pool, Farm Proxy, node or network.", text)
        for i in range(6):
            self.assertIn(f"M{i}", text)
        self.assertIsNone(self.msgs[-1][1])
        self.poll(mon, frozen)
        self.assertEqual(self.kinds(), ["shares_stalled_fleet"])

    def test_single_stalled_miner_gets_an_individual_alert(self):
        mon = self.build(6)
        for minute in range(21):
            accepted = [1 if i == 0 else minute + 1 for i in range(6)]
            self.poll(mon, accepted)
        self.assertEqual(self.kinds(), ["shares_stalled"])
        self.assertEqual(self.msgs[-1][1], "M0")
        self.assertIn("HASHING BUT NOT SUBMITTING: M0", self.msgs[-1][2])
        self.assertNotIn("MANY MINERS", self.msgs[-1][2])

    def test_two_stalled_miners_stay_individual(self):
        mon = self.build(6)
        for minute in range(21):
            accepted = [1 if i < 2 else minute + 1 for i in range(6)]
            self.poll(mon, accepted)
        self.assertEqual(self.kinds().count("shares_stalled"), 2)
        self.assertNotIn("shares_stalled_fleet", self.kinds())


class AdaptiveStallTests(unittest.TestCase):
    """Solo-pool difficulty, not a fixed 20 minutes, decides the stall window."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = 1_700_000_000.0
        self.msgs = []

    def monitor(self, extra="", db="db.sqlite3"):
        path = os.path.join(self.tmp, "c.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "poll_interval_seconds: 60\n"
                "network: {enabled: false}\n"
                "miners:\n"
                "  - {name: Bitaxe-82, type: axeos, host: miner.local}\n"
                + extra
            )
        cfg = load_config(path)
        store = Store(os.path.join(self.tmp, db))
        mon = Monitor(cfg, store, lambda t, k, m: self.msgs.append((k, m, t)))
        return mon, store, cfg

    def kinds(self):
        return [k for k, _, _ in self.msgs]

    def reading(self, acc=9, hr=640.0, diff=1_000_000):
        r = Reading("Bitaxe-82", "axeos", "miner.local", ok=True)
        r.hashrate_ghs = r.hashrate_now_ghs = hr
        r.temp_c, r.vr_temp_c, r.accepted, r.power_w = 60, 50, acc, 15.0
        r.pool_diff = diff
        return r

    def step(self, mon, reading, dt=60, extra=None):
        self.t += dt
        batch = [reading] if extra is None else [reading, extra]
        mon.process(batch, self.t)

    def test_expected_interval_matches_the_share_formula(self):
        # 640 GH/s at difficulty 1,000,000 is a bit under 2 hours per share.
        interval = expected_share_interval_s(1_000_000, 640)
        self.assertAlmostEqual(interval, 1_000_000 * 2 ** 32 / (640 * 1e9))
        self.assertAlmostEqual(interval / 60, 111.85, delta=0.1)
        self.assertIsNone(expected_share_interval_s(0, 640))
        self.assertIsNone(expected_share_interval_s(1_000_000, 0))

    def test_bitaxe_solo_diff_waits_for_the_adaptive_window(self):
        mon, _, cfg = self.monitor()
        self.assertEqual(cfg["thresholds"]["shares_stall_factor"], 6)
        self.assertEqual(cfg["thresholds"]["shares_stall_cap_hours"], 12)
        self.assertEqual(cfg["thresholds"]["shares_stall_fallback_difficulty"], 1_000_000)
        r = self.reading()
        window = 6 * expected_share_interval_s(1_000_000, 640)
        self.assertLess(window, 12 * 3600)  # this miner is under the cap
        self.step(mon, r)
        self.step(mon, r, dt=20 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, r, dt=40 * 60)  # 60 minutes frozen
        self.assertNotIn("shares_stalled", self.kinds())
        # A new share restarts the clock. Another hour is still not a stall.
        r = self.reading(acc=11)
        self.step(mon, r, dt=60)
        self.step(mon, r, dt=60 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        frozen = 60 * 60
        self.step(mon, r, dt=window - frozen - 1)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, r, dt=2)
        self.assertEqual(self.kinds(), ["shares_stalled"])
        self.assertIn("HASHING BUT NOT SUBMITTING: Bitaxe-82", self.msgs[-1][2])
        self.assertIn("stuck at 11", self.msgs[-1][2])

    def test_counter_reset_does_not_alert(self):
        mon, store, _ = self.monitor()
        r = self.reading(acc=9)
        self.step(mon, r)
        self.step(mon, r, dt=10 * 3600)  # still inside the ~11.2 h window
        self.assertNotIn("shares_stalled", self.kinds())
        r = self.reading(acc=2)  # reboot / reconnect drops the counter
        self.step(mon, r, dt=60)
        # 10 more hours. Without a reset this would be ~20 h and past the cap.
        self.step(mon, r, dt=10 * 3600)
        self.assertNotIn("shares_stalled", self.kinds())
        self.assertFalse(store.get("state:Bitaxe-82").get("stall_alerted"))

    def test_unknown_difficulty_uses_fallback(self):
        mon, _, cfg = self.monitor(
            "thresholds: {shares_stall_fallback_difficulty: 2000000}\n")
        self.assertEqual(cfg["thresholds"]["shares_stall_fallback_difficulty"], 2_000_000)
        r = self.reading(diff=None)
        self.assertIsNone(r.pool_diff)
        window = 6 * expected_share_interval_s(2_000_000, 640)
        reported = 6 * expected_share_interval_s(1_000_000, 640)
        self.step(mon, r)
        self.step(mon, r, dt=20 * 60)
        self.step(mon, r, dt=40 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        # The 1,000,000 window would already have fired. The fallback has not.
        self.step(mon, r, dt=reported - 60 * 60 + 60)
        self.assertNotIn("shares_stalled", self.kinds())
        frozen = reported + 60
        self.step(mon, r, dt=window - frozen)
        self.assertEqual(self.kinds(), ["shares_stalled"])

    def test_high_hashrate_stall_still_alerts_at_the_floor(self):
        # 200 TH/s at difficulty 1,000,000 expects a share every ~21 s.
        # 6 intervals is about 2 minutes, so the 20 minute floor is the window.
        mon, _, _ = self.monitor()
        interval = expected_share_interval_s(1_000_000, 200_000)
        self.assertLess(6 * interval, 20 * 60)
        r = self.reading(hr=200_000, acc=40)
        self.step(mon, r)
        self.step(mon, r, dt=19 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, r, dt=60)
        self.assertEqual(self.kinds(), ["shares_stalled"])
        # The same hashrate with no reported difficulty still uses the floor,
        # because the 1,000,000 fallback interval is only a few minutes.
        self.msgs.clear()
        mon, _, _ = self.monitor(db="db-fallback.sqlite3")
        r = self.reading(hr=200_000, acc=40, diff=None)
        self.step(mon, r)
        self.step(mon, r, dt=19 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, r, dt=60)
        self.assertEqual(self.kinds(), ["shares_stalled"])

    def test_no_stall_while_farm_proxy_is_down(self):
        mon, store, _ = self.monitor("farm_proxy: {enabled: true}\n")
        store.set("fp_state", {"unreach_alerted": True})
        r = self.reading(hr=200_000, acc=4, diff=1)
        self.step(mon, r)
        self.step(mon, r, dt=30 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        store.set("fp_state", {"up_alerted": True})
        self.step(mon, r, dt=30 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        store.set("fp_state", {})
        self.step(mon, r, dt=19 * 60)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, r, dt=60)
        self.assertEqual(self.kinds(), ["shares_stalled"])

    def test_no_stall_while_pool_port_is_down(self):
        mon, _, _ = self.monitor()
        miner = self.reading(hr=200_000, acc=4, diff=1)
        pool = Reading("Local pool", "stratum", "pool.local", ok=False)
        pool.error = "closed"
        for _ in range(3):
            self.step(mon, miner, extra=pool)
        self.assertIn("offline", self.kinds())
        for _ in range(25):
            self.step(mon, miner, extra=pool)
        self.assertNotIn("shares_stalled", self.kinds())
        pool.ok = True
        self.step(mon, miner, extra=pool)
        self.assertIn("recovered", self.kinds())
        # The outage does not count. 18 more minutes plus the recovery minute
        # is still under the 20 minute floor.
        for _ in range(18):
            self.step(mon, miner, extra=pool)
        self.assertNotIn("shares_stalled", self.kinds())
        self.step(mon, miner, extra=pool)
        self.assertIn("shares_stalled", self.kinds())


if __name__ == "__main__":
    unittest.main()
