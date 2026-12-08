#!/usr/bin/env python3
"""End-to-end tests for session-sentinel. Each test runs against a scratch
HOME; the real ~/.claude is never touched.

    python3 tests/test_sentinel.py        (or: python3 -m unittest -v tests/test_sentinel.py)
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins", "session-sentinel")
HOOK = os.path.join(ROOT, "hooks", "lifecycle.py")
ORPHANS = os.path.join(ROOT, "bin", "claude-orphans")
DAY = 86400


def read(path):
    with open(path) as fh:
        return fh.read()


def proc_start(pid):
    stat = read(f"/proc/{pid}/stat")
    return stat[stat.rindex(")") + 2:].split()[19]


BOOT = read("/proc/sys/kernel/random/boot_id").strip()


class SentinelTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sentinel-test-")
        self.claude = os.path.join(self.home, ".claude")
        self.state = os.path.join(self.claude, "session-sentinel")
        self.log = os.path.join(self.state, "lifecycle.jsonl")
        os.makedirs(os.path.join(self.claude, "sessions"))
        self.env = dict(os.environ, HOME=self.home, SESSION_SENTINEL_KEEP_DAYS="0")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        shutil.rmtree(self.home)

    # -- helpers --------------------------------------------------------

    def cwd(self, name="proj"):
        d = os.path.join(self.home, "work", name)
        os.makedirs(d, exist_ok=True)
        return d

    def tpath(self, cwd, sid):
        slug = "".join(c if c.isalnum() else "-" for c in cwd)
        return os.path.join(self.claude, "projects", slug, sid + ".jsonl")

    def write_transcript(self, path, turns=3):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            for i in range(turns):
                fh.write(json.dumps({"type": "user", "message": {"content": f"q{i}"}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "content": "r"}]}}) + "\n")  # not a turn
                fh.write(json.dumps({"type": "assistant", "message": {"content": "a"}}) + "\n")

    def hook(self, event, sid, cwd=None, reason=None, env=None):
        payload = {"hook_event_name": event, "session_id": sid}
        if event == "SessionStart":
            payload.update(cwd=cwd, transcript_path=self.tpath(cwd, sid), source="startup")
        else:
            payload["reason"] = reason
        r = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), text=True,
                           env=env or self.env, capture_output=True, timeout=10)
        self.assertEqual(r.returncode, 0)

    def start(self, cwd=None, turns=3, sid=None):
        sid = sid or str(uuid.uuid4())
        cwd = cwd or self.cwd()
        self.hook("SessionStart", sid, cwd)
        if turns:
            self.write_transcript(self.tpath(cwd, sid), turns)
        return sid

    def raw(self, rec):
        os.makedirs(self.state, exist_ok=True)
        with open(self.log, "a") as fh:
            fh.write(json.dumps(rec) + "\n")

    def register_live(self, sid, pid, proc_start_value):
        """Mimic Claude Code's own live registry (~/.claude/sessions/<pid>.json)."""
        with open(os.path.join(self.claude, "sessions", f"{pid}.json"), "w") as fh:
            json.dump({"pid": pid, "sessionId": sid, "procStart": proc_start_value}, fh)

    def orphans(self, *args):
        r = subprocess.run([sys.executable, ORPHANS, "--json", *args], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return {o["session_id"]: o for o in json.loads(r.stdout)}

    # -- tests ----------------------------------------------------------

    def test_clean_exit_is_not_an_orphan(self):
        sid = self.start()
        self.hook("SessionEnd", sid, reason="prompt_input_exit")
        self.assertNotIn(sid, self.orphans())

    def test_hangup_end_reason_other_is_unclean(self):
        sid = self.start()
        self.hook("SessionEnd", sid, reason="other")
        self.assertIn(sid, self.orphans())

    def test_headless_run_ending_with_other_is_clean(self):
        sid, cwd = str(uuid.uuid4()), self.cwd()
        self.write_transcript(self.tpath(cwd, sid))
        start = {"event": "start", "session_id": sid, "ts": time.time() - 10, "cwd": cwd,
                 "transcript_path": self.tpath(cwd, sid), "boot_id": BOOT, "headless": True}
        self.raw(start)
        self.assertIn(sid, self.orphans(), "killed -p run (no end) is an orphan")
        self.raw({"event": "end", "session_id": sid, "ts": time.time(), "reason": "other"})
        self.assertNotIn(sid, self.orphans())

    def test_kill_without_session_end(self):
        sid = self.start(turns=4)
        p = subprocess.Popen(["sleep", "60"])
        self.procs.append(p)
        self.register_live(sid, p.pid, proc_start(p.pid))
        self.assertNotIn(sid, self.orphans(), "running session must not be listed")
        p.send_signal(signal.SIGKILL)
        p.wait()
        o = self.orphans()[sid]
        self.assertEqual(o["cause"], "crash")
        self.assertEqual(o["user_turns"], 4)  # tool results are not turns
        self.assertTrue(o["transcript_exists"])

    def test_resumed_then_killed_is_orphan_again(self):
        sid = self.start()
        self.hook("SessionEnd", sid, reason="prompt_input_exit")
        time.sleep(0.01)
        self.hook("SessionStart", sid, self.cwd())  # claude --resume
        self.assertIn(sid, self.orphans())

    def test_reboot_with_stale_recycled_pid(self):
        sid, cwd = str(uuid.uuid4()), self.cwd()
        self.write_transcript(self.tpath(cwd, sid))
        self.raw({"event": "start", "session_id": sid, "ts": time.time() - 3600,
                  "cwd": cwd, "transcript_path": self.tpath(cwd, sid),
                  "boot_id": "00000000-dead-beef-0000-000000000000"})
        # The registry entry survived the reboot and its PID now belongs to an
        # unrelated process: the procStart mismatch must expose it.
        p = subprocess.Popen(["sleep", "60"])
        self.procs.append(p)
        self.register_live(sid, p.pid, "1")
        o = self.orphans()[sid]
        self.assertEqual(o["cause"], "reboot")
        self.assertIn(sid, self.orphans())
        self.assertNotIn(sid, self.orphans("--this-boot"))

    def test_moved_transcript_is_found_and_indexed(self):
        cwd, other = self.cwd("a"), self.cwd("b")
        sid = self.start(cwd, turns=0)
        moved = self.tpath(other, sid)
        self.write_transcript(moved, 2)
        o = self.orphans()[sid]
        self.assertEqual(os.path.realpath(o["transcript"]), os.path.realpath(moved))
        self.assertEqual(o["user_turns"], 2)
        idx = json.loads(read(os.path.join(self.state, "index.json")))
        self.assertEqual(idx[sid]["path"], moved)
        # Grows: only the appended part is counted, total still right.
        self.write_transcript(moved, 1)
        self.assertEqual(self.orphans()[sid]["user_turns"], 3)

    def test_missing_transcript_search_is_lazy(self):
        sid = self.start(self.cwd("a"), turns=0)
        self.assertNotIn(sid, self.orphans())          # nothing written: hidden
        self.assertIn(sid, self.orphans("--all"))
        idx = json.loads(read(os.path.join(self.state, "index.json")))
        self.assertIn("missing_checked", idx[sid])
        # Appears elsewhere later: not re-searched within the retry window...
        self.write_transcript(self.tpath(self.cwd("b"), sid))
        self.assertNotIn(sid, self.orphans())
        # ...unless asked to.
        self.assertIn(sid, self.orphans("--rescan"))

    def test_compaction(self):
        now = time.time()
        cwd = self.cwd()
        old_closed, old_orphan, new_closed = (str(uuid.uuid4()) for _ in range(3))
        for sid, ts, end in ((old_closed, now - 90 * DAY, True),
                             (old_orphan, now - 90 * DAY, False),
                             (new_closed, now - 2 * DAY, True)):
            self.write_transcript(self.tpath(cwd, sid))
            self.raw({"event": "start", "session_id": sid, "ts": ts, "cwd": cwd,
                      "transcript_path": self.tpath(cwd, sid), "boot_id": BOOT})
            if end:
                self.raw({"event": "end", "session_id": sid, "ts": ts + 60,
                          "reason": "prompt_input_exit"})
        self.raw({"event": "end", "session_id": "stray", "ts": now - 90 * DAY,
                  "reason": "prompt_input_exit"})
        before = self.orphans()
        r = subprocess.run([sys.executable, ORPHANS, "--compact", "--keep-days", "30"],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        recs = [json.loads(l) for l in read(self.log).splitlines()]
        sids = {x.get("session_id") for x in recs}
        self.assertNotIn(old_closed, sids)
        self.assertNotIn("stray", sids)
        self.assertIn(old_orphan, sids)
        self.assertIn(new_closed, sids)
        self.assertEqual(recs[0]["event"], "meta")
        self.assertAlmostEqual(recs[0]["tracking_since"], now - 90 * DAY, delta=1)
        self.assertEqual(self.orphans(), before)

    def test_session_start_compacts_in_background(self):
        cwd = self.cwd()
        old = str(uuid.uuid4())
        self.raw({"event": "start", "session_id": old, "ts": time.time() - 90 * DAY, "cwd": cwd})
        self.raw({"event": "end", "session_id": old, "ts": time.time() - 90 * DAY,
                  "reason": "logout"})
        env = dict(self.env, SESSION_SENTINEL_KEEP_DAYS="30")
        self.hook("SessionStart", str(uuid.uuid4()), cwd, env=env)
        for _ in range(50):
            if os.path.exists(os.path.join(self.state, "last-compact")):
                break
            time.sleep(0.1)
        time.sleep(0.1)
        self.assertNotIn(old, read(self.log))

    def test_appends_survive_concurrent_compaction(self):
        cwd = self.cwd()
        n = 40
        threads = [threading.Thread(target=self.hook, args=("SessionStart", f"s{i}", cwd))
                   for i in range(n)]
        stop = False

        def compactor():
            while not stop:
                subprocess.run([sys.executable, ORPHANS, "--compact"], env=self.env,
                               capture_output=True)
        c = threading.Thread(target=compactor)
        c.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stop = True
        c.join()
        sids = {json.loads(l).get("session_id") for l in read(self.log).splitlines()}
        self.assertEqual({f"s{i}" for i in range(n)}, sids - {None})


RESUME_TABS = os.path.join(ROOT, "bin", "claude-resume-tabs")


def load_resume_tabs():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("claude_resume_tabs", RESUME_TABS)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class ResumeFromTest(unittest.TestCase):
    """claude-resume-tabs --from: sessions picked by another tool."""

    def setUp(self):
        self.tabs = load_resume_tabs()
        self.dir = tempfile.mkdtemp(prefix="sentinel-from-")
        self.live = os.path.join(self.dir, "live")
        os.makedirs(self.live)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def args(self, **kw):
        import argparse
        base = dict(from_="x", session=None, min_turns=1, force=False, limit=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def write(self, data):
        path = os.path.join(self.dir, "list.json")
        with open(path, "w") as fh:
            json.dump(data, fh)
        return path

    def test_records_without_turn_counts_are_kept(self):
        recs = [{"session_id": "aaa-1", "cwd": self.live, "title": "fix the thing"},
                {"session_id": "bbb-2", "cwd": self.live}]
        got, skipped = self.tabs.select(self.tabs.load_from(self.write(recs)), self.args())
        self.assertEqual([s["session_id"] for s in got], ["aaa-1", "bbb-2"])
        self.assertEqual(skipped, [])

    def test_gone_cwd_is_skipped_and_order_kept(self):
        recs = [{"session_id": "aaa-1", "cwd": os.path.join(self.dir, "gone")},
                {"session_id": "ccc-3", "cwd": self.live},
                {"session_id": "bbb-2", "cwd": self.live}]
        got, skipped = self.tabs.select(recs, self.args(limit=1))
        self.assertEqual([s["session_id"] for s in got], ["ccc-3"])
        self.assertEqual([s["session_id"] for s in skipped], ["aaa-1"])

    def test_session_prefix_filters_from_records(self):
        recs = [{"session_id": "aaa-1", "cwd": self.live}, {"session_id": "bbb-2", "cwd": self.live}]
        got, _ = self.tabs.select(recs, self.args(session=["bb"]))
        self.assertEqual([s["session_id"] for s in got], ["bbb-2"])

    def test_bad_input_is_refused(self):
        for bad in ([{"cwd": self.live}], {"session_id": "a", "cwd": self.live}, [{"session_id": "a", "cwd": ""}],
                    [{"session_id": "--dangerously-skip-permissions", "cwd": self.live}],
                    [{"session_id": "a", "cwd": self.live, "title": 7}]):
            with self.assertRaises(SystemExit):
                self.tabs.load_from(self.write(bad))
        path = os.path.join(self.dir, "broken.json")
        with open(path, "w") as fh:
            fh.write("[{")
        with self.assertRaises(SystemExit):
            self.tabs.load_from(path)

    def test_from_does_not_combine_with_orphan_filters(self):
        r = subprocess.run([sys.executable, RESUME_TABS, "--from", "-", "--this-boot"],
                           input="[]", capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("do not combine with --from", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
