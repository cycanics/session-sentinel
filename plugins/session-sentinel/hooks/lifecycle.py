#!/usr/bin/env python3
"""Record Claude Code session start/end to a durable log.

Invoked by the session-sentinel plugin's SessionStart and SessionEnd hooks.
A session killed by a reboot, OOM, `kill -9`, or a closed terminal never fires
SessionEnd -- so a start with no matching end is an unclean exit.

At start it also records the transcript path and cwd (so claude-orphans can
find the transcript without searching), the owning claude PID with its process
start time (so liveness survives PID reuse), and the kernel boot_id (so an
orphan that died across a reboot is told apart from one that crashed).

Once a day SessionStart compacts the log in a detached child.

This must never disrupt a session: all failures are swallowed and exit is
always 0.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "lib"))
import sentinel  # noqa: E402


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return None


def proc_start(pid):
    """Field 22 of /proc/<pid>/stat -- start time in clock ticks since boot."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            stat = fh.read()
        # comm may contain spaces and parens; parse after the final ')'.
        return stat[stat.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def claude_pid():
    """Walk up the process tree to the owning `claude` process."""
    pid = os.getppid()
    for _ in range(40):  # bounded: never loop on a malformed proc tree
        if pid <= 1:
            break
        try:
            with open(f"/proc/{pid}/comm") as fh:
                if fh.read().strip() == "claude":
                    return pid
            with open(f"/proc/{pid}/status") as fh:
                ppid = next(l.split()[1] for l in fh if l.startswith("PPid:"))
            pid = int(ppid)
        except (OSError, StopIteration, ValueError):
            break
    return None


def headless(pid):
    """True if the owning claude runs with -p/--print (exits with reason "other")."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            args = fh.read().split(b"\0")
    except OSError:
        return None
    return any(a in (b"-p", b"--print") for a in args[1:])


def compact_in_background():
    """Detach so session start never waits on compaction."""
    if os.fork() != 0:
        return
    try:
        os.setsid()
        if os.fork() != 0:
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        days = int(os.environ.get("SESSION_SENTINEL_KEEP_DAYS", sentinel.DEFAULT_KEEP_DAYS))
        sentinel.compact(days)
    except Exception:
        pass
    os._exit(0)


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return

    event = payload.get("hook_event_name")
    sid = payload.get("session_id")
    if not sid or event not in ("SessionStart", "SessionEnd"):
        return

    rec = {
        "event": "start" if event == "SessionStart" else "end",
        "session_id": sid,
        "ts": time.time(),
    }

    if event == "SessionStart":
        pid = claude_pid()
        rec.update({
            "transcript_path": payload.get("transcript_path"),
            "cwd": payload.get("cwd"),
            "source": payload.get("source"),
            "model": payload.get("model"),
            "pid": pid,
            "proc_start": proc_start(pid) if pid else None,
            "headless": headless(pid) if pid else None,
            "boot_id": boot_id(),
        })
    else:
        rec["reason"] = payload.get("reason")

    try:
        sentinel.append(rec)
    except OSError:
        return

    if event == "SessionStart" and os.environ.get("SESSION_SENTINEL_KEEP_DAYS") != "0":
        if sentinel.compaction_due():
            compact_in_background()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
