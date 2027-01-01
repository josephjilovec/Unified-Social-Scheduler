import copy
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

import brand_queue as b
import social_media_scheduler as s


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "dj_hot_wax_week.json"


class BrandQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = json.loads(DEMO.read_text(encoding="utf-8"))

    def load(self, data):
        path = self.root / "brand.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return b.load_brand_week(path)

    def test_example_real_entrypoint_and_export(self):
        output = self.root / "schedule.json"
        cli = [sys.executable, str(ROOT / "brand_queue.py"), str(DEMO), "--export", str(output)]
        result = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["platform_counts"], {"twitter": 7, "bluesky": 7})
        self.assertEqual(report["simulated_deliveries"], 14)
        for field in ("duplicate_deliveries", "overdue_attempts", "uncertain_retry_attempts",
                      "equivalent_new_id_attempts", "network_requests", "persistent_delivery_changes"):
            self.assertEqual(report[field], 0)
        first = output.read_bytes()
        posts, demo_only, settings = s.load_schedule(output, include_settings=True)
        self.assertTrue(demo_only)
        self.assertEqual(settings["max_lateness_minutes"], 60)
        self.assertEqual(len(posts), 14)
        self.assertEqual(len({p.id for p in posts}), 14)
        # Cannot overwrite a real schedule or accidentally call a provider.
        duplicate_export = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(duplicate_export.returncode, 2)
        self.assertEqual(output.read_bytes(), first)
        live = subprocess.run([sys.executable, str(ROOT / "social_media_scheduler.py"),
                               "--config", str(output), "--live"], capture_output=True, text=True)
        self.assertEqual(live.returncode, 2)
        self.assertFalse((self.root / "scheduler_state.sqlite3").exists())

    def test_reject_cross_platform_unicode_and_whitespace_duplicate(self):
        data = copy.deepcopy(self.data)
        text = "A simple test"
        data["posts"][0]["content"] = text
        data["posts"][1]["content"] = "   Ａ  SIMPLE  test "
        with self.assertRaisesRegex(ValueError, "repeated text"):
            self.load(data)

    def test_reject_incomplete_week_and_duplicate_slots(self):
        data = copy.deepcopy(self.data)
        data["posts"].pop()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.load(data)
        data = copy.deepcopy(self.data)
        data["posts"][2]["time"] = data["posts"][0]["time"]
        with self.assertRaisesRegex(ValueError, "platform/day"):
            self.load(data)

    def test_reject_unreviewed_media_and_unsupported_platform(self):
        for field, value in (("review_status", "draft"), ("asset_kind", "video"),
                             ("source_ref", ""), ("platform", "instagram"),
                             ("content", "x" * 301)):
            with self.subTest(field=field):
                data = copy.deepcopy(self.data)
                data["posts"][0][field] = value
                with self.assertRaises(ValueError):
                    self.load(data)

    def test_alias_and_deterministic_order(self):
        week = self.load(self.data)
        reversed_data = copy.deepcopy(self.data)
        reversed_data["posts"].reverse()
        reversed_data["platforms"][0] = "x"
        for post in reversed_data["posts"]:
            if post["platform"] == "twitter":
                post["platform"] = "x"
        self.assertEqual(self.load(reversed_data).export(), week.export())

    def test_stale_config_window_used_in_cli(self):
        schedule = self.load(self.data).export()
        schedule["scheduled_posts"][0]["time"] = "2020-01-01T00:00:00Z"
        path = self.root / "stale.json"
        path.write_text(json.dumps(schedule), encoding="utf-8")
        cmd = [sys.executable, str(ROOT / "social_media_scheduler.py"),
               "--config", str(path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[SKIP: overdue] " + schedule["scheduled_posts"][0]["id"], result.stdout)
        self.assertNotIn("[DRY RUN] " + schedule["scheduled_posts"][0]["id"], result.stdout)

    def test_invalid_lateness_rejected(self):
        for invalid in (-1, True, "60"):
            schedule = self.load(self.data).export()
            schedule["settings"]["max_lateness_minutes"] = invalid
            path = self.root / "invalid.json"
            path.write_text(json.dumps(schedule), encoding="utf-8")
            with self.assertRaises(ValueError):
                s.load_schedule(path)

    def test_different_id_cannot_duplicate_sent_or_uncertain(self):
        p = self.load(self.data).posts[0]
        copy_post = s.Post("renamed", p.platform, p.time + timedelta(minutes=5),
                           p.content.upper() + "  ")
        for outcome, expected in (("sent", "duplicate-sent"), ("uncertain", "duplicate-uncertain"),
                                  ("failed", "duplicate-failed"), ("sending", "duplicate-sending")):
            db = s.open_state(":memory:")
            try:
                self.assertIsNone(s.claim(db, p))
                if outcome != "sending":
                    s.finish(db, p, outcome)
                self.assertEqual(s.claim(db, copy_post), expected)
                self.assertEqual(s.claim(db, copy_post, retry=True), expected)
                self.assertEqual(db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
            finally:
                db.close()

    def test_same_text_other_platform_uses_separate_delivery_scope(self):
        db = s.open_state(":memory:")
        self.addCleanup(db.close)
        p = self.load(self.data).posts[0]
        other = s.Post("other", "mastodon", p.time, p.content)
        self.assertIsNone(s.claim(db, p))
        self.assertIsNone(s.claim(db, other))

    def test_legacy_schema_migrates_and_known_old_content_is_bound(self):
        path = self.root / "legacy.sqlite3"
        p = self.load(self.data).posts[0]
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE deliveries (
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
            remote_id TEXT, detail TEXT, updated_at TEXT NOT NULL)""")
        old.execute("INSERT INTO deliveries VALUES (?, ?, 'sent', 'remote', NULL, ?)",
                    (p.id, p.fingerprint, p.time.isoformat()))
        old.commit()
        old.close()
        db = s.open_state(path)
        self.addCleanup(db.close)
        s.bind_known_content(db, [p])
        new = s.Post("renamed", p.platform, p.time, p.content)
        self.assertEqual(s.claim(db, new), "duplicate-sent")
        self.assertEqual(db.execute("SELECT status, remote_id FROM deliveries").fetchone(),
                         ("sent", "remote"))


if __name__ == "__main__":
    unittest.main()
