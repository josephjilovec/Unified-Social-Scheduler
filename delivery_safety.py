"""Durable local delivery safety. No provider or credential calls."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import sqlite3

UTC = timezone.utc
ACCOUNT_ENV = {"twitter": "SCHEDULER_X_ACCOUNT", "bluesky": "SCHEDULER_BLUESKY_ACCOUNT",
               "mastodon": "SCHEDULER_MASTODON_ACCOUNT"}


def now_iso():
    return datetime.now(UTC).isoformat()


def nonblank(value, field):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(f"{field} must be nonblank text without controls")
    return value.strip()


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ledger_binding (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), accounts TEXT NOT NULL,
        evidence TEXT NOT NULL, bound_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_audit (
        sequence INTEGER PRIMARY KEY, post_id TEXT, fingerprint TEXT,
        old_status TEXT, new_status TEXT, evidence TEXT NOT NULL,
        remote_id TEXT, at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS provider_pauses (
        platform TEXT NOT NULL, account TEXT NOT NULL, status_code INTEGER NOT NULL,
        resume_at TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(platform,account))""")


def validate_accounts(settings, posts):
    accounts = settings.get("accounts")
    if not isinstance(accounts, dict) or set(accounts) != {p.platform for p in posts} or not accounts:
        raise ValueError("settings.accounts must declare exactly one stable account ID per scheduled platform")
    result = {}
    for platform, value in accounts.items():
        value = nonblank(value, "account identity")
        if platform not in ACCOUNT_ENV or len(value) > 200:
            raise ValueError("invalid account identity")
        result[platform] = value
    return result


def binding(db):
    row = db.execute("SELECT accounts FROM ledger_binding WHERE singleton=1").fetchone()
    return json.loads(row[0]) if row else None


def bind(db, accounts, evidence):
    evidence = nonblank(evidence, "history evidence reference")
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = binding(db)
        if existing is not None:
            if existing != accounts:
                raise ValueError("ledger already bound to a different account set")
            db.rollback()
            return
        unknown = db.execute("SELECT COUNT(*) FROM deliveries WHERE content_key IS NULL").fetchone()[0]
        if unknown:
            raise ValueError("legacy history is incomplete; supply original matching schedule rows before binding")
        db.execute("INSERT INTO ledger_binding VALUES (1,?,?,?)",
                   (json.dumps(accounts, sort_keys=True), evidence, now_iso()))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def require_binding(db, accounts, check_env=False):
    if binding(db) != accounts:
        raise ValueError("ledger is not bound to this account set; review old history and bind explicitly")
    if check_env:
        # Operator-supplied account attestations, NOT provider-verified token identity.
        for platform, identity in accounts.items():
            if os.environ.get(ACCOUNT_ENV[platform], "").strip() != identity:
                raise ValueError(f"account attestation missing/mismatched for {platform}")
    if db.execute("SELECT COUNT(*) FROM deliveries WHERE content_key IS NULL").fetchone()[0]:
        raise ValueError("ledger contains unmatched legacy delivery history")


@contextmanager
def worker_guard(db):
    """Exclusive OS lock for worker/reconciler lifetime; released on process death.

    The lock is not an age-based lease. Never delete or replace its file during
    operation. This protects this scheduler's processes using the same path,
    not older bots or external hosts. In-memory replay needs no file lock.
    """
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        yield
        return
    lock_path = str(Path(path).resolve()) + ".worker.lock"
    with open(lock_path, "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, 2)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("scheduler worker/reconciler active; no action taken") from None
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ValueError("scheduler worker/reconciler active; no action taken") from None
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def reconcile(db, post_id, expected_at, outcome, evidence, remote_id=None):
    evidence = nonblank(evidence, "verified remote evidence reference")
    expected_at = nonblank(expected_at, "expected updated_at")
    if outcome not in ("posted", "absent"):
        raise ValueError("outcome must be posted or absent")
    if outcome == "posted":
        remote_id = nonblank(remote_id, "verified remote ID")
    elif remote_id is not None:
        raise ValueError("absent outcome cannot have a remote ID")
    with worker_guard(db):
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT fingerprint,status,updated_at FROM deliveries WHERE id=?", (post_id,)).fetchone()
            if not row or row[1] not in ("sending", "uncertain") or row[2] != expected_at:
                raise ValueError("reconciliation requires unchanged sending/uncertain record and exact updated_at")
            status = "sent" if outcome == "posted" else "failed"
            at = now_iso()
            changed = db.execute("""UPDATE deliveries SET status=?,remote_id=?,detail=?,updated_at=?
                WHERE id=? AND fingerprint=? AND status=? AND updated_at=?""",
                (status, remote_id, "Operator-verified reconciliation; see audit", at,
                 post_id, row[0], row[1], expected_at)).rowcount
            if changed != 1:
                raise ValueError("record changed; reconciliation refused")
            db.execute("""INSERT INTO delivery_audit(post_id,fingerprint,old_status,new_status,evidence,remote_id,at)
                VALUES(?,?,?,?,?,?,?)""", (post_id,row[0],row[1],status,evidence,remote_id,at))
            db.commit()
        except BaseException:
            db.rollback()
            raise


def account_for(db, platform):
    return (binding(db) or {}).get(platform, "offline-fixture")


def pause_active(db, platform, now):
    row = db.execute("SELECT status_code,resume_at FROM provider_pauses WHERE platform=? AND account=?",
                     (platform,account_for(db,platform))).fetchone()
    return row if row and (row[1] is None or datetime.fromisoformat(row[1]) > now) else None


def retry_after_time(header, now):
    # Missing/malformed values use conservative 5 min; excessive valid
    # provider wait is manual-hold, never truncated into an early retry.
    try:
        text = header.strip()
        if re.fullmatch(r"[0-9]+", text):
            seconds = int(text)
        else:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                raise ValueError()
            seconds = (dt.astimezone(UTC)-now).total_seconds()
    except (AttributeError, TypeError, ValueError, OverflowError):
        seconds = 300
    if seconds > 86400:
        return None
    return (now + timedelta(seconds=max(60, seconds))).isoformat()


def record_pause(db, platform, code, header, now):
    if code not in (401,403,429):
        return
    resume = retry_after_time(header,now) if code == 429 else None
    db.execute("""INSERT OR REPLACE INTO provider_pauses VALUES(?,?,?,?,?)""",
               (platform,account_for(db,platform),code,resume,now_iso()))


def resume_provider(db, platform, evidence):
    evidence = nonblank(evidence, "provider remediation evidence")
    with worker_guard(db):
        db.execute("BEGIN IMMEDIATE")
        try:
            account = account_for(db,platform)
            row = db.execute("SELECT status_code,resume_at FROM provider_pauses WHERE platform=? AND account=?",
                             (platform,account)).fetchone()
            if not row:
                raise ValueError("provider not paused")
            if row[0] == 429 and row[1] and datetime.fromisoformat(row[1]) > datetime.now(UTC):
                raise ValueError("rate-limit wait has not elapsed")
            db.execute("DELETE FROM provider_pauses WHERE platform=? AND account=?", (platform,account))
            db.execute("""INSERT INTO delivery_audit(post_id,old_status,new_status,evidence,at)
                          VALUES(NULL,?,?,?,?)""",
                       (f"provider-paused:{platform}:{row[0]}", "provider-resumed",evidence,now_iso()))
            db.commit()
        except BaseException:
            db.rollback()
            raise


def read_status(path, missed_check=None):
    """Inspect an existing SQLite ledger without creating tables or migrating."""
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT id,status,remote_id,detail,updated_at FROM deliveries ORDER BY id").fetchall()
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pauses = db.execute("SELECT platform,status_code,resume_at FROM provider_pauses ORDER BY platform").fetchall() if "provider_pauses" in tables else []
        active = [row for row in pauses if row[2] is None or datetime.fromisoformat(row[2]) > datetime.now(UTC)]
        unresolved = sum(row[1] != "sent" for row in rows)
        result = rows, active, unresolved
        return (*result, missed_check(db)) if missed_check is not None else result
    finally:
        db.close()
