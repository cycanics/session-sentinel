"""Shared state handling for session-sentinel.

Everything lives in ~/.claude/session-sentinel/:

  lifecycle.jsonl  append-only log of SessionStart / SessionEnd, written by the
                   hooks; compacted (closed sessions older than N days dropped)
  lifecycle.lock   flock serialising appends against compaction
  index.json       per-orphan-candidate cache: where its transcript is and the
                   stat + turn count last seen, so a repeat run is stat-only
  last-compact     mtime marks the last automatic compaction

Cost model: reading the log is O(entries), which compaction keeps at
O(sessions in the last N days + open/orphaned sessions). Transcripts are only
touched for orphan candidates, by path; a directory search happens only for a
candidate whose recorded path is gone, at most once a day per candidate, and
costs one stat per project directory -- never a listing of all transcripts.
"""

import fcntl
import json
import os
import time

DEFAULT_KEEP_DAYS = 30
SEARCH_RETRY_SECS = 86400

# SessionEnd reasons that mean the session was closed on purpose. Anything
# else -- notably "other", which Claude reports when SIGHUP/SIGTERM tears it
# down (e.g. the terminal crashed) -- is not a clean exit. "clear" and
# "resume" retire one run but continue the work in another.
CLEAN_END_REASONS = {"prompt_input_exit", "clear", "resume", "logout"}


def claude_dir():
    return os.path.expanduser("~/.claude")


def state_dir():
    return os.path.join(claude_dir(), "session-sentinel")


def log_path():
    return os.path.join(state_dir(), "lifecycle.jsonl")


def _lock():
    os.makedirs(state_dir(), exist_ok=True)
    fh = open(os.path.join(state_dir(), "lifecycle.lock"), "a")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def read_jsonl(path):
    try:
        fh = open(path, errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                yield rec


def append(rec):
    """Append one record. Holds the lock so a concurrent compaction's rename
    cannot swallow it."""
    lock = _lock()
    try:
        with open(log_path(), "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    finally:
        lock.close()


# --- reading the log -------------------------------------------------------


def collect(path=None):
    """-> (sessions, tracking_since)

    sessions: sid -> {"start": latest start record, "start_ts", "end_ts",
                      "paths": [transcript paths, newest first],
                      "cwds": [cwds, newest first]}

    A session id is not unique to one run: --resume, --continue and /clear
    fire a fresh SessionStart under the same id after an earlier SessionEnd.
    So only a clean end *newer* than the latest start closes a session.
    """
    sessions, since = {}, None
    for rec in read_jsonl(path or log_path()):
        ev = rec.get("event")
        if ev == "meta":
            t = rec.get("tracking_since")
            if t and (since is None or t < since):
                since = t
            continue
        sid = rec.get("session_id")
        if not sid:
            continue
        ts = rec.get("ts") or 0
        s = sessions.setdefault(sid, {"start": None, "start_ts": None,
                                      "end_ts": None, "any_end_ts": None, "last_ts": 0,
                                      "paths": [], "cwds": []})
        s["last_ts"] = max(s["last_ts"], ts)
        if ev == "start":
            if s["start_ts"] is None or ts >= s["start_ts"]:
                s["start_ts"], s["start"] = ts, rec
            for key, lst in (("transcript_path", s["paths"]), ("cwd", s["cwds"])):
                v = rec.get(key)
                if v and v not in lst:
                    lst.insert(0, v)
            if ts and (since is None or ts < since):
                since = ts
        elif ev == "end":
            if s["any_end_ts"] is None or ts > s["any_end_ts"]:
                s["any_end_ts"] = ts
            if rec.get("reason") in CLEAN_END_REASONS and (
                    s["end_ts"] is None or ts > s["end_ts"]):
                s["end_ts"] = ts
    return sessions, since or 0


def is_closed(s):
    """A clean end newer than the latest start. A headless (`claude -p`) run
    always ends with reason "other", so for those any end counts."""
    end = s["end_ts"]
    if s["start"] is not None and s["start"].get("headless"):
        end = s["any_end_ts"]
    return end is not None and (s["start_ts"] is None or end > s["start_ts"])


# --- compaction ------------------------------------------------------------


def compact(keep_days=DEFAULT_KEEP_DAYS, now=None):
    """Drop every record of sessions that closed cleanly more than keep_days
    ago (and stray ends whose start predates the log). Open and orphaned
    sessions are kept whole. -> (lines_before, lines_after)"""
    now = now or time.time()
    cutoff = now - keep_days * 86400
    lock = _lock()
    try:
        path = log_path()
        sessions, since = collect(path)
        drop = {sid for sid, s in sessions.items()
                if is_closed(s) and s["last_ts"] < cutoff}
        before = after = 0
        tmp = path + ".tmp"
        with open(tmp, "w") as out:
            if since:
                out.write(json.dumps({"event": "meta", "tracking_since": since}) + "\n")
                after += 1
            for rec in read_jsonl(path):
                before += 1
                if rec.get("event") == "meta" or rec.get("session_id") in drop:
                    continue
                out.write(json.dumps(rec) + "\n")
                after += 1
        os.replace(tmp, path)
        touch(os.path.join(state_dir(), "last-compact"))
        return before, after
    finally:
        lock.close()


def compaction_due(interval=86400):
    try:
        return time.time() - os.stat(os.path.join(state_dir(), "last-compact")).st_mtime > interval
    except OSError:
        return True


def touch(path):
    with open(path, "a"):
        pass
    os.utime(path, None)


# --- transcripts -----------------------------------------------------------


def project_slug(cwd):
    """Claude Code's project directory name for a cwd."""
    return "".join(c if c.isalnum() else "-" for c in cwd)


def load_index():
    try:
        with open(os.path.join(state_dir(), "index.json")) as fh:
            idx = json.load(fh)
        return idx if isinstance(idx, dict) else {}
    except (OSError, ValueError):
        return {}


def save_index(idx):
    path = os.path.join(state_dir(), "index.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(state_dir(), exist_ok=True)
        with open(tmp, "w") as fh:
            json.dump(idx, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _is_turn(line):
    """A user entry the human typed: not meta, not a bare tool result."""
    try:
        d = json.loads(line)
    except ValueError:
        return False
    if not isinstance(d, dict) or d.get("type") != "user" or d.get("isMeta"):
        return False
    content = (d.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return any(isinstance(c, dict) and c.get("type") == "text" for c in content)
    return False


def count_turns(path, offset=0, turns=0):
    """Count user turns from byte `offset` on. -> (turns, offset after the
    last complete line), so the next call only reads what was appended."""
    with open(path, "rb") as fh:
        fh.seek(offset)
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # partial line still being written; count it next time
            offset += len(raw)
            if b'"user"' in raw and _is_turn(raw):
                turns += 1
    return turns, offset


class Locator:
    """Finds and measures orphan candidates' transcripts via the index."""

    def __init__(self, rescan=False):
        self.idx = load_index()
        self.used = {}
        self.rescan = rescan
        self.now = time.time()
        self.searches = 0
        self._dirs = None

    def _project_dirs(self):
        if self._dirs is None:
            root = os.path.join(claude_dir(), "projects")
            try:
                self._dirs = [e.path for e in os.scandir(root) if e.is_dir()]
            except OSError:
                self._dirs = []
        return self._dirs

    def _locate(self, sid, s, cached):
        """Transcript path for sid, or None. Cheapest evidence first."""
        name = sid + ".jsonl"
        tried = []
        if cached.get("path"):
            tried.append(cached["path"])
        tried += s["paths"]  # every path any start recorded for this id
        tried += [os.path.join(claude_dir(), "projects", project_slug(c), name)
                  for c in s["cwds"]]
        for p in tried:
            if os.path.isfile(p):
                return p, False
        # Recorded transcript moved (e.g. resumed from another cwd, which makes
        # the hook report a path under the new cwd while Claude keeps writing
        # the original file). Search lazily: once per candidate per day.
        if not self.rescan and cached.get("missing_checked", 0) > self.now - SEARCH_RETRY_SECS:
            return None, False
        self.searches += 1
        hits = [p for p in (os.path.join(d, name) for d in self._project_dirs())
                if os.path.isfile(p)]
        return (max(hits, key=os.path.getmtime) if hits else None), True

    def stats(self, sid, s):
        """-> (path, mtime, size, turns) or None if no transcript exists."""
        cached = self.idx.get(sid, {})
        path, searched = self._locate(sid, s, cached)
        if path is None:
            entry = {"missing_checked": self.now if searched else cached.get("missing_checked", 0)}
            self.used[sid] = entry
            return None
        st = os.stat(path)
        if (cached.get("path") == path and cached.get("mtime") == st.st_mtime
                and cached.get("size") == st.st_size):
            entry = cached                                  # stat-only hit
        else:
            offset, turns = 0, 0
            if cached.get("path") == path and st.st_size >= cached.get("offset", 0):
                offset, turns = cached.get("offset", 0), cached.get("turns", 0)
            turns, offset = count_turns(path, offset, turns)
            entry = {"path": path, "mtime": st.st_mtime, "size": st.st_size,
                     "offset": offset, "turns": turns}
        self.used[sid] = entry
        return path, st.st_mtime, st.st_size, entry["turns"]

    def save(self, candidates):
        # Only current orphan candidates are kept, so the index stays as small
        # as the orphan list. Candidates not looked at this run (filtered out
        # by --cwd) keep their old entry.
        new = {sid: self.used.get(sid, self.idx.get(sid)) for sid in candidates
               if sid in self.used or sid in self.idx}
        if new != self.idx:
            save_index(new)
