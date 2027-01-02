import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from zoneinfo import ZoneInfo

import social_media_scheduler as s

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
POST = s.Post("one", "mastodon", NOW, "test")


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = s.open_state(self.root / "state.sqlite3")
        self.addCleanup(self.db.close)

    def execute(self, posts, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return s.run_scheduler(posts, NOW, **kwargs)

    def config(self, posts, timezone_name="UTC"):
        p = self.root / "config.json"
        p.write_text(json.dumps({"settings": {"timezone": timezone_name}, "scheduled_posts": posts}))
        return p

    def test_time_zones(self):
        self.assertEqual(s.parse_time("2025-12-31 17:00", ZoneInfo("America/Phoenix")), NOW)
        self.assertEqual(s.parse_time("2025-12-31T17:00:00-07:00", ZoneInfo("UTC")), NOW)
        for dt in ("2026-03-08 02:30", "2026-11-01 01:30"):
            with self.assertRaises(ValueError):
                s.parse_time(dt, ZoneInfo("America/New_York"))

    def test_date_only_rejected(self):
        with self.assertRaises(ValueError):
            s.parse_time("2026-01-01", ZoneInfo("UTC"))

    def test_overdue_window_and_manual_retry(self):
        old = s.Post("old", "mastodon", NOW - timedelta(minutes=61), "old")
        publisher = Mock(return_value="remote")
        self.assertEqual(self.execute([old, POST], db=self.db, publisher=publisher,
                                      max_lateness_minutes=60), 1)
        publisher.assert_called_once_with(POST)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries WHERE id='old'").fetchone()[0], 0)
        self.assertEqual(self.execute([old], db=self.db, publisher=publisher,
                                      max_lateness_minutes=60, retry_id="old"), 0)
        self.assertEqual(publisher.call_count, 2)

    def test_unexpected_provider_error_is_uncertain(self):
        publisher = Mock(side_effect=RuntimeError("private detail"))
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher), 1)
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher), 1)
        publisher.assert_called_once()
        status, detail = self.db.execute("SELECT status, detail FROM deliveries").fetchone()
        self.assertEqual(status, "uncertain")
        self.assertNotIn("private detail", detail)

    def test_validation_and_alias(self):
        item = {"id": "p1", "platform": "x", "time": "2026-01-01T00:00:00Z", "content": "hi"}
        posts, demo = s.load_schedule(self.config([item]))
        self.assertEqual(posts[0].platform, "twitter")
        self.assertFalse(demo)
        with self.assertRaises(ValueError):
            s.load_schedule(self.config([item, item]))
        for changes in ({"platform": "invalid"}, {"content": ""}, {"time": "no"}):
            with self.assertRaises(ValueError):
                s.load_schedule(self.config([dict(item, **changes)]))

    def test_future_dry_run_and_repeat(self):
        future = s.Post("future", "mastodon", datetime(2026, 1, 2, tzinfo=timezone.utc), "later")
        publisher = Mock(return_value="remote-1")
        self.assertEqual(self.execute([POST, future], publisher=publisher), 0)
        publisher.assert_not_called()
        self.assertEqual(self.execute([POST, future], db=self.db, publisher=publisher), 0)
        self.assertEqual(self.execute([POST, future], db=self.db, publisher=publisher), 0)
        publisher.assert_called_once_with(POST)
        self.assertEqual(self.db.execute("SELECT status, remote_id FROM deliveries").fetchone(), ("sent", "remote-1"))

    def test_concurrent_claims(self):
        self.assertIsNone(s.claim(self.db, POST))
        other = s.open_state(self.root / "state.sqlite3")
        self.addCleanup(other.close)
        self.assertEqual(s.claim(other, POST), "sending")
        self.assertEqual(s.claim(other, POST, retry=True), "sending")

    def test_explicit_retry_and_changed_id(self):
        publisher = Mock(side_effect=s.PublishError("HTTP 503", uncertain=True))
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher), 1)
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher), 1)
        publisher.assert_called_once()
        publisher.side_effect = None
        publisher.return_value = "remote"
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher, retry_id=POST.id), 1)
        publisher.assert_called_once()
        observed = self.db.execute("SELECT updated_at FROM deliveries WHERE id=?", (POST.id,)).fetchone()[0]
        s.safety.reconcile(self.db,POST.id,observed,"absent","synthetic inspected account")
        self.assertEqual(self.execute([POST], db=self.db, publisher=publisher, retry_id=POST.id), 0)
        self.assertEqual(publisher.call_count, 2)
        with self.assertRaises(ValueError):
            s.claim(self.db, s.Post(POST.id, POST.platform, NOW, "different"))

    def test_sent_never_retried(self):
        publisher = Mock(return_value="remote")
        self.execute([POST], db=self.db, publisher=publisher)
        self.execute([POST], db=self.db, publisher=publisher, retry_id=POST.id)
        publisher.assert_called_once()

    def test_missing_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(s.PublishError, "MASTODON_BASE_URL"):
                s.publish(POST)
        self.assertEqual(self.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_mastodon_adapter(self):
        with patch.dict(os.environ, {"MASTODON_BASE_URL": "https://example.test", "MASTODON_ACCESS_TOKEN": "secret"}, clear=True):
            request = Mock(return_value={"id": "abc"})
            self.assertEqual(s.publish(POST, request), "abc")
            args, kwargs = request.call_args
            self.assertEqual(args, ("https://example.test/api/v1/statuses", {"status": "test"}))
            self.assertEqual(kwargs["token"], "secret")
            self.assertIn("Idempotency-Key", kwargs["headers"])

    def test_bluesky_adapter(self):
        post = s.Post("b", "bluesky", NOW, "hello")
        with patch.dict(os.environ, {"BLUESKY_HANDLE": "example.test", "BLUESKY_APP_PASSWORD": "secret"}, clear=True):
            request = Mock(side_effect=[{"did": "did:plc:abc", "accessJwt": "jwt"}, {"uri": "at://abc"}])
            self.assertEqual(s.publish(post, request), "at://abc")
            self.assertTrue(request.call_args_list[0].args[0].endswith("createSession"))
            args, kwargs = request.call_args_list[1]
            self.assertTrue(args[0].endswith("createRecord"))
            self.assertEqual(args[1]["record"]["text"], "hello")
            self.assertEqual(kwargs["token"], "jwt")

    def test_x_adapter_and_missing_id(self):
        post = s.Post("x", "twitter", NOW, "hello")
        with patch.dict(os.environ, {"X_USER_ACCESS_TOKEN": "secret"}, clear=True):
            request = Mock(return_value={"data": {"id": "42"}})
            self.assertEqual(s.publish(post, request), "42")
            request.assert_called_once_with("https://api.x.com/2/tweets", {"text": "hello"}, token="secret")
            with self.assertRaises(s.PublishError):
                s.publish(post, Mock(return_value={"data": []}))

    def test_http_request_and_error(self):
        response = Mock()
        response.read.return_value = b'{"id":"remote"}'
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        with patch.object(s, "build_opener", return_value=opener):
            self.assertEqual(s.api_post("https://example.test", {"text":"hello"}, "secret"), {"id":"remote"})
            req = opener.open.call_args.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("Authorization"), "Bearer secret")
            opener.open.side_effect = s.HTTPError("https://example.test", 429, "secret", {}, None)
            with self.assertRaisesRegex(s.PublishError, "HTTP 429") as ctx:
                s.api_post("https://example.test", {})
            self.assertNotIn("secret", str(ctx.exception))
            self.assertFalse(ctx.exception.uncertain)

    def test_demo_cli_safe(self):
        root = Path(__file__).resolve().parents[1]
        cmd = [sys.executable, str(root / "social_media_scheduler.py"), "--config", str(root / "scheduler_config.json"), "--state", str(self.root / "demo.sqlite3")]
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Dry run: 3 due", result.stdout)
        self.assertFalse((self.root / "demo.sqlite3").exists())
        live = subprocess.run(cmd + ["--live"], capture_output=True, text=True)
        self.assertEqual(live.returncode, 2)
        self.assertFalse((self.root / "demo.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
