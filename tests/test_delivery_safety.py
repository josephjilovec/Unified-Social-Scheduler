"""Synthetic fault, lock, account and CLI tests; no real provider or credentials."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import delivery_safety as safety
import social_media_scheduler as s

ROOT = Path(__file__).resolve().parents[1]


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.db = s.open_state(self.path)
        self.addCleanup(self.db.close)
        self.now = datetime.now(timezone.utc)
        self.post = s.Post("original", "twitter", self.now, "fixture")
        self.config = Path(self.tmp.name) / "schedule.json"
        self.config.write_text(json.dumps({"settings": {"timezone":"UTC","accounts":{"twitter":"fixture-x"}},
            "scheduled_posts":[{"id":self.post.id,"platform":self.post.platform,"time":self.post.time.isoformat(),
                                "content":self.post.content}]}),encoding="utf-8")

    def run_scheduler(self, posts, publisher, **kwargs):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return s.run_scheduler(posts, self.now, db=self.db, publisher=publisher, **kwargs)

    def stamp(self):
        return self.db.execute("SELECT updated_at FROM deliveries WHERE id='original'").fetchone()[0]

    def test_interruption_before_or_after_remote_success(self):
        for remotely_posted in (False, True):
            with self.subTest(remotely_posted=remotely_posted):
                # Separate durable DB per scenario, reopen after abrupt child exit.
                path = Path(self.tmp.name) / f"crash-{remotely_posted}.sqlite"
                code = """import os,sys,datetime
import social_media_scheduler as s
db=s.open_state(sys.argv[1]); now=datetime.datetime.fromisoformat(sys.argv[2])
p=s.Post('original','twitter',now,'fixture')
def crash(post):
    if sys.argv[3]=='True':
        print('simulated remote publication',flush=True)
    os._exit(91)
s.run_scheduler([p],now,db=db,publisher=crash)
"""
                r = subprocess.run([sys.executable,"-c",code,str(path),self.now.isoformat(),str(remotely_posted)],
                                   cwd=ROOT,capture_output=True,text=True)
                self.assertEqual(r.returncode,91)
                db=s.open_state(path)
                self.addCleanup(db.close)
                row=db.execute("SELECT status,updated_at FROM deliveries").fetchone()
                self.assertEqual(row[0],"sending")
                calls=[]
                def fake(post):
                    calls.append(post.id); return "synthetic-remote"
                self.assertEqual(s.run_scheduler([self.post],self.now,db=db,publisher=fake,retry_id="original"),1)
                with self.assertRaises(ValueError):
                    safety.reconcile(db,"original","stale","absent","fixture inspection")
                if remotely_posted:
                    safety.reconcile(db,"original",row[1],"posted","fixture verified remote","synthetic-existing")
                    self.assertEqual(s.run_scheduler([self.post],self.now,db=db,publisher=fake,retry_id="original"),0)
                    self.assertEqual(calls,[])
                    self.assertEqual(db.execute("SELECT status,remote_id FROM deliveries").fetchone(),("sent","synthetic-existing"))
                else:
                    safety.reconcile(db,"original",row[1],"absent","fixture verified absent")
                    self.assertEqual(s.run_scheduler([self.post],self.now,db=db,publisher=fake,retry_id="original"),0)
                    self.assertEqual(s.run_scheduler([self.post],self.now,db=db,publisher=fake,retry_id="original"),0)
                    self.assertEqual(calls,["original"])
                self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM delivery_audit").fetchone()[0],2)

    def test_active_worker_refuses_reconciliation(self):
        s.claim(self.db,self.post)
        with safety.worker_guard(self.db):
            with self.assertRaisesRegex(ValueError,"active"):
                safety.reconcile(self.db,"original",self.stamp(),"absent","fixture inspection")
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0],"sending")

    def test_auth_circuit_does_not_claim_remaining_provider(self):
        posts=[self.post,s.Post("second","twitter",self.now,"second"),s.Post("other","bluesky",self.now,"other")]
        calls=[]
        def fake(p):
            calls.append(p.id)
            if p.platform=="twitter": raise s.PublishError("HTTP 401",status_code=401)
            return "fixture"
        self.assertEqual(self.run_scheduler(posts,fake),1)
        self.assertEqual(calls,["original","other"])
        self.assertIsNone(self.db.execute("SELECT id FROM deliveries WHERE id='second'").fetchone())
        self.assertEqual(self.run_scheduler(posts,fake),1)
        self.assertEqual(calls,["original","other"])
        safety.resume_provider(self.db,"twitter","fixture remediation")
        self.assertEqual(self.run_scheduler(posts,lambda p: "fixture-remote",retry_id="original"),0)

    def test_429_backoff_persisted_and_no_early_resume(self):
        posts=[self.post,s.Post("second","twitter",self.now,"second")]
        calls=[]
        def fake(p):
            calls.append(p.id)
            raise s.PublishError("HTTP 429",status_code=429,retry_after="120")
        self.assertEqual(self.run_scheduler(posts,fake),1)
        self.assertEqual(calls,["original"])
        other=s.open_state(self.path);self.addCleanup(other.close)
        self.assertEqual(safety.pause_active(other,"twitter",self.now)[0],429)
        with self.assertRaises(ValueError): safety.resume_provider(other,"twitter","fixture")
        self.assertEqual(self.run_scheduler(posts,fake,retry_id="original"),1)
        self.assertEqual(calls,["original"])
        self.assertIsNone(safety.retry_after_time("999999",self.now))
        self.assertEqual(datetime.fromisoformat(safety.retry_after_time("bad",self.now))-self.now,timedelta(minutes=5))

    def test_status_readonly_unresolved_and_overdue_health(self):
        s.claim(self.db,self.post)
        data=self.path.read_bytes()
        rows,pauses,count=safety.read_status(self.path)
        self.assertEqual(count,1);self.assertEqual(rows[0][1],"sending")
        self.assertEqual(self.path.read_bytes(),data)
        self.now+=timedelta(hours=2)
        self.assertEqual(self.run_scheduler([self.post],lambda p: self.fail("overdue must not publish"),max_lateness_minutes=60),1)
        r=subprocess.run([sys.executable,str(ROOT/"social_media_scheduler.py"),"--state",str(self.path),"--status"],capture_output=True,text=True)
        self.assertEqual(r.returncode,1)
        self.assertIn("1 unresolved",r.stdout)

    def test_status_distinguishes_missing_ledger_and_empty_healthy(self):
        missing = Path(self.tmp.name)/"never-created.sqlite3"
        cli=[sys.executable,str(ROOT/"social_media_scheduler.py"),"--status"]
        missing_result=subprocess.run(cli+["--state",str(missing)],capture_output=True,text=True)
        self.assertEqual(missing_result.returncode,1)
        self.assertIn("uninitialized",missing_result.stdout)
        self.assertFalse(missing.exists())
        healthy=subprocess.run(cli+["--state",str(self.path)],capture_output=True,text=True)
        self.assertEqual(healthy.returncode,0)
        self.assertIn("0 unresolved",healthy.stdout)

    def test_unattempted_overdue_slot_has_nonzero_health(self):
        old=s.Post("missed","twitter",self.now-timedelta(hours=2),"missed fixture")
        self.assertEqual(self.run_scheduler([old],lambda p:self.fail("overdue must not publish"),max_lateness_minutes=60),1)
        schedule=json.loads(self.config.read_text())
        schedule["settings"]["max_lateness_minutes"]=60
        schedule["scheduled_posts"]=[{"id":old.id,"platform":old.platform,"content":old.content,"time":old.time.isoformat()}]
        self.config.write_text(json.dumps(schedule))
        r=subprocess.run([sys.executable,str(ROOT/"social_media_scheduler.py"),"--config",str(self.config),"--state",str(self.path),"--status"],capture_output=True,text=True)
        self.assertEqual(r.returncode,1)
        self.assertIn("1 unsatisfied overdue",r.stdout)
        s.claim(self.db,old)
        s.finish(self.db,old,"sent",remote_id="synthetic-id")
        self.assertEqual(self.run_scheduler([old],lambda p:self.fail("already sent"),max_lateness_minutes=60),0)
        edited=s.Post(old.id,old.platform,old.time,"changed fixture")
        self.assertEqual(self.run_scheduler([edited],lambda p:self.fail("changed stale"),max_lateness_minutes=60),1)
        self.assertIn("Account binding",r.stdout)

    def test_bind_refuses_incomplete_legacy_history_and_account_mismatch(self):
        self.db.execute("INSERT INTO deliveries(id,fingerprint,status,updated_at) VALUES('old','unknown','sent',?)",(self.now.isoformat(),))
        with self.assertRaisesRegex(ValueError,"legacy history"):
            safety.bind(self.db,{"twitter":"fixture-x"},"fixture old account/history reviewed")
        self.db.execute("DELETE FROM deliveries WHERE id='old'")
        safety.bind(self.db,{"twitter":"fixture-x"},"fixture old account/history reviewed")
        with self.assertRaises(ValueError): safety.bind(self.db,{"twitter":"different"},"fixture")
        with patch.dict("os.environ",{"SCHEDULER_X_ACCOUNT":"different"},clear=True):
            with self.assertRaises(ValueError): safety.require_binding(self.db,{"twitter":"fixture-x"},check_env=True)

    def test_cli_bind_and_reconcile_never_publish(self):
        cli=[sys.executable,str(ROOT/"social_media_scheduler.py"),"--config",str(self.config),"--state",str(self.path)]
        bind=subprocess.run(cli+["--bind-ledger","--confirm-inactive","--evidence","synthetic-history"],capture_output=True,text=True)
        self.assertEqual(bind.returncode,0,bind.stderr)
        s.claim(self.db,self.post)
        reconcile=subprocess.run(cli+["--reconcile-id","original","--outcome","posted","--expected-updated-at",self.stamp(),
                                      "--remote-id","fake-remote","--confirm-inactive","--evidence","synthetic-screen"],
                                 capture_output=True,text=True)
        self.assertEqual(reconcile.returncode,0,reconcile.stderr)
        self.assertEqual(self.db.execute("SELECT status,remote_id FROM deliveries").fetchone(),("sent","fake-remote"))
        with patch("social_media_scheduler.publish") as publisher:
            with patch.dict("os.environ",{},clear=True):
                self.assertEqual(s.main(["--config",str(self.config),"--state",str(self.path),"--live"]),2)
            publisher.assert_not_called()

    def test_actual_account_identity_checked_before_write(self):
        from unittest.mock import Mock
        write = Mock(return_value={"data":{"id":"synthetic-post"}})
        verify = Mock(return_value={"data":{"id":"wrong-account"}})
        with patch.dict("os.environ",{"X_USER_ACCESS_TOKEN":"synthetic-test-only"},clear=True):
            with self.assertRaises(s.PublishError) as ctx:
                s.publish(self.post,request=write,expected_account="fixture-x",verify_request=verify)
            self.assertEqual(ctx.exception.status_code,403)
            write.assert_not_called()
            verify.return_value={"data":{"id":"fixture-x"}}
            self.assertEqual(s.publish(self.post,request=write,expected_account="fixture-x",verify_request=verify),"synthetic-post")
        write.assert_called_once()

    def test_schema_drift_blank_remote_id_is_uncertain(self):
        self.assertEqual(self.run_scheduler([self.post],lambda p:" \t "),1)
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0],"uncertain")


if __name__ == "__main__":
    unittest.main()
