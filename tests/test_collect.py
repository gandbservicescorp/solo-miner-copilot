"""Per-miner poll timeout, retry, and slow AxeOS replies."""
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.collectors import collect
from app.config import load_config

SAMPLE = os.path.join(os.path.dirname(__file__), "samples", "nerdqaxe_info.json")


class SlowAxeHandler(BaseHTTPRequestHandler):
    delay = 0.0
    fail_first = 0
    hits = 0
    lock = threading.Lock()

    def do_GET(self):
        with self.lock:
            type(self).hits += 1
            n = type(self).hits
            delay = type(self).delay
            fail_first = type(self).fail_first
        if delay:
            time.sleep(delay)
        if n <= fail_first:
            self.send_response(503)
            self.end_headers()
            return
        if self.path != "/api/system/info":
            self.send_response(404)
            self.end_headers()
            return
        with open(SAMPLE, "r", encoding="utf-8") as fh:
            body = fh.read().encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class CollectRetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), SlowAxeHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        SlowAxeHandler.delay = 0.0
        SlowAxeHandler.fail_first = 0
        SlowAxeHandler.hits = 0
        self.miner = {"name": "NerdQaxe-test", "type": "nerdqaxe",
                      "host": "127.0.0.1", "port": self.port}

    def test_slow_reply_within_timeout_succeeds(self):
        SlowAxeHandler.delay = 0.6
        r = collect(self.miner, timeout=2, retries=0)
        self.assertTrue(r.ok)
        self.assertGreater(r.hashrate_ghs, 0)

    def test_timeout_without_retry_is_a_miss(self):
        SlowAxeHandler.delay = 1.2
        r = collect(self.miner, timeout=0.4, retries=0)
        self.assertFalse(r.ok)
        self.assertEqual(SlowAxeHandler.hits, 1)

    def test_retry_recovers_after_one_failed_attempt(self):
        SlowAxeHandler.fail_first = 1
        r = collect(self.miner, timeout=2, retries=1)
        self.assertTrue(r.ok)
        self.assertGreaterEqual(SlowAxeHandler.hits, 2)
        self.assertAlmostEqual(r.hashrate_ghs, 4812.7, places=0)

    def test_still_misses_when_every_attempt_fails(self):
        SlowAxeHandler.fail_first = 99
        r = collect(self.miner, timeout=2, retries=1)
        self.assertFalse(r.ok)
        self.assertGreaterEqual(SlowAxeHandler.hits, 2)

    def test_unknown_type_is_not_retried(self):
        r = collect({"name": "x", "type": "nope", "host": "127.0.0.1"}, timeout=1, retries=3)
        self.assertFalse(r.ok)
        self.assertIn("unknown miner type", r.error)


class ConfigDefaultTests(unittest.TestCase):
    def test_default_timeout_and_retries(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "c.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("miners: []\n")
        cfg = load_config(path)
        self.assertEqual(cfg["request_timeout_seconds"], 12)
        self.assertEqual(cfg["request_retries"], 1)

    def test_retries_are_clamped(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "c.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("request_retries: 99\nminers: []\n")
        cfg = load_config(path)
        self.assertEqual(cfg["request_retries"], 3)


if __name__ == "__main__":
    unittest.main()
