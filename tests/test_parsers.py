import json
import os
import unittest

from app.collectors import (Reading, looks_like_mujina_miner, parse_avalon, parse_axeos, parse_braiins,
                            parse_cgminer_json, parse_cgminer_summary, parse_diff, parse_mm_string,
                            parse_mujina)
from app.format import fmt_asic_temp

S = os.path.join(os.path.dirname(__file__), "samples")


def load(name):
    with open(os.path.join(S, name), "r", encoding="utf-8") as fh:
        txt = fh.read()
    return parse_cgminer_json(txt) if name.endswith(".txt") else json.loads(txt)


class ParserTests(unittest.TestCase):
    def test_parse_diff(self):
        self.assertEqual(parse_diff(1234), 1234.0)
        self.assertAlmostEqual(parse_diff("4.29G"), 4.29e9)
        self.assertAlmostEqual(parse_diff("1.2 M"), 1.2e6)
        self.assertAlmostEqual(parse_diff("12k"), 12e3)
        self.assertIsNone(parse_diff("n/a"))
        self.assertIsNone(parse_diff(None))

    def test_axeos_full(self):
        r = parse_axeos(load("axeos_info.json"), Reading("b", "axeos", "x"))
        self.assertTrue(r.ok)
        # Smoothed window (hashRate_10m), not the instantaneous hashRate.
        self.assertAlmostEqual(r.hashrate_ghs, 1170.3)
        self.assertAlmostEqual(r.hashrate_now_ghs, 1150.1)
        self.assertEqual(r.expected_ghs, 1176.0)
        self.assertEqual(r.temp_c, 61.25)
        self.assertEqual(r.asic_temps, [61.25])  # temp2: 0 is not a second chip
        self.assertEqual(r.vr_temp_c, 52)
        self.assertEqual(r.fan_rpm, 4210)
        self.assertEqual(r.power_w, 17.8)
        self.assertEqual(r.accepted, 10234)
        self.assertEqual(r.rejected, 12)
        self.assertEqual(r.best_diff, 4291234567)
        self.assertEqual(r.uptime_s, 86400)
        self.assertEqual(r.model, "Gamma")
        self.assertEqual(r.extra["network_difficulty"], 136039872848261)

    def test_axeos_legacy_missing_fields(self):
        r = parse_axeos(load("axeos_legacy.json"), Reading("b", "axeos", "x"))
        self.assertTrue(r.ok)
        self.assertEqual(r.temp_c, 58)          # no temp2 key on old firmware
        self.assertEqual(r.asic_temps, [58.0])
        self.assertIsNone(r.vr_temp_c)          # 0 = no sensor
        self.assertIsNone(r.expected_ghs)       # absent
        self.assertAlmostEqual(r.best_diff, 4.29e9)  # string with suffix
        self.assertEqual(r.accepted, 88)        # numeric string
        self.assertAlmostEqual(r.hashrate_ghs, 512.3)  # only instantaneous field, GH/s
        self.assertAlmostEqual(r.hashrate_now_ghs, 512.3)

    def test_axeos_empty(self):
        r = parse_axeos({}, Reading("b", "axeos", "x"))
        self.assertTrue(r.ok)
        self.assertIsNone(r.hashrate_ghs)
        self.assertIsNone(r.temp_c)
        self.assertEqual(r.asic_temps, [])

    def test_nerdqaxe(self):
        r = parse_axeos(load("nerdqaxe_info.json"), Reading("n", "nerdqaxe", "x"))
        self.assertAlmostEqual(r.hashrate_ghs, 4812.7)
        self.assertAlmostEqual(r.best_diff, 12.3e9)
        self.assertEqual(r.temp_c, 63.5)
        self.assertEqual(r.asic_temps, [63.5])  # no second ASIC temp reported
        self.assertEqual(r.vr_temp_c, 58)

    def test_axeos_dual_asic_hottest(self):
        r = parse_axeos({"temp": 49.9, "temp2": 59.8, "vrTemp": 75}, Reading("b", "axeos", "x"))
        self.assertEqual(r.asic_temps, [49.9, 59.8])
        self.assertEqual(r.temp_c, 59.8)
        self.assertEqual(r.vr_temp_c, 75)
        hotter_first = parse_axeos({"temp": 68.2, "temp2": 51.0}, Reading("b", "axeos", "x"))
        self.assertEqual(hotter_first.asic_temps, [68.2, 51.0])
        self.assertEqual(hotter_first.temp_c, 68.2)

    def test_axeos_second_temp_absent(self):
        for extra in ({}, {"temp2": None}, {"temp2": 0}, {"temp2": -1}, {"temp2": ""}):
            r = parse_axeos({"temp": 61.25, "vrTemp": 52, **extra}, Reading("b", "axeos", "x"))
            self.assertEqual(r.temp_c, 61.25, extra)
            self.assertEqual(r.asic_temps, [61.25], extra)

    def test_axeos_temp_only_on_second_sensor(self):
        r = parse_axeos({"temp": 0, "temp2": 59.8}, Reading("b", "axeos", "x"))
        self.assertEqual(r.asic_temps, [59.8])
        self.assertEqual(r.temp_c, 59.8)

    def test_axeos_asic_temps_list(self):
        # Per-chip list wins over the scalar average in `temp`.
        r = parse_axeos({"temp": 60, "temp2": 61, "asicTemps": [49.9, 59.8, 70.2]},
                        Reading("b", "axeos", "x"))
        self.assertEqual(r.asic_temps, [49.9, 59.8, 70.2])
        self.assertEqual(r.temp_c, 70.2)
        fallback = parse_axeos({"temp": 61.25, "temp2": 0, "asicTemps": [-1, 0, None]},
                               Reading("b", "axeos", "x"))
        self.assertEqual(fallback.temp_c, 61.25)
        self.assertEqual(fallback.asic_temps, [61.25])
        triple = parse_axeos({"temp": 40, "temp2": 0, "temp3": 80}, Reading("b", "axeos", "x"))
        self.assertEqual(triple.asic_temps, [40.0, 80.0])
        self.assertEqual(triple.temp_c, 80.0)

    def test_axeos_prefers_smoothed_window_over_instant_spike(self):
        # Higher-hashrate Bitaxe: UI 10m/1h stay near expected while hashRate
        # spikes ~100x (AxeOS register overflow). The stored average must follow
        # the window, which is what the AxeOS UI shows as the 10m average.
        r = parse_axeos({
            "hashRate": 429760,          # ~97.6x expected; would display as 429.76 TH/s
            "hashRate_1m": 4430,
            "hashRate_10m": 4430,
            "hashRate_1h": 4402,
            "expectedHashrate": 4402,
        }, Reading("b", "axeos", "x"))
        self.assertAlmostEqual(r.expected_ghs, 4402)
        self.assertAlmostEqual(r.hashrate_ghs, 4430)
        self.assertAlmostEqual(r.hashrate_now_ghs, 4430)
        self.assertLess(r.hashrate_ghs, 10_000)

    def test_axeos_scales_all_windows_when_unit_is_100x(self):
        # Same scale on every field: expected stays GH/s, measured fields are
        # 100x (register scale or a firmware that did not divide down to GH/s).
        r = parse_axeos({
            "hashRate": 429760,
            "hashRate_1m": 443000,
            "hashRate_10m": 443000,
            "hashRate_1h": 440200,
            "expectedHashrate": 4402,
        }, Reading("b", "axeos", "x"))
        self.assertAlmostEqual(r.hashrate_ghs, 4430)
        self.assertAlmostEqual(r.hashrate_now_ghs, 4430)

    def test_axeos_scales_megahash_and_rawhash_reports(self):
        base = {"expectedHashrate": 1176}
        mhs = parse_axeos({**base, "hashRate": 1176 * 1_000, "hashRate_10m": 1176 * 1_000},
                          Reading("b", "axeos", "x"))
        self.assertAlmostEqual(mhs.hashrate_ghs, 1176)
        raw = parse_axeos({**base, "hashRate": 1176 * 1_000_000_000},
                          Reading("b", "axeos", "x"))
        self.assertAlmostEqual(raw.hashrate_ghs, 1176)

    def test_axeos_drops_non_unit_spike_and_keeps_a_real_stall(self):
        spiked = parse_axeos({
            "hashRate": 4402 * 50,       # 50x is not a clean unit factor
            "expectedHashrate": 4402,
        }, Reading("b", "axeos", "x"))
        self.assertIsNone(spiked.hashrate_ghs)
        # A lone instantaneous reading at a clean 100x is scaled, not dropped.
        scaled = parse_axeos({"hashRate": 429760, "expectedHashrate": 4402},
                             Reading("b", "axeos", "x"))
        self.assertAlmostEqual(scaled.hashrate_ghs, 4297.6)
        stalled = parse_axeos({
            "hashRate": 400,             # ~9% of expected: real underperformance
            "hashRate_1m": 400,
            "expectedHashrate": 4402,
        }, Reading("b", "axeos", "x"))
        self.assertAlmostEqual(stalled.hashrate_ghs, 400)
        self.assertAlmostEqual(stalled.hashrate_now_ghs, 400)
        zero = parse_axeos({"hashRate": 0, "hashRate_1m": 0, "expectedHashrate": 4402},
                           Reading("b", "axeos", "x"))
        self.assertEqual(zero.hashrate_ghs, 0.0)
        self.assertEqual(zero.hashrate_now_ghs, 0.0)

    def test_nerdos_expected_from_clock_when_field_missing(self):
        # NerdOS omits expectedHashrate. 500 MHz * 800 cores * 4 ASICs / 1000 = 1600 GH/s.
        common = {"frequency": 500, "smallCoreCount": 800, "asicCount": 4}
        scaled = parse_axeos({**common, "hashRate": 160_000, "hashRate_10m": 160_000},
                             Reading("n", "nerdqaxe", "x"))
        self.assertAlmostEqual(scaled.expected_ghs, 1600)
        self.assertAlmostEqual(scaled.hashrate_ghs, 1600)
        normal = parse_axeos({**common, "hashRate": 1580}, Reading("n", "nerdqaxe", "x"))
        self.assertAlmostEqual(normal.hashrate_ghs, 1580)
        # No asicCount: do not invent an expected rate and do not rescale.
        untouched = parse_axeos({"frequency": 500, "smallCoreCount": 800, "hashRate": 1600},
                                Reading("n", "nerdqaxe", "x"))
        self.assertIsNone(untouched.expected_ghs)
        self.assertAlmostEqual(untouched.hashrate_ghs, 1600)

    def test_axeos_pool_difficulty_ignores_asic_and_suggested(self):
        r = parse_axeos({
            "hashRate": 640,
            "sharesAccepted": 9,
            "poolDifficulty": "1M",
            "asicDifficulty": 512,
            "stratumSuggestedDifficulty": 1000,
        }, Reading("b", "axeos", "miner"))
        self.assertEqual(r.pool_diff, 1_000_000)
        self.assertEqual(r.accepted, 9)
        missing = parse_axeos({
            "hashRate": 640,
            "sharesAccepted": 9,
            "asicDifficulty": 512,
            "stratumSuggestedDifficulty": 1000,
        }, Reading("b", "axeos", "miner"))
        self.assertIsNone(missing.pool_diff)
        zero = parse_axeos({"poolDifficulty": 0, "hashRate": 640}, Reading("b", "axeos", "miner"))
        self.assertIsNone(zero.pool_diff)

    def test_cgminer_and_avalon_pool_difficulty_fields(self):
        summary = parse_cgminer_summary(
            {"SUMMARY": [{"MHS 1m": 1000, "Accepted": 3, "Pool Difficulty": 2048,
                          "Difficulty Accepted": 99999}]},
            Reading("b", "braiins", "miner"))
        self.assertEqual(summary.pool_diff, 2048)
        self.assertEqual(summary.accepted, 3)
        no_field = parse_cgminer_summary(
            {"SUMMARY": [{"MHS 1m": 1000, "Accepted": 3, "Difficulty Accepted": 99999}]},
            Reading("b", "braiins", "miner"))
        self.assertIsNone(no_field.pool_diff)
        estats = {"STATS": [{"MM ID0": "GHSspd[4000] Diff[1.5M] TMax[70]"}]}
        avalon = parse_avalon(None, estats, Reading("a", "avalon", "miner"))
        self.assertEqual(avalon.pool_diff, 1_500_000)

    def test_fmt_asic_temp(self):
        self.assertEqual(fmt_asic_temp(61.25, [61.25]), "61°C")
        self.assertEqual(fmt_asic_temp(61.25, []), "61°C")
        self.assertEqual(fmt_asic_temp(None, []), "n/a")
        self.assertEqual(fmt_asic_temp(59.8, [49.9, 59.8]), "ASIC 50/60°C")
        self.assertEqual(fmt_asic_temp(70.2, [49.9, 59.8, 70.2]), "ASIC 50/60/70°C")

    def test_mm_string(self):
        d = parse_mm_string("Temp[44] TAvg[90] PS[0 0 0 4 2775 125 340] SYSTEMSTATU[Work: In Work, Hash Board: 1]")
        self.assertEqual(d["Temp"], "44")
        self.assertEqual(d["PS"], "0 0 0 4 2775 125 340")
        self.assertEqual(d["SYSTEMSTATU"], "Work: In Work, Hash Board: 1")

    def test_malformed_cgminer_json(self):
        d = load("avalon_nano3s_estats.txt")   # '}{' bug + trailing NUL
        self.assertEqual(len(d["STATS"]), 2)

    def test_avalon_nano3s(self):
        r = parse_avalon(load("avalon_nano3s_summary.json"), load("avalon_nano3s_estats.txt"),
                         Reading("a", "avalon", "x"))
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.hashrate_ghs, 4144.11499, places=3)   # MHS 1m / 1000
        self.assertAlmostEqual(r.hashrate_now_ghs, 4218.70)            # GHSspd
        self.assertAlmostEqual(r.expected_ghs, 4268.88)
        self.assertEqual(r.temp_c, 94)       # TMax
        self.assertEqual(r.asic_temps, [])   # Avalon has no AxeOS temp2
        self.assertEqual(r.ambient_c, 44)    # Temp
        self.assertEqual(r.fan_rpm, 5130)
        self.assertEqual(r.power_w, 340)     # PS[-1] (pyasic uses PS[6]) - UNVERIFIED meaning
        self.assertEqual(r.accepted, 785)
        self.assertEqual(r.best_diff, 6753407)
        self.assertEqual(r.uptime_s, 23241)

    def test_avalon_q_estats_only(self):
        r = parse_avalon(None, load("avalon_q_estats.json"), Reading("q", "avalon", "x"))
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.hashrate_ghs, 42841.72)
        self.assertEqual(r.temp_c, 71)
        self.assertEqual(r.asic_temps, [])
        self.assertEqual(r.ambient_c, 28)    # ITemp
        self.assertEqual(r.fan_rpm, 1253)
        self.assertEqual(r.power_w, 847)
        self.assertIn("In Work", r.extra["system_status"])
        self.assertIsNone(r.accepted)

    def test_braiins(self):
        r = parse_braiins(load("braiins_summary.json"), load("braiins_temps.json"),
                          load("braiins_fans.json"), load("braiins_tunerstatus.json"),
                          Reading("bmm", "braiins", "x"))
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.hashrate_ghs, 1010.0)
        self.assertEqual(r.temp_c, 108.9375)
        self.assertEqual(r.asic_temps, [])
        self.assertEqual(r.board_temp_c, 85.875)
        self.assertEqual(r.fan_rpm, 5340)
        self.assertEqual(r.power_w, 1419)
        self.assertEqual(r.accepted, 4321)

    def test_braiins_summary_only(self):
        r = parse_braiins(load("braiins_summary.json"), None, None, None, Reading("bmm", "braiins", "x"))
        self.assertTrue(r.ok)
        self.assertIsNone(r.temp_c)
        self.assertIsNone(r.power_w)

    def test_mujina_miner_only(self):
        miner = load("mujina_miner.json")
        self.assertTrue(looks_like_mujina_miner(miner))
        r = parse_mujina(miner, None, Reading("a", "avalon", "x"))
        self.assertTrue(r.ok)
        self.assertTrue(r.stats_available)
        # Thread sum (3.74 TH/s), not the inflated top-level miner.hashrate.
        self.assertAlmostEqual(r.hashrate_ghs, 3740.0)
        self.assertAlmostEqual(r.hashrate_now_ghs, 3740.0)
        self.assertEqual(r.temp_c, 52.0)
        self.assertEqual(r.ambient_c, 40.3)
        self.assertEqual(r.fan_rpm, 2430)
        self.assertIsNone(r.power_w)          # 0 W is "sensor not reporting"
        self.assertEqual(r.uptime_s, 720)
        self.assertEqual(r.model, "Avalon Nano 3S")
        self.assertEqual(r.extra["firmware"], "mujina")
        self.assertEqual(r.extra["shares_submitted"], 20)
        self.assertIsNone(r.accepted)         # accepted/rejected live on /nano3s-detail
        self.assertEqual(r.pool_diff, 1024)   # sources[].difficulty
        self.assertIsNone(r.expected_ghs)

    def test_mujina_with_nano3s_detail(self):
        r = parse_mujina(load("mujina_miner.json"), load("mujina_nano3s_detail.json"),
                         Reading("a", "avalon", "x"))
        self.assertAlmostEqual(r.hashrate_ghs, 3740)     # ghsspd
        self.assertEqual(r.expected_ghs, 3670)           # ghsmm nameplate
        self.assertEqual(r.asic_temps, [])               # 12-chip list omitted from /status
        self.assertEqual(r.temp_c, 58.4)                 # hottest chip
        self.assertEqual(r.ambient_c, 40.3)
        self.assertEqual(r.accepted, 20)
        self.assertEqual(r.rejected, 0)
        self.assertEqual(r.best_diff, 65536)
        self.assertEqual(r.pool_diff, 1024)              # detail difficulty, not best share
        self.assertIsNone(r.power_w)                     # ina_power_w is 0
        self.assertAlmostEqual(r.extra["fail_rate_pct"], 1.44)
        self.assertIsNone(r.note)

    def test_mujina_zero_hashrate_is_kept(self):
        r = parse_mujina({"uptime_secs": 10, "hashrate": 0, "boards": [
            {"name": "nano3s", "threads": [{"name": "chain0", "hashrate": 0, "is_active": True}],
             "temperatures": [], "fans": [], "powers": []}
        ]}, {"ghsspd": 0, "ghsmm": 3670}, Reading("a", "mujina", "x"))
        self.assertEqual(r.hashrate_ghs, 0.0)
        self.assertEqual(r.hashrate_now_ghs, 0.0)
        self.assertEqual(r.expected_ghs, 3670)

    def test_mujina_paused_and_power(self):
        miner = {"uptime_secs": 5, "paused": True, "boards": [{
            "name": "nano3s", "model": "Avalon Nano 3S",
            "threads": [{"hashrate": 1_000_000_000, "is_active": False}],
            "temperatures": [{"name": "asic", "temperature_c": 40}],
            "fans": [{"rpm": 1000}],
            "powers": [{"name": "core", "power_w": 65.5}],
        }]}
        r = parse_mujina(miner, {"ina_power_w": 70.2, "paused": True, "shares_accepted": 1,
                                 "shares_rejected": 0, "best_share_diff": 0},
                         Reading("a", "mujina", "x"))
        self.assertEqual(r.note, "paused")
        self.assertAlmostEqual(r.power_w, 70.2)   # INA reading wins when present
        self.assertIsNone(r.best_diff)            # 0 is not a real best share
        self.assertEqual(r.accepted, 1)

    def test_looks_like_mujina_rejects_other_json(self):
        self.assertFalse(looks_like_mujina_miner({}))
        self.assertFalse(looks_like_mujina_miner({"uptime_secs": 1}))
        self.assertFalse(looks_like_mujina_miner(load("axeos_info.json")))


if __name__ == "__main__":
    unittest.main()
