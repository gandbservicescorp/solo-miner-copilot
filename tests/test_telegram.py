import os
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from app.config import load_config
from app.main import App, main

from app.telegram_bot import PRIVATE_NOTICE, PRIVATE_NOTICE_SECONDS, TelegramBot, split_message


def upd(chat_id, text, username="u"):
    return {"update_id": 1, "message": {"chat": {"id": chat_id, "username": username}, "text": text}}


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_unconfigured_chat_gets_setup_only(self):
        b = TelegramBot(None, self.tmp, dry_run=True)
        handler = Mock(return_value="FLEET DATA")
        b.handlers = {"/status": handler}
        for cmd in ("/start", "/status", "/help", "/summary", "/proxy"):
            with self.assertLogs("telegram", level="INFO") as logs:
                b.handle_update(upd(111, cmd))
            self.assertIn("111", " ".join(logs.output))
            self.assertIn("Your chat ID is 111", b.sent[-1][1])
            self.assertIn("TELEGRAM_CHAT_ID=111", b.sent[-1][1])
        handler.assert_not_called()
        self.assertIsNone(b.owner_chat_id)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "owner_chat.json")))

    def configured_app(self, env):
        path = os.path.join(self.tmp, "config.yaml")
        with open(path, "w") as fh:
            fh.write('telegram: {owner_chat_id: "4242"}\n')
        with patch.dict(os.environ, env, clear=True):
            app = App(load_config(path), self.tmp, dry_run=True)
        self.addCleanup(app.store.db.close)
        self.addCleanup(app.pool.shutdown)
        app.bot.handlers = {"/status": lambda: "STATUS"}
        return app

    def test_config_owner_chat_id(self):
        b = self.configured_app({}).bot
        self.assertEqual(b.owner_chat_id, "4242")
        b.handle_update(upd(111, "/start"))
        b.handle_update(upd(111, "/status"))
        self.assertEqual(b.sent, [("111", PRIVATE_NOTICE)])
        b.handle_update(upd(4242, "/status@MyBot"))
        self.assertEqual(b.sent[-1], ("4242", "STATUS"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "owner_chat.json")))

    def test_env_owner_wins_over_config(self):
        b = self.configured_app({"TELEGRAM_CHAT_ID": "999"}).bot
        self.assertEqual(b.owner_chat_id, "999")
        b.handle_update(upd(4242, "/status"))
        self.assertEqual(b.sent, [("4242", PRIVATE_NOTICE)])
        b.handle_update(upd(999, "/status"))
        self.assertEqual(b.sent[-1], ("999", "STATUS"))

    def test_guest_without_owner_does_not_claim(self):
        b = TelegramBot(None, self.tmp, dry_run=True)
        b.guest = Mock()
        b.guest.welcome.return_value = "GUEST WELCOME"
        b.guest.command.return_value = "GUEST STATUS"
        b.handlers = {"/status": Mock(return_value="FLEET DATA")}
        b.handle_update(upd(111, "/start"))
        self.assertIn("Your chat ID is 111", b.sent[-1][1])   # setup hint, not owner
        b.guest.welcome.assert_not_called()
        b.handle_update(upd(111, "/status"))
        b.handlers["/status"].assert_not_called()
        b.guest.command.assert_called_once_with("111", "/status", [], is_owner=False)
        self.assertIsNone(b.owner_chat_id)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "owner_chat.json")))

    def test_fixed_chat_id(self):
        b = TelegramBot(None, self.tmp, fixed_chat_id="999", dry_run=True)
        b.handle_update(upd(111, "/start"))
        self.assertEqual(b.sent, [("111", PRIVATE_NOTICE)])
        self.assertNotIn("999", b.sent[0][1])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "owner_chat.json")))
        b.handle_update(upd(999, "/help"))
        self.assertEqual(b.sent[-1][0], "999")
        self.assertIn("/status", b.sent[-1][1])

    def test_non_owner_private_notice_once_per_day(self):
        b = TelegramBot(None, self.tmp, fixed_chat_id="999", dry_run=True)
        b.handlers = {"/status": lambda: "OWNER FLEET SNAPSHOT",
                      "/summary": lambda: "OWNER DAILY SUMMARY"}
        with self.assertLogs("telegram", level="INFO") as logs:
            b.handle_update(upd(111, "/status"))
        self.assertEqual(b.sent, [("111", PRIVATE_NOTICE)])
        self.assertTrue(any("Ignoring /status from non-owner chat 111" in line for line in logs.output))
        self.assertNotIn("OWNER FLEET", b.sent[0][1])
        self.assertNotIn("999", b.sent[0][1])
        b.handle_update(upd(111, "/summary"))
        b.handle_update(upd(111, "/start"))
        self.assertEqual(b.sent, [("111", PRIVATE_NOTICE)])
        b.handle_update(upd(222, "/help"))
        self.assertEqual(b.sent[-1], ("222", PRIVATE_NOTICE))
        b._private_notice_at["111"] = time.time() - PRIVATE_NOTICE_SECONDS + 60
        b.handle_update(upd(111, "/status"))
        self.assertEqual([c for c, _ in b.sent], ["111", "222"])
        b._private_notice_at["111"] = time.time() - PRIVATE_NOTICE_SECONDS - 1
        b.handle_update(upd(111, "/status"))
        self.assertEqual(b.sent[-1], ("111", PRIVATE_NOTICE))
        b.handle_update(upd(333, "hello there"))
        self.assertNotIn("333", [c for c, _ in b.sent])
        b.handle_update(upd(999, "/status"))
        self.assertEqual(b.sent[-1], ("999", "OWNER FLEET SNAPSHOT"))
        b.handle_update(upd(999, "/summary"))
        self.assertEqual(b.sent[-1], ("999", "OWNER DAILY SUMMARY"))

    def test_guest_mode_skips_private_notice(self):
        b = TelegramBot(None, self.tmp, fixed_chat_id="999", dry_run=True)
        b.guest = Mock()
        b.guest.welcome.return_value = "GUEST WELCOME"
        b.guest.command.return_value = "GUEST OK"
        b.handlers = {"/status": Mock(return_value="OWNER FLEET SNAPSHOT")}
        b.handle_update(upd(111, "/start"))
        self.assertEqual(b.sent[-1], ("111", "GUEST WELCOME"))
        b.handle_update(upd(111, "/mystatus"))
        b.guest.command.assert_called_once_with("111", "/mystatus", [], is_owner=False)
        self.assertEqual(b.sent[-1], ("111", "GUEST OK"))
        self.assertNotIn(PRIVATE_NOTICE, [t for _, t in b.sent])
        b.handle_update(upd(999, "/status"))
        self.assertEqual(b.sent[-1], ("999", "OWNER FLEET SNAPSHOT"))
        b.handlers["/status"].assert_called_once()

    def test_startup_warns_when_pool_watch_off(self):
        path = os.path.join(self.tmp, "off.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("network: {enabled: false}\nminers: []\npool_watch: {enabled: false}\n")
        with patch.dict(os.environ, {"DRY_RUN": "1"}, clear=True):
            with self.assertLogs("main", level="WARNING") as logs:
                self.assertEqual(main(["--config", path, "--data-dir", self.tmp, "--once", "--dry-run"]), 0)
        warning = [line for line in logs.output if "pool_watch is disabled" in line]
        self.assertEqual(warning, [
            "WARNING:main:pool_watch is disabled: other users' commands will be ignored. "
            "Set pool_watch.enabled: true in config.yaml and restart."
        ])

    def test_startup_no_ignore_warning_when_pool_watch_on(self):
        path = os.path.join(self.tmp, "on.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("network: {enabled: false}\nminers: []\npool_watch: {enabled: true}\n")
        with patch.dict(os.environ, {"DRY_RUN": "1"}, clear=True):
            with self.assertLogs("main", level="INFO") as logs:
                self.assertEqual(main(["--config", path, "--data-dir", self.tmp, "--once", "--dry-run"]), 0)
        self.assertFalse(any("other users' commands will be ignored" in line for line in logs.output))
        self.assertTrue(any("Pool watch" in line and "ON" in line for line in logs.output))

    def test_send_without_owner_not_dry(self):
        b = TelegramBot("123:fake", self.tmp, dry_run=False)
        self.assertFalse(b.send("hello"))   # dropped, no network call

    def test_split(self):
        parts = split_message("\n".join(["x" * 100] * 100), limit=1000)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual(sum(p.count("x") for p in parts), 10000)


if __name__ == "__main__":
    unittest.main()
