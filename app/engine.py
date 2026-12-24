"""Alert engine: turns successive readings into deduplicated alerts.

Per-miner state is persisted in SQLite (kv 'state:<miner>') so restarts don't
re-send alerts that were already delivered.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from .collectors import (HASHRATE_MEDIAN_FACTOR, HASHRATE_MEDIAN_MIN_SAMPLES,
                          normalize_high_hashrate)
from .config import miner_thresholds
from .format import fmt_dur, fmt_hr, fmt_diff, fmt_temp
from .ntfy import (msg_best_share, msg_cooled, msg_hashrate_drop, msg_hashrate_ok,
                   msg_offline, msg_overheat, msg_recovered, msg_shares_ok,
                   msg_shares_stalled, msg_shares_stalled_fleet)

log = logging.getLogger("engine")

# Share-stall window. The floor (default 20 min) still catches a fast miner.
# Solo pools assign a high share difficulty, so the wait is also N times the
# expected interval: difficulty * 2^32 / hashrate. A learned gap can only make
# that wait longer. The cap keeps a real stall from waiting for days.
# New keys are written into the existing per-miner state blob — no migration.
_SHARE_GAP_ALPHA = 0.3
_SHARE_GAP_FACTOR = 8.0
_FLEET_WINDOW_S = 15 * 60.0
_FLEET_MIN_COUNT = 3
_FLEET_MIN_FRACTION = 0.25
_FLEET_STATE_KEY = "stall_fleet"


def expected_share_interval_s(pool_difficulty: float | None, hashrate_ghs: float | None) -> float | None:
    """Mean seconds between shares: pool_difficulty * 2^32 / hashrate (H/s)."""
    if pool_difficulty is None or hashrate_ghs is None:
        return None
    try:
        diff = float(pool_difficulty)
        hr = float(hashrate_ghs)
    except (TypeError, ValueError):
        return None
    if diff <= 0 or hr <= 0:
        return None
    return diff * (2 ** 32) / (hr * 1e9)


def _reading_pool_diff(reading) -> float | None:
    if reading is None:
        return None
    try:
        diff = float(getattr(reading, "pool_diff", None))
    except (TypeError, ValueError):
        return None
    return diff if diff > 0 else None


def _positive_hashrate_ghs(reading) -> float | None:
    """Smoothed GH/s when the miner is hashing, else the short window."""
    if reading is None:
        return None
    smoothed = getattr(reading, "hashrate_ghs", None)
    if smoothed is not None and smoothed > 0:
        return float(smoothed)
    short = getattr(reading, "hashrate_now_ghs", None)
    if short is not None and short > 0:
        return float(short)
    return None


class Monitor:
    def __init__(self, cfg: dict, store, notify: Callable[[str, str, str | None], None],
                 phone: Callable[[str, str, str | None], None] | None = None):
        self.cfg = cfg
        self.store = store
        self.notify = notify
        self.phone = phone
        self.miners = {m["name"]: m for m in cfg["miners"]}
        self.states: dict[str, dict] = {}
        self._pool_down = False

    # ------------------------------------------------------------ state
    def state(self, name: str) -> dict:
        if name not in self.states:
            self.states[name] = self.store.get(f"state:{name}", {}) or {}
        return self.states[name]

    def save(self, name: str) -> None:
        self.store.set(f"state:{name}", self.states[name])

    def _send(self, now: float, miner: str | None, kind: str, text: str,
              phone_text: str | None = None) -> None:
        log.info("ALERT [%s] %s: %s", kind, miner, text.replace("\n", " | "))
        self.store.log_alert(now, miner, kind, text)
        self.notify(text, kind, miner)
        # Phone text is built without the host. A ntfy failure must not undo Telegram.
        if phone_text and self.phone:
            try:
                self.phone(phone_text, kind, miner)
            except Exception:  # noqa: BLE001
                log.warning("phone push hook failed for kind=%s", kind)

    # ------------------------------------------------------------ main
    def process(self, readings, now: float | None = None, sample_readings=None) -> None:
        now = time.time() if now is None else now
        self._pool_down = self._pool_or_proxy_down(readings)
        # Alerts use the raw poll. History can keep the last good reading for a
        # miner that missed this poll but is not yet confirmed offline, so one
        # slow ESP32 reply does not cut the daily uptime.
        samples = readings if sample_readings is None else sample_readings
        for r in readings:
            self._guard_hashrate(r, now)
        if samples is not readings:
            for r in samples:
                self._guard_hashrate(r, now)
        for r in samples:
            self.store.add_sample(now, r)
        for r in readings:
            m = self.miners.get(r.name, {"name": r.name, "type": r.kind, "host": r.host})
            st = self.state(r.name)
            try:
                self._offline(r, m, st, now)
                if r.ok and r.stats_available:
                    self._temps(r, m, st, now)
                    self._hashrate(r, m, st, now)
                    self._shares(r, m, st, now)
                    self._best(r, m, st, now)
                elif not r.ok:
                    st.pop("drop_since", None)
            except Exception:  # noqa: BLE001
                log.exception("alert evaluation failed for %s", r.name)
            self.save(r.name)
        try:
            self._flush_share_stalls(now)
        except Exception:  # noqa: BLE001
            log.exception("share-stall flush failed")

    # ------------------------------------------------------------ offline
    def _offline(self, r, m, st, now):
        need = int(self.cfg["thresholds"]["offline_after_failed_polls"])
        label = f"{r.name} ({r.host})"
        if r.ok:
            if st.get("offline_alerted"):
                down = now - st.get("offline_since", now)
                self._send(now, r.name, "recovered",
                           f"✅ BACK ONLINE: {label} is responding again (down ~{fmt_dur(down)}).",
                           msg_recovered(r.name, down))
            st["fail_count"] = 0
            st["offline_alerted"] = False
            st.pop("offline_since", None)
            st["last_ok"] = now
            return
        st["fail_count"] = int(st.get("fail_count", 0)) + 1
        if st["fail_count"] == 1:
            st["offline_since"] = now
        if st["fail_count"] >= need and not st.get("offline_alerted"):
            last = st.get("last_ok")
            seen = f" Last seen {fmt_dur(now - last)} ago." if last else ""
            what = "Pool port is not accepting connections" if r.kind == "stratum" else "Not responding"
            self._send(now, r.name, "offline",
                       f"🔴 OFFLINE: {label}\n{what} for {st['fail_count']} polls in a row.{seen}\n"
                       f"Error: {r.error or 'unknown'}",
                       msg_offline(r.name, st["fail_count"], r.kind == "stratum"))
            st["offline_alerted"] = True

    # ------------------------------------------------------------ temps
    def _temps(self, r, m, st, now):
        th = miner_thresholds(self.cfg, m)
        cooldown = float(th["overheat_cooldown_minutes"]) * 60
        margin = float(th["temp_recovery_margin_c"])
        checks = [("asic", r.temp_c, th["temp_max_c"], "ASIC/chip temp")]
        if r.vr_temp_c is not None:
            checks.append(("vr", r.vr_temp_c, th["vr_temp_max_c"], "VR (voltage regulator) temp"))
        for key, val, limit, label in checks:
            if val is None:
                continue
            shown = _temp_text(r, key, val)
            k_last, k_hot = f"hot_{key}_last_alert", f"hot_{key}_active"
            if val > limit:
                if now - float(st.get(k_last, 0)) >= cooldown:
                    again = " (still hot)" if st.get(k_hot) else ""
                    self._send(now, r.name, f"overheat_{key}",
                               f"🔥 OVERHEAT{again}: {r.name} ({r.host})\n{label} {shown} "
                               f"> limit {fmt_temp(limit)}. Check airflow / fan ({_fan(r)}).",
                               msg_overheat(r.name, label, shown, limit, bool(st.get(k_hot))))
                    st[k_last] = now
                st[k_hot] = True
            elif st.get(k_hot) and val <= limit - margin:
                self._send(now, r.name, f"cooled_{key}",
                           f"🧊 Temp OK again: {r.name} {label} {shown}.",
                           msg_cooled(r.name, label, shown))
                st[k_hot] = False

    # ------------------------------------------------------------ hashrate guard
    def _guard_hashrate(self, r, now):
        """Drop a sample that cannot be this miner's real hashrate.

        Expected-hashrate scaling happens in the AxeOS parser. This pass
        repeats it for every miner that reports an expected rate (Avalon
        GHSmm included), then rejects anything still more than
        HASHRATE_MEDIAN_FACTOR above the miner's own recent median. The
        median guard stays disarmed until HASHRATE_MEDIAN_MIN_SAMPLES good
        points exist, so a startup ramp is not treated as the baseline and
        then used to reject full speed.
        """
        if not r.ok:
            return
        r.hashrate_ghs = normalize_high_hashrate(r.hashrate_ghs, r.expected_ghs)
        r.hashrate_now_ghs = normalize_high_hashrate(r.hashrate_now_ghs, r.expected_ghs)
        if r.hashrate_now_ghs is None:
            r.hashrate_now_ghs = r.hashrate_ghs
        since = now - float(self.cfg["thresholds"]["hashrate_baseline_hours"]) * 3600
        median, n = self.store.hashrate_median(r.name, since)
        if not median or n < HASHRATE_MEDIAN_MIN_SAMPLES:
            return
        cap = median * HASHRATE_MEDIAN_FACTOR

        def clip(value, label):
            if value is not None and value > cap:
                log.warning("%s: dropped %s hashrate %.4g GH/s (>%.0fx median %.4g GH/s)",
                            r.name, label, value, HASHRATE_MEDIAN_FACTOR, median)
                return None
            return value

        r.hashrate_ghs = clip(r.hashrate_ghs, "smoothed")
        r.hashrate_now_ghs = clip(r.hashrate_now_ghs, "short-window")

    # ------------------------------------------------------------ hashrate drop
    def _hashrate(self, r, m, st, now):
        th = self.cfg["thresholds"]
        cur = r.hashrate_now_ghs if r.hashrate_now_ghs is not None else r.hashrate_ghs
        if cur is None:
            return
        poll = float(self.cfg["poll_interval_seconds"])
        since = now - float(th["hashrate_baseline_hours"]) * 3600
        median, n = self.store.hashrate_median(r.name, since)
        min_n = max(3, int(float(th["hashrate_baseline_min_minutes"]) * 60 / poll * 0.8))
        if not median or n < min_n:
            return
        limit = median * float(th["hashrate_drop_pct"]) / 100.0
        hold = float(th["hashrate_drop_minutes"]) * 60
        cooldown = float(th["hashrate_alert_cooldown_minutes"]) * 60
        if cur < limit:
            st.setdefault("drop_since", now)
            if (not st.get("drop_alerted") and now - st["drop_since"] >= hold - poll / 2
                    and now - float(st.get("drop_last_alert", 0)) >= cooldown):
                pct = 100.0 * cur / median if median else 0
                self._send(now, r.name, "hashrate_drop",
                           f"📉 HASHRATE DROP: {r.name} ({r.host})\nNow {fmt_hr(cur)} = {pct:.0f}% of its "
                           f"6h median {fmt_hr(median)} for {fmt_dur(now - st['drop_since'])}.",
                           msg_hashrate_drop(r.name, cur, pct, median, now - st["drop_since"]))
                st["drop_alerted"] = True
                st["drop_last_alert"] = now
        else:
            if st.get("drop_alerted"):
                self._send(now, r.name, "hashrate_ok",
                           f"📈 Hashrate recovered: {r.name} at {fmt_hr(cur)} (median {fmt_hr(median)}).",
                           msg_hashrate_ok(r.name, cur, median))
            st.pop("drop_since", None)
            st["drop_alerted"] = False

    # ------------------------------------------------------------ shares stalled
    def _shares(self, r, m, st, now):
        if r.accepted is None:
            return
        last = st.get("last_accepted")
        if last is None or r.accepted != last:
            self._accepted_changed(r, st, now, last)
            return
        if self._pool_down:
            # The pool or farm proxy alert already covers this. Hold the timer
            # so the outage is not counted as a miner stall, and don't learn a
            # share gap from it.
            if not st.get("stall_alerted"):
                st.pop("stall_at", None)
                st.pop("stall_msg", None)
            st["accepted_changed_at"] = now
            st["share_gap_skip"] = True
            return
        window = self._stall_window_s(m, st, r)
        frozen = now - float(st.get("accepted_changed_at", now))
        hashing = (r.hashrate_ghs or 0) > 0 or (r.hashrate_now_ghs or 0) > 0
        if hashing and frozen >= window:
            # Remember the crossing time. The fleet pass decides whether this
            # becomes its own alert or part of one fleet alert.
            st["stall_at"] = float(st.get("stall_at") or now)
            st["stall_msg"] = {
                "host": r.host,
                "accepted": r.accepted,
                "frozen_for": frozen,
                "rate": _stall_rate(r),
                "rejected": _rejected_since(st, r.rejected),
            }
        elif not st.get("stall_alerted"):
            st.pop("stall_at", None)
            st.pop("stall_msg", None)

    def _accepted_changed(self, r, st, now, last):
        """A new accepted count ends a stall. A decrease restarts the timer.

        The interval is a share gap only when the counter went up. A reboot or
        pool switch drops the counter; that jump is not a gap, and the next
        increase is not one either (it includes the downtime).
        """
        if last is not None and r.accepted > last and st.get("stall_alerted"):
            self._send(now, r.name, "shares_ok",
                       f"✅ Shares flowing again: {r.name} (accepted {r.accepted}).",
                       msg_shares_ok(r.name))
        if last is not None and r.accepted > last and not st.get("share_gap_skip"):
            changed = st.get("accepted_changed_at")
            if changed is not None:
                _learn_share_gap(st, now - float(changed))
        if last is not None and r.accepted < last:
            st["share_gap_skip"] = True
        else:
            st.pop("share_gap_skip", None)
        st["last_accepted"] = r.accepted
        st["accepted_changed_at"] = now
        st["rejected_at_accept"] = r.rejected
        st["stall_alerted"] = False
        st.pop("stall_at", None)
        st.pop("stall_msg", None)

    def _pool_or_proxy_down(self, readings) -> bool:
        """True once the pool port or farm proxy is already in its own down alert.

        A single missed poll is not enough: the stratum offline alert waits for
        `offline_after_failed_polls`, and the proxy alert waits out its own timer.
        """
        fp_cfg = self.cfg.get("farm_proxy") or {}
        if fp_cfg.get("enabled"):
            fp = self.store.get("fp_state") or {}
            if fp.get("unreach_alerted") or fp.get("up_alerted"):
                return True
        need = int(self.cfg["thresholds"]["offline_after_failed_polls"])
        for r in readings:
            if getattr(r, "kind", "") != "stratum" or r.ok:
                continue
            st = self.state(r.name)
            fails = int(st.get("fail_count", 0))
            if st.get("offline_alerted") or fails + 1 >= need:
                return True
        return False

    def _stall_window_s(self, miner: dict, st: dict, reading=None) -> float:
        """Per-miner override, otherwise max(floor, N x expected interval), capped.

        Expected interval uses the miner's reported pool difficulty. When that
        field is missing, a fallback difficulty (0 disables it) is used instead.
        A learned share gap can only lengthen the wait.
        """
        override = miner.get("shares_stall_minutes") if isinstance(miner, dict) else None
        if override is not None and override != "":
            return max(0.0, float(override)) * 60.0
        th = self.cfg["thresholds"]
        floor = float(th.get("shares_stall_minutes", 20)) * 60.0
        try:
            factor = float(th.get("shares_stall_factor", 6))
        except (TypeError, ValueError):
            factor = 6.0
        if factor < 1:
            factor = 1.0
        try:
            cap_h = float(th.get("shares_stall_cap_hours", 12))
        except (TypeError, ValueError):
            cap_h = 12.0
        cap = (cap_h if cap_h > 0 else 12.0) * 3600.0
        window = floor
        diff = _reading_pool_diff(reading)
        if not diff:
            try:
                fallback = float(th.get("shares_stall_fallback_difficulty", 1_000_000))
            except (TypeError, ValueError):
                fallback = 0.0
            if fallback > 0:
                diff = fallback
        interval = expected_share_interval_s(diff, _positive_hashrate_ghs(reading))
        if interval:
            window = max(window, factor * interval)
        gap = st.get("share_gap_s")
        if gap and float(gap) > 0:
            window = max(window, _SHARE_GAP_FACTOR * float(gap))
        return min(window, cap)

    def _tracked_share_states(self) -> dict:
        """Miners we have an accepted counter for. That is the fleet denominator."""
        names = [n for n, m in self.miners.items() if str(m.get("type")) != "stratum"]
        for name in self.states:
            if name not in names:
                names.append(name)
        found = {}
        for name in names:
            if name in self.states:
                st = self.states[name]
            else:
                st = self.store.get(f"state:{name}", None)
                if not st:
                    continue
                self.states[name] = st
            if st.get("last_accepted") is None:
                continue
            found[name] = st
        return found

    def _flush_share_stalls(self, now: float) -> None:
        """One fleet alert when several miners stall together, else one each."""
        tracked = self._tracked_share_states()
        if not tracked:
            return
        recent = []
        pending_old = []
        for name, st in tracked.items():
            stall_at = st.get("stall_at")
            if stall_at is None:
                continue
            if now - float(stall_at) <= _FLEET_WINDOW_S:
                recent.append(name)
            elif not st.get("stall_alerted"):
                pending_old.append(name)
        pending_recent = [name for name in recent if not tracked[name].get("stall_alerted")]
        fleet = (len(recent) >= _FLEET_MIN_COUNT
                 and len(recent) / len(tracked) >= _FLEET_MIN_FRACTION)
        if fleet and pending_recent:
            if not self._fleet_incident_open(now, recent, tracked):
                self._send_fleet_stall(sorted(recent), now)
                self.store.set(_FLEET_STATE_KEY, {"ts": now, "miners": sorted(recent)})
            for name in pending_recent:
                tracked[name]["stall_alerted"] = True
                self.save(name)
        elif pending_recent:
            for name in pending_recent:
                self._send_one_stall(name, tracked[name], now)
        for name in pending_old:
            self._send_one_stall(name, tracked[name], now)

    def _fleet_incident_open(self, now: float, names: list, tracked: dict) -> bool:
        """True when a fleet alert for this same outage already went out."""
        prev = self.store.get(_FLEET_STATE_KEY) or {}
        ts = float(prev.get("ts") or 0)
        if now - ts > _FLEET_WINDOW_S:
            return False
        prev_names = list(prev.get("miners") or [])
        if not (set(prev_names) & set(names)):
            return False
        # Recovered miners cleared stall_at. A later stall is a new incident.
        return any((tracked.get(n) or {}).get("stall_at") for n in prev_names)

    def _send_fleet_stall(self, names: list, now: float) -> None:
        listed = ", ".join(names)
        text = (
            f"⚠️ MANY MINERS NOT SUBMITTING: {listed}\n"
            f"{len(names)} miners are hashing but not submitting accepted shares, "
            f"within 15 minutes of each other. "
            f"A shared cause is likely: pool, Farm Proxy, node or network."
        )
        self._send(now, None, "shares_stalled_fleet", text, msg_shares_stalled_fleet(names))

    def _send_one_stall(self, name: str, st: dict, now: float) -> None:
        info = st.get("stall_msg") or {}
        rate = info.get("rate")
        rejected = info.get("rejected")
        extra = _rejected_clause(rejected)
        host = info.get("host", "")
        text = (
            f"⚠️ HASHING BUT NOT SUBMITTING: {name} ({host})\n"
            f"Accepted shares stuck at {info.get('accepted')} for {fmt_dur(info.get('frozen_for'))} "
            f"while hashing at {fmt_hr(rate)}.{extra} Check pool connection / stratum settings."
        )
        self._send(now, name, "shares_stalled", text, msg_shares_stalled(name, rate, rejected))
        st["stall_alerted"] = True
        self.save(name)

    # ------------------------------------------------------------ best diff
    def _best(self, r, m, st, now):
        if not r.best_diff:
            return
        rec = st.get("best_diff_record")
        if rec is None:
            st["best_diff_record"] = r.best_diff
            return
        if r.best_diff > rec * 1.000001:
            self._send(now, r.name, "best_diff",
                       f"🏆 NEW BEST DIFFICULTY: {r.name} hit {fmt_diff(r.best_diff)} "
                       f"(previous record {fmt_diff(rec)}). Keep swinging!",
                       msg_best_share(r.name, r.best_diff, rec))
            st["best_diff_record"] = r.best_diff


def _stall_rate(r):
    """1-minute rate. Fall back to the smoothed rate, which prefers 10 minutes.

    A present 1-minute reading is used even when it is zero. Treating zero as
    missing is what let a stale 10-minute or 1-hour window overstate the rate.
    """
    if r.hashrate_now_ghs is not None:
        return r.hashrate_now_ghs
    return r.hashrate_ghs


def _learn_share_gap(st: dict, interval: float) -> None:
    if interval <= 0:
        return
    prev = st.get("share_gap_s")
    if prev is None or float(prev) <= 0:
        st["share_gap_s"] = float(interval)
        return
    st["share_gap_s"] = (_SHARE_GAP_ALPHA * float(interval)
                         + (1.0 - _SHARE_GAP_ALPHA) * float(prev))


def _rejected_since(st: dict, rejected) -> int | None:
    """Rejected shares since the accepted counter last moved. None if unknown."""
    base = st.get("rejected_at_accept")
    if rejected is None or base is None:
        return None
    return max(0, int(rejected) - int(base))


def _rejected_clause(rejected) -> str:
    if rejected is None:
        return ""
    n = int(rejected)
    word = "share" if n == 1 else "shares"
    return f" {n} {word} rejected since then."


def _fan(r) -> str:
    return f"{r.fan_rpm:.0f} rpm" if r.fan_rpm is not None else "fan n/a"


def _temp_text(r, key: str, val: float) -> str:
    """Alert temperature. Single-chip text stays '72°C'; dual-chip adds each chip."""
    if key == "asic":
        temps = [t for t in (getattr(r, "asic_temps", None) or []) if t is not None and t > 0]
        if len(temps) >= 2:
            chips = "/".join(f"{t:.0f}" for t in temps)
            return f"{fmt_temp(val)} (chips {chips}°C)"
    return fmt_temp(val)
