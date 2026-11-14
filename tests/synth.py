#!/usr/bin/env python3
"""Build a synthetic ~/.claude under a scratch HOME for benchmarking.

    tests/synth.py HOME [--transcripts N] [--orphans N] [--seed S]

Never point HOME at a real home directory: it writes HOME/.claude/.

Layout: N transcripts spread over ~N/80 project dirs, one lifecycle start per
transcript (spread over the last 180 days) and a clean end for all but
--orphans of them. Of the orphans, ~10% have a moved transcript (recorded path
gone, file in another project dir) and ~7% never wrote one.
"""
import argparse, json, os, random, sys, time, uuid

ap = argparse.ArgumentParser()
ap.add_argument("home")
ap.add_argument("--transcripts", type=int, default=5000)
ap.add_argument("--orphans", type=int, default=300)
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()

claude = os.path.join(a.home, ".claude")
if os.path.realpath(a.home) == os.path.realpath(os.path.expanduser("~")):
    sys.exit("refusing to write into the real HOME")
rnd = random.Random(a.seed)
now = time.time()
cur_boot = open("/proc/sys/kernel/random/boot_id").read().strip()
old_boot = "00000000-0000-0000-0000-000000000000"

ndirs = max(1, a.transcripts // 80)
dirs = [f"/home/u/work/proj{i:03d}" for i in range(ndirs)]
slug = lambda p: "".join(c if c.isalnum() else "-" for c in p)

user_line = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 200}})
asst_line = json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "y" * 800}})

def write_transcript(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        n = 0
        while n < size:
            fh.write(user_line + "\n" + asst_line + "\n" + asst_line + "\n")
            n += len(user_line) + 2 * len(asst_line) + 3

orphan_idx = set(rnd.sample(range(a.transcripts), a.orphans))
log = []
for i in range(a.transcripts):
    sid = str(uuid.UUID(int=rnd.getrandbits(128)))
    cwd = rnd.choice(dirs)
    tpath = os.path.join(claude, "projects", slug(cwd), sid + ".jsonl")
    ts = now - rnd.uniform(0, 180 * 86400)
    orphan = i in orphan_idx
    size = rnd.randint(50_000, 3_000_000) if orphan else rnd.randint(5_000, 60_000)
    kind = rnd.random() if orphan else 1.0
    if kind < 0.07:
        pass                                    # never wrote a transcript
    elif kind < 0.17:                           # moved: lives under another dir
        other = rnd.choice([d for d in dirs if d != cwd] or dirs)
        write_transcript(os.path.join(claude, "projects", slug(other), sid + ".jsonl"), size)
    else:
        write_transcript(tpath, size)
    os.utime(tpath, (ts + 600, ts + 600)) if os.path.exists(tpath) else None
    boot = cur_boot if (orphan and rnd.random() < 0.2) else old_boot
    log.append({"event": "start", "session_id": sid, "ts": ts, "transcript_path": tpath,
                "cwd": cwd, "source": "startup", "model": "m", "pid": 999999,
                "proc_start": "1", "boot_id": boot})
    if not orphan:
        log.append({"event": "end", "session_id": sid, "ts": ts + 600,
                    "reason": "prompt_input_exit"})
log.sort(key=lambda r: r["ts"])
os.makedirs(os.path.join(claude, "session-sentinel"), exist_ok=True)
os.makedirs(os.path.join(claude, "sessions"), exist_ok=True)
with open(os.path.join(claude, "session-sentinel", "lifecycle.jsonl"), "w") as fh:
    for r in log:
        fh.write(json.dumps(r) + "\n")
print(f"{a.transcripts} transcripts in {ndirs} project dirs, {a.orphans} orphans, "
      f"{len(log)} lifecycle lines")
