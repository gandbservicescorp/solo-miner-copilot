"""Mujina HTTP collector: avalon fallback, explicit type, and thresholds."""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.collectors import collect, collect_avalon, collect_mujina
from app.config import miner_thresholds
from app.summary import build_status
from app.store import Store

S = os.path.join(os.path.dirname(__file__), "samples")


def _load(name):
    with open(os.path.join(S, name), "r", encoding="utf-8") as fh:
        return fh.read()


class _MujinaHandler(BaseHTTPRequestHandler):
    miner = _load("mujina_miner.json")
    detail = _load("mujina_nano3s_detail.json")
    fail_miner = False

    def do_GET(self):
        if self.path == "/api/v0/miner" and not self.fail_miner:
            body = self.miner.encode()
        elif self.path == "/nano3s-detail" and not self.fail_miner:
            body = self.detail.encode()
        elif self.path == "/":
            body = b"<html>mujina</html>"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if self.path != "/" else "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.send_response(405)
        self.end_headers()

    def log_message(self, *a):
        pass


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MujinaCollectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", cls.port), _MujinaHandler)
        cls.httpd.daemon_threads = True
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_collect_mujina_type(self):
        r = collect_mujina({"name": "Avalon-Nano3S", "type": "mujina",
                            "host": "127.0.0.1", "fallback_http_port": self.port}, 2)
        self.assertTrue(r.ok)
        self.assertTrue(r.stats_available)
        self.assertAlmostEqual(r.hashrate_ghs, 3740)
        self.assertEqual(r.expected_ghs, 3670)
        self.assertEqual(r.accepted, 20)
        self.assertEqual(r.rejected, 0)
        self.assertEqual(r.temp_c, 58.4)
        self.assertEqual(r.fan_rpm, 2430)
        self.assertEqual(r.uptime_s, 720)
        self.assertEqual(r.extra["firmware"], "mujina")

    def test_avalon_falls_back_to_mujina_when_cgminer_refused(self):
        # 1 is unprivileged and nothing should be listening there.
        r = collect_avalon({"name": "Avalon-Nano3S", "type": "avalon",
                            "host": "127.0.0.1", "port": 1,
                            "fallback_http_port": self.port}, 2)
        self.assertTrue(r.ok)
        self.assertTrue(r.stats_available)
        self.assertAlmostEqual(r.hashrate_ghs, 3740)
        self.assertEqual(r.accepted, 20)
        self.assertNotIn("no stats", r.note or "")

    def test_collect_dispatch_mujina(self):
        r = collect({"name": "n", "type": "mujina", "host": "127.0.0.1",
                     "fallback_http_port": self.port}, 2)
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.hashrate_ghs, 3740)

    def test_mujina_status_line(self):
        r = collect_mujina({"name": "Avalon-Nano3S", "type": "mujina",
                            "host": "127.0.0.1", "fallback_http_port": self.port}, 2)
        tmp = tempfile.mkdtemp()
        store = Store(os.path.join(tmp, "db.sqlite3"))
        cfg = {
            "timezone": "UTC",
            "network": {"enabled": False, "mempool_base_url": "http://127.0.0.1", "refresh_minutes": 60},
        }
        text = build_status([r], cfg, store, now=1_700_000_000)
        self.assertIn("Avalon-Nano3S", text)
        self.assertIn("🟢", text)
        self.assertNotIn("no stats", text)
        self.assertIn("up ", text)

    def test_mujina_uses_avalon_temp_threshold(self):
        cfg = {"thresholds": {
            "avalon_temp_max_c": 95, "braiins_temp_max_c": 90,
            "asic_temp_max_c": 70, "vr_temp_max_c": 85,
        }}
        t = miner_thresholds(cfg, {"type": "mujina", "host": "127.0.0.1"})
        self.assertEqual(t["temp_max_c"], 95)
        t2 = miner_thresholds(cfg, {"type": "avalon", "host": "127.0.0.1"})
        self.assertEqual(t2["temp_max_c"], 95)


class MujinaMissingDetailTests(unittest.TestCase):
    def test_miner_only_when_detail_missing(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v0/miner":
                    body = _load("mujina_miner.json").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(503)
                    self.end_headers()

            def log_message(self, *a):
                pass

        port = _free_port()
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            r = collect_mujina({"name": "n", "type": "mujina", "host": "127.0.0.1",
                                "fallback_http_port": port}, 2)
            self.assertTrue(r.ok)
            self.assertAlmostEqual(r.hashrate_ghs, 3740)
            self.assertIsNone(r.accepted)
            self.assertEqual(r.temp_c, 52.0)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
