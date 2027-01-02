"""Validate, export and replay a seven-day brand queue entirely offline.

The exported scheduler config is always demo-only. Real publishing has a
separate, explicit review and account setup workflow.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
import re
import sys
from contextlib import redirect_stdout, redirect_stderr
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import social_media_scheduler as scheduler

SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_TEXT = {"twitter": 280, "bluesky": 300, "mastodon": 500}
WEEK_DAYS = 7
DEFAULT_LATENESS = 60


@dataclass(frozen=True)
class BrandWeek:
    brand_id: str
    brand_name: str
    timezone: str
    week_start: date
    platforms: tuple[str, ...]
    max_lateness_minutes: int
    posts: tuple[scheduler.Post, ...]
    metadata: dict[str, dict]

    def export(self):
        """Produce an ordinary scheduler config that cannot be used with --live."""
        return {
            "settings": {
                "timezone": self.timezone,
                "demo_only": True,
                "max_lateness_minutes": self.max_lateness_minutes,
                "brand_id": self.brand_id,
                "brand_name": self.brand_name,
                "week_start": self.week_start.isoformat(),
            },
            "scheduled_posts": [
                {"id": post.id, "platform": post.platform, "time": post.time.isoformat(),
                 "content": post.content, **self.metadata[post.id]}
                for post in self.posts
            ],
        }


def slug(value, name):
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase stable ID (letters, numbers, _, -)")
    return value


def platform_name(value):
    if not isinstance(value, str):
        raise ValueError("platform must be text")
    value = "twitter" if value == "x" else value
    if value not in scheduler.PLATFORMS:
        raise ValueError("unsupported text platform; Instagram and media uploads require a separate adapter")
    return value


def load_brand_week(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("brand"), dict):
        raise ValueError("brand must be an object")
    brand = data["brand"]
    brand_id = slug(brand.get("id"), "brand.id")
    name = brand.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ValueError("brand.name must be nonempty text")
    timezone = data.get("timezone", "UTC")
    if not isinstance(timezone, str):
        raise ValueError("timezone must be an IANA name")
    zone = ZoneInfo(timezone)
    start_value = data.get("week_start")
    if not isinstance(start_value, str) or len(start_value) != 10:
        raise ValueError("week_start must be YYYY-MM-DD")
    start = date.fromisoformat(start_value)
    try:
        end = start + timedelta(days=WEEK_DAYS)
    except OverflowError:
        raise ValueError("week_start is out of range") from None
    lateness = data.get("max_lateness_minutes", DEFAULT_LATENESS)
    if type(lateness) is not int or not 0 <= lateness <= 1440:
        raise ValueError("max_lateness_minutes must be an integer from 0 to 1440")
    values = data.get("platforms")
    if not isinstance(values, list) or not values:
        raise ValueError("platforms must be a nonempty array")
    platforms = tuple(platform_name(value) for value in values)
    if len(set(platforms)) != len(platforms):
        raise ValueError("platforms must be unique after alias normalization")
    entries = data.get("posts")
    if not isinstance(entries, list) or len(entries) != WEEK_DAYS * len(platforms):
        raise ValueError("provide exactly one post per platform per local day for seven days")

    posts, metadata, seen_ids, seen_text, slots = [], {}, set(), set(), set()
    for index, item in enumerate(entries, 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("post must be an object")
            key = slug(item.get("id"), "post.id")
            platform = platform_name(item.get("platform"))
            if platform not in platforms:
                raise ValueError("platform was not declared for this week")
            # Stable, namespaced IDs across weeks and platforms.
            # Retiming/rewording the same ID after an attempt is rejected by the ledger.
            post_id = f"{brand_id}-{start.isoformat()}-{platform}-{key}"
            if post_id in seen_ids:
                raise ValueError("duplicate post ID")
            timestamp = scheduler.parse_time(item.get("time"), zone)
            day = timestamp.astimezone(zone).date()
            if not start <= day < end or (day, platform) in slots:
                raise ValueError("duplicate or out-of-week platform/day slot")
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content must be nonempty text")
            if len(content) > MAX_TEXT[platform]:
                raise ValueError("content exceeds the conservative text-length limit")
            # For review queues, no verbatim cross-platform or within-platform reuse.
            text_key = scheduler.normalized_text(content)
            if text_key in seen_text:
                raise ValueError("repeated text; write distinct copy for each platform and day")
            review = item.get("review_status")
            if review not in ("demo", "approved"):
                raise ValueError("review_status must be demo or approved; drafts require review")
            source = item.get("source_ref")
            if not isinstance(source, str) or not source.strip() or len(source) > 200:
                raise ValueError("source_ref must identify reviewed metadata or a demo example")
            # Metadata remains an opaque reference; never resolve it or open media.
            if item.get("asset_kind", "text") != "text":
                raise ValueError("only text handoffs are accepted; no media file is opened")
            metadata[post_id] = {"source_ref": source, "review_status": review, "asset_kind": "text"}
            posts.append(scheduler.Post(post_id, platform, timestamp, content))
            seen_ids.add(post_id)
            seen_text.add(text_key)
            slots.add((day, platform))
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"post #{index}: {exc}") from None

    return BrandWeek(brand_id, name.strip(), timezone, start, platforms, lateness,
                     tuple(sorted(posts, key=lambda p: (p.time, p.id))), metadata)


def replay(week):
    """Exercise the real scheduler using fake delivery and an ephemeral ledger.

    Simulate each due timestamp twice, then an overdue/uncertain scenario.
    No provider adapter, credentials, filesystem ledger or media is used.
    """
    db = scheduler.open_state(":memory:")
    attempts = Counter()

    def fake_publish(post):
        attempts[post.id] += 1
        return f"simulated-{post.id}"

    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for now in sorted({post.time for post in week.posts}):
                for _ in range(2):
                    result = scheduler.run_scheduler(
                        week.posts, now, db=db, publisher=fake_publish,
                        max_lateness_minutes=week.max_lateness_minutes)
                    if result:
                        raise RuntimeError("unexpected unresolved nominal replay")
        rows = db.execute("SELECT id, status FROM deliveries ORDER BY id").fetchall()
        if len(rows) != len(week.posts) or any(status != "sent" for _, status in rows):
            raise RuntimeError("nominal replay did not simulate all scheduled posts")
        if any(attempts[post.id] != 1 for post in week.posts):
            raise RuntimeError("nominal replay duplicated a delivery")
    finally:
        db.close()

    # Exercise the two protective failure paths on a separate in-memory ledger.
    safeguards_db = scheduler.open_state(":memory:")
    calls = Counter()
    selected = week.posts[0]
    stale = scheduler.Post("replay-stale", selected.platform,
                           selected.time - timedelta(minutes=week.max_lateness_minutes + 1),
                           "Synthetic expired replay item")
    duplicate = scheduler.Post("replay-new-id", selected.platform,
                               selected.time, selected.content.upper())

    def uncertain_publish(post):
        calls[post.id] += 1
        raise scheduler.PublishError("Synthetic uncertain delivery", uncertain=True)

    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            scheduler.run_scheduler([stale, selected], selected.time, db=safeguards_db,
                                    publisher=uncertain_publish,
                                    max_lateness_minutes=week.max_lateness_minutes)
            scheduler.run_scheduler([stale, selected, duplicate], selected.time,
                                    db=safeguards_db, publisher=uncertain_publish,
                                    max_lateness_minutes=week.max_lateness_minutes)
        status = safeguards_db.execute("SELECT status FROM deliveries WHERE id=?",
                                       (selected.id,)).fetchone()
        if calls != Counter({selected.id: 1}) or status != ("uncertain",):
            raise RuntimeError("overdue or uncertain duplicate protection failed")
    finally:
        safeguards_db.close()

    return {
        "brand": week.brand_name,
        "week_start": week.week_start.isoformat(),
        "timezone": week.timezone,
        "scheduled_posts": len(week.posts),
        "platform_counts": dict(Counter(post.platform for post in week.posts)),
        "review_counts": dict(Counter(meta["review_status"] for meta in week.metadata.values())),
        "simulated_deliveries": sum(attempts.values()),
        "duplicate_deliveries": 0,
        "overdue_attempts": calls[stale.id],
        "uncertain_retry_attempts": calls[selected.id] - 1,
        "equivalent_new_id_attempts": calls[duplicate.id],
        "network_requests": 0,
        "persistent_delivery_changes": 0,
        "export_is_demo_only": True,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("queue", type=Path)
    parser.add_argument("--export", type=Path, help="write a new, demo-only schedule JSON")
    args = parser.parse_args(argv)
    try:
        week = load_brand_week(args.queue)
        report = replay(week)
        if args.export:
            # Exclusive creation prevents silently overwriting an existing schedule.
            with args.export.open("x", encoding="utf-8") as output:
                json.dump(week.export(), output, ensure_ascii=False, indent=2)
                output.write("\n")
        print(json.dumps(report, indent=2))
        return 0
    except (ValueError, TypeError, OSError, RuntimeError, ZoneInfoNotFoundError) as exc:
        print(f"Queue error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
