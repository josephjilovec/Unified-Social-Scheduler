"""A text-only, timezone-aware scheduler with opt-in real publishing."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import delivery_safety as safety

PLATFORMS = {"mastodon", "bluesky", "twitter"}
UTC = timezone.utc
CONFIG_FILE = "scheduler_config.json"


@dataclass(frozen=True)
class Post:
    id: str
    platform: str
    time: datetime
    content: str

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(
            [self.platform, self.time.isoformat(), self.content],
            ensure_ascii=False).encode("utf-8")).hexdigest()


def normalized_text(content):
    """Ignore case, Unicode presentation variants, and whitespace differences."""
    return " ".join(unicodedata.normalize("NFKC", content).casefold().split())


def content_key(post):
    """Account-scope comes from using one persistent ledger per account set."""
    return hashlib.sha256(json.dumps(
        [post.platform, normalized_text(post.content)],
        ensure_ascii=False).encode("utf-8")).hexdigest()


def parse_time(value, zone):
    if not isinstance(value, str):
        raise ValueError("time must be an ISO 8601 string")
    if "T" not in value and " " not in value:
        raise ValueError("time must include a date and a time of day")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        # Reject nonexistent or ambiguous wall times rather than guessing at DST.
        possible = set()
        for fold in (0, 1):
            candidate = dt.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == dt:
                possible.add(candidate)
        if len(possible) != 1:
            raise ValueError("ambiguous/nonexistent local time; give an explicit UTC offset")
        return possible.pop()
    return dt.astimezone(UTC)


def load_schedule(path=CONFIG_FILE, *, include_settings=False):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("scheduled_posts"), list):
        raise ValueError("configuration must contain a scheduled_posts array")
    settings = data.get("settings", {})
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")
    zone_name = settings.get("timezone", "UTC")
    if not isinstance(zone_name, str) or not zone_name:
        raise ValueError("settings.timezone must be a timezone name")
    zone = ZoneInfo(zone_name)
    demo_only = settings.get("demo_only", False)
    if not isinstance(demo_only, bool):
        raise ValueError("settings.demo_only must be true or false")
    lateness = settings.get("max_lateness_minutes")
    if lateness is not None and (type(lateness) is not int or lateness < 0):
        raise ValueError("settings.max_lateness_minutes must be a nonnegative integer")
    posts = []
    seen = set()
    for index, item in enumerate(data["scheduled_posts"], 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("post must be an object")
            post_id = item["id"]
            platform = item["platform"]
            content = item["content"]
            if not isinstance(post_id, str) or not post_id.strip() or post_id in seen:
                raise ValueError("id must be nonempty and unique")
            if platform == "x":
                platform = "twitter"
            if not isinstance(platform, str) or platform not in PLATFORMS:
                raise ValueError("unsupported platform")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content must be nonempty text")
            posts.append(Post(post_id, platform, parse_time(item["time"], zone), content))
            seen.add(post_id)
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"post #{index}: {exc}") from None
    result = (sorted(posts, key=lambda p: (p.time, p.id)), demo_only)
    return (*result, settings) if include_settings else result


class PublishError(Exception):
    """Only safe-to-log error messages; uncertain delivery is never auto-retried."""

    def __init__(self, message, uncertain=False, status_code=None, retry_after=None):
        super().__init__(message)
        self.uncertain = uncertain
        self.status_code = status_code
        self.retry_after = retry_after


def credential(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise PublishError(f"missing environment variable {name}")
    return value


def https_origin(value):
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or
            parts.password or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise PublishError("API server must be an HTTPS origin, e.g. https://mastodon.social")
    return value.rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _api_request(url, payload, token=None, headers=None, method="POST"):
    request_headers = {"Content-Type": "application/json", "Accept": "application/json",
                       "User-Agent": "Unified-Social-Scheduler/1.1"}
    if token:
        request_headers["Authorization"] = "Bearer " + token
    request_headers.update(headers or {})
    request = Request(url, data=json.dumps(payload).encode("utf-8") if method == "POST" else None,
                      headers=request_headers, method=method)
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as result:
            response = json.load(result)
    except HTTPError as exc:
        # Do not expose response bodies (may include user data or tokens).
        raise PublishError(f"API returned HTTP {exc.code}", uncertain=(
            exc.code >= 500 or exc.code in (408, 409) or 300 <= exc.code < 400),
            status_code=exc.code, retry_after=exc.headers.get("Retry-After") if exc.headers else None) from None
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise PublishError("API connection failed or response was unreadable",
                           uncertain=True) from None
    if not isinstance(response, dict):
        raise PublishError("unexpected API response", uncertain=True)
    return response


def api_post(url, payload, token=None, headers=None):
    return _api_request(url,payload,token,headers)


def api_get(url, token):
    return _api_request(url,None,token,method="GET")


def verify_account(expected, actual):
    if not isinstance(actual,str) or not actual.strip() or actual != expected:
        # A mismatch must pause this provider before any write.
        raise PublishError("Provider account identity verification failed",status_code=403)


def publish(post, request=api_post, *, expected_account=None, verify_request=api_get):
    if post.platform == "mastodon":
        origin = https_origin(credential("MASTODON_BASE_URL"))
        token = credential("MASTODON_ACCESS_TOKEN")
        if expected_account is not None:
            account = verify_request(origin + "/api/v1/accounts/verify_credentials", token)
            identity = account.get("id") if isinstance(account,dict) else None
            verify_account(expected_account, origin + "#" + identity if isinstance(identity,str) and identity.strip() else None)
        result = request(origin + "/api/v1/statuses", {"status": post.content},
                         token=token,
                         headers={"Idempotency-Key": hashlib.sha256(
                             (post.id + post.fingerprint).encode()).hexdigest()})
        remote_id = result.get("id") if isinstance(result, dict) else None
    elif post.platform == "bluesky":
        origin = https_origin(os.environ.get("BLUESKY_PDS_URL", "https://bsky.social"))
        session = request(origin + "/xrpc/com.atproto.server.createSession",
                          {"identifier": credential("BLUESKY_HANDLE"),
                           "password": credential("BLUESKY_APP_PASSWORD")})
        if not isinstance(session, dict) or not all(isinstance(session.get(k), str) and session[k].strip() for k in ("accessJwt", "did")):
            raise PublishError("Bluesky authentication response missing session details")
        if expected_account is not None:
            verify_account(expected_account,session["did"])
        result = request(origin + "/xrpc/com.atproto.repo.createRecord",
                         {"repo": session["did"], "collection": "app.bsky.feed.post",
                          "record": {"$type": "app.bsky.feed.post", "text": post.content,
                                     "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z")}},
                         token=session["accessJwt"])
        remote_id = result.get("uri") if isinstance(result, dict) else None
    elif post.platform == "twitter":
        token = credential("X_USER_ACCESS_TOKEN")
        if expected_account is not None:
            account = verify_request("https://api.x.com/2/users/me",token)
            data = account.get("data") if isinstance(account,dict) else None
            verify_account(expected_account,data.get("id") if isinstance(data,dict) else None)
        result = request("https://api.x.com/2/tweets", {"text": post.content},token=token)
        data = result.get("data") if isinstance(result, dict) else None
        remote_id = data.get("id") if isinstance(data, dict) else None
    else:
        raise PublishError("unsupported platform")
    if not isinstance(remote_id, str) or not remote_id.strip() or any(ord(c) < 32 for c in remote_id):
        raise PublishError("API did not return a post ID; verify account before retrying",
                           uncertain=True)
    return remote_id


def open_state(path):
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
            remote_id TEXT, detail TEXT, updated_at TEXT NOT NULL, content_key TEXT)""")
        # Existing ledgers can be upgraded without discarding sent/uncertain records.
        columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
        if "content_key" not in columns:
            db.execute("ALTER TABLE deliveries ADD COLUMN content_key TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS delivery_content ON deliveries(content_key)")
        safety.initialize(db)
        db.commit()
    except BaseException:
        db.rollback()
        db.close()
        raise
    return db


def bind_known_content(db, posts):
    """Backfill legacy hashes only where a supplied ID and fingerprint match."""
    db.execute("BEGIN IMMEDIATE")
    try:
        db.executemany("""UPDATE deliveries SET content_key=? WHERE id=? AND
                          fingerprint=? AND content_key IS NULL""",
                       ((content_key(p), p.id, p.fingerprint) for p in posts))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def claim(db, post, retry=False):
    """Atomically claim a post. Even two invocations cannot claim it together."""
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute("SELECT fingerprint, status FROM deliveries WHERE id=?",
                              (post.id,)).fetchone()
        if existing and existing[0] != post.fingerprint:
            raise ValueError(f"{post.id}: ID already used for different content/time/platform")
        key = content_key(post)
        if existing:
            # Preserve historical rows; this also supports older call sites
            # that use claim directly rather than run_scheduler.
            db.execute("UPDATE deliveries SET content_key=? WHERE id=? AND content_key IS NULL",
                       (key, post.id))
        if existing and (not retry or existing[1] != "failed"):
            result = existing[1]
        else:
            # A new ID cannot bypass a prior delivery/ambiguous attempt with
            # equivalent text on the same platform. Manual retry uses the original ID.
            duplicate = db.execute("""SELECT status FROM deliveries
                WHERE content_key=? AND id<>? ORDER BY
                CASE status WHEN 'sent' THEN 0 WHEN 'uncertain' THEN 1
                            WHEN 'sending' THEN 2 ELSE 3 END, id LIMIT 1""",
                (key, post.id)).fetchone()
            if duplicate:
                result = "duplicate-" + duplicate[0]
            else:
                db.execute("""INSERT OR REPLACE INTO deliveries
                    (id, fingerprint, status, remote_id, detail, updated_at, content_key)
                    VALUES (?, ?, 'sending', NULL, NULL, ?, ?)""",
                    (post.id, post.fingerprint, datetime.now(UTC).isoformat(), key))
                db.execute("""INSERT INTO delivery_audit(post_id,fingerprint,old_status,new_status,evidence,at)
                    VALUES(?,?,?,?,?,?)""", (post.id,post.fingerprint,existing[1] if existing else None,
                    "sending","Durable claim before provider request",datetime.now(UTC).isoformat()))
                result = None
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def finish(db, post, status, remote_id=None, detail=None):
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute("BEGIN IMMEDIATE")
    try:
        at = datetime.now(UTC).isoformat()
        changed = db.execute("""UPDATE deliveries SET status=?, remote_id=?, detail=?, updated_at=?
                      WHERE id=? AND fingerprint=? AND status='sending'""",
                   (status, remote_id, detail, at, post.id, post.fingerprint)).rowcount
        if changed != 1:
            raise ValueError("delivery claim changed; refusing to overwrite state")
        db.execute("""INSERT INTO delivery_audit(post_id,fingerprint,old_status,new_status,evidence,remote_id,at)
                      VALUES(?,?,?,?,?,?,?)""", (post.id,post.fingerprint,"sending",status,
                      "Publisher result",remote_id,at))
        if own_transaction:
            db.commit()
    except BaseException:
        if own_transaction:
            db.rollback()
        raise


def missed_slots(db, posts):
    """Count out-of-window slots without a matching successful delivery."""
    if db is None:
        return len(posts)
    columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
    count = 0
    for post in posts:
        identity = db.execute("SELECT fingerprint,status FROM deliveries WHERE id=?",(post.id,)).fetchone()
        if identity and identity[0] != post.fingerprint:
            count += 1
            continue
        sent = identity and identity[1] == "sent"
        if not sent and "content_key" in columns:
            sent = db.execute("SELECT 1 FROM deliveries WHERE content_key=? AND status='sent'",
                              (content_key(post),)).fetchone()
        if not sent:
            count += 1
    return count


def run_scheduler(posts, now, db=None, publisher=publish, retry_id=None,
                  max_lateness_minutes=None):
    if db is None:
        return _run_scheduler(posts, now, db, publisher, retry_id, max_lateness_minutes)
    with safety.worker_guard(db):
        return _run_scheduler(posts, now, db, publisher, retry_id, max_lateness_minutes)


def _run_scheduler(posts, now, db, publisher, retry_id, max_lateness_minutes):
    due = [p for p in posts if p.time <= now and (retry_id is None or p.id == retry_id)]
    if retry_id and not due:
        raise ValueError("retry ID must identify a due post")
    if max_lateness_minutes is not None and max_lateness_minutes < 0:
        raise ValueError("maximum lateness must be nonnegative")
    stale = []
    if max_lateness_minutes is not None and retry_id is None:
        cutoff = now - timedelta(minutes=max_lateness_minutes)
        stale = [post for post in due if post.time < cutoff]
        due = [post for post in due if post.time >= cutoff]
        for post in stale:
            print(f"[SKIP: overdue] {post.id}; use explicit --retry after review")
    if db is not None:
        bind_known_content(db, posts)
    failed = 0
    skipped = 0
    sent = 0
    for post in due:
        if db is None:
            print(f"[DRY RUN] {post.id} | {post.time.isoformat()} | {post.platform} | {post.content}")
            continue
        pause = safety.pause_active(db, post.platform, now)
        if pause:
            print(f"[SKIP: provider-paused HTTP {pause[0]}] {post.id}", file=sys.stderr)
            failed += 1
            continue
        state = claim(db, post, retry=retry_id == post.id)
        if state:
            print(f"[SKIP: {state}] {post.id}")
            skipped += 1
            if state not in ("sent", "duplicate-sent"):
                failed += 1
            continue
        try:
            remote_id = publisher(post)
            if not isinstance(remote_id, str) or not remote_id.strip() or any(ord(c) < 32 for c in remote_id):
                raise PublishError("API did not return a valid remote ID; verify account", uncertain=True)
        except PublishError as exc:
            status = "uncertain" if exc.uncertain else "failed"
            # Atomically persist provider circuit and delivery result.
            db.execute("BEGIN IMMEDIATE")
            try:
                finish(db, post, status, detail=str(exc))
                safety.record_pause(db, post.platform, exc.status_code, exc.retry_after, datetime.now(UTC))
                db.commit()
            except BaseException:
                db.rollback()
                raise
            print(f"[{status.upper()}] {post.id}: {exc}", file=sys.stderr)
            failed += 1
        except Exception:
            # A provider or unexpected implementation failure may occur after sending.
            # Record uncertain rather than replaying automatically or logging raw errors.
            finish(db, post, "uncertain", detail="Unexpected publisher failure; verify remote account")
            print(f"[UNCERTAIN] {post.id}: verify remote account", file=sys.stderr)
            failed += 1
        else:
            finish(db, post, "sent", remote_id=remote_id)
            print(f"[SENT] {post.id}: {remote_id}")
            sent += 1
    if db is None:
        print(f"Dry run: {len(due)} due, {sum(p.time > now for p in posts)} future, {len(stale)} overdue skipped. No network or state changes.")
    else:
        unresolved = db.execute("SELECT COUNT(*) FROM deliveries WHERE status!='sent'").fetchone()[0]
        missed = missed_slots(db,stale)
        print(f"Live run: {sent} sent, {skipped} skipped, {failed} run failures, {len(stale)} overdue skipped; {unresolved} unresolved ledger rows, {missed} unsatisfied overdue slots.")
        if unresolved or missed or any(safety.pause_active(db, p.platform, now) for p in posts):
            failed += 1
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help=f"schedule file (default: {CONFIG_FILE})")
    parser.add_argument("--state", type=Path, help="SQLite delivery ledger (default: beside config)")
    parser.add_argument("--live", action="store_true", help="actually publish due posts; default previews")
    parser.add_argument("--retry", metavar="POST_ID", help="retry only this due ID after verifying it was not posted")
    parser.add_argument("--max-lateness-minutes", type=int, metavar="MINUTES",
                        help="skip posts older than this window; absent means all due")
    parser.add_argument("--status", action="store_true", help="inspect delivery ledger read-only; nonzero for unresolved/paused")
    parser.add_argument("--bind-ledger", action="store_true", help="bind an inspected ledger to configured accounts; never publishes")
    parser.add_argument("--reconcile-id", help="operator-verified interrupted/uncertain ID; never publishes")
    parser.add_argument("--outcome", choices=("posted", "absent"))
    parser.add_argument("--expected-updated-at")
    parser.add_argument("--remote-id")
    parser.add_argument("--resume-provider", choices=sorted(PLATFORMS))
    parser.add_argument("--evidence", help="nonsecret reference to operator-verified account/history/remote evidence")
    parser.add_argument("--confirm-inactive", action="store_true", help="operator confirms other schedulers/bots stopped")
    args = parser.parse_args(argv)
    config = args.config or Path(CONFIG_FILE)
    state = args.state or config.with_name("scheduler_state.sqlite3")
    actions = sum(bool(x) for x in (args.status,args.bind_ledger,args.reconcile_id,args.resume_provider,args.live))
    if actions > 1:
        parser.error("choose exactly one status/bind/reconcile/resume/live action")
    maintenance = args.bind_ledger or args.reconcile_id or args.resume_provider
    if maintenance and (args.config is None or not args.confirm_inactive or not args.evidence):
        parser.error("maintenance requires explicit config, --confirm-inactive and --evidence")
    if args.reconcile_id and (not args.outcome or not args.expected_updated_at):
        parser.error("reconcile requires outcome and exact expected updated_at")
    if args.retry and not args.live:
        parser.error("--retry requires --live")
    if args.live and args.config is None:
        parser.error("--live requires an explicit --config")
    db = None
    try:
        if args.status:
            stale = []
            due = []
            if args.config:
                scheduled, _, config_settings = load_schedule(config,include_settings=True)
                now = datetime.now(UTC)
                due = [post for post in scheduled if post.time <= now]
                window = args.max_lateness_minutes if args.max_lateness_minutes is not None else config_settings.get("max_lateness_minutes")
                if window is not None:
                    if window < 0:
                        raise ValueError("maximum lateness must be nonnegative")
                    cutoff = now - timedelta(minutes=window)
                    stale = [post for post in due if post.time < cutoff]
            if not state.exists():
                print("No delivery ledger yet (uninitialized/missing).")
                if args.config:
                    print(f"Schedule: {len(due)} due pending, {len(stale)} unsatisfied overdue slots.")
                return 1
            def inspect_queue(db):
                binding_issue = None
                if args.config and not config_settings.get("demo_only",False):
                    try:
                        expected = safety.validate_accounts(config_settings,scheduled)
                        safety.require_binding(db,expected)
                    except (ValueError,sqlite3.Error):
                        binding_issue = "Account binding or legacy history not verified"
                return missed_slots(db,due),missed_slots(db,stale),binding_issue
            rows, pauses, unresolved, queue = safety.read_status(state, inspect_queue)
            pending, missed, binding_issue = queue
            for row in rows:
                print(" | ".join(str(value or "") for value in row))
            for platform, code, resume in pauses:
                print(f"Provider paused: {platform} HTTP {code}; resume {resume or 'operator review'}")
            print(f"Health: {unresolved} unresolved ledger rows, {len(pauses)} active provider pauses")
            if args.config:
                print(f"Schedule: {pending} due pending, {missed} unsatisfied overdue slots")
            else:
                print("Schedule not inspected; provide --config for due/overdue slot health.")
            if binding_issue:
                print(binding_issue)
            return 1 if unresolved or pauses or missed or binding_issue else 0
        posts, demo_only, settings = load_schedule(config, include_settings=True)
        if maintenance:
            if demo_only:
                raise ValueError("demo-only configuration cannot bind/reconcile live ledger")
            accounts = safety.validate_accounts(settings, posts)
            if not args.bind_ledger and not state.exists():
                raise ValueError("existing bound ledger required")
            db = open_state(state)
            if args.bind_ledger:
                with safety.worker_guard(db):
                    bind_known_content(db,posts)
                    safety.bind(db,accounts,args.evidence)
                print("Ledger bound to operator-attested account set; no publication")
            else:
                safety.require_binding(db,accounts)
                if args.reconcile_id:
                    safety.reconcile(db,args.reconcile_id,args.expected_updated_at,args.outcome,args.evidence,args.remote_id)
                else:
                    if args.resume_provider not in accounts:
                        raise ValueError("provider not in bound account set")
                    safety.resume_provider(db,args.resume_provider,args.evidence)
                print("Verified operator maintenance recorded; no publication")
            return 0
        if args.live:
            if demo_only:
                raise ValueError("demo-only configuration cannot publish; create your own configuration")
            env_file = config.with_name(".env")
            if env_file.exists():
                from dotenv import load_dotenv
                load_dotenv(env_file, override=False)
            accounts = safety.validate_accounts(settings, posts)
            if not state.exists():
                raise ValueError("existing bound ledger required; do not silently create live state")
            db = open_state(state)
            safety.require_binding(db,accounts,check_env=True)
        verified_publisher = (lambda post: publish(post, expected_account=accounts[post.platform])) if args.live else publish
        return run_scheduler(posts, datetime.now(UTC), db=db, retry_id=args.retry, publisher=verified_publisher,
                             max_lateness_minutes=(args.max_lateness_minutes if args.max_lateness_minutes is not None
                                                   else settings.get("max_lateness_minutes")))
    except (OSError, ValueError, TypeError, ZoneInfoNotFoundError, sqlite3.Error, ImportError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
