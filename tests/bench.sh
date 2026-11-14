#!/usr/bin/env bash
# Time claude-orphans against a synthetic ~/.claude in a scratch HOME.
#   tests/bench.sh [TRANSCRIPTS] [ORPHANS]      (defaults 5000 300)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
bin="$here/../plugins/session-sentinel/bin/claude-orphans"
home=$(mktemp -d "${TMPDIR:-/tmp}/sentinel-bench-XXXXXX")
trap 'rm -rf "$home"' EXIT
python3 "$here/synth.py" "$home" --transcripts "${1:-5000}" --orphans "${2:-300}"
t() { local s e; s=$(date +%s.%N); HOME="$home" "$bin" "$@" >/dev/null; e=$(date +%s.%N)
      printf '%6.2fs' "$(echo "$e - $s" | bc)"; }
echo "first run (cold index): $(t)"
echo "repeat runs (warm):     $(t) $(t) $(t)"
echo "compact:                $(HOME="$home" "$bin" --compact)"
echo "after compaction:       $(t) $(t) $(t)"
