#!/bin/bash
# Smoke test for a built dist/mobpool.app (used by CI workflows).
# Assumes the app was just built into dist/ and a Python 3.10+ is on PATH.
set -euo pipefail

APP=dist/mobpool.app
CLI="$APP/Contents/Resources/bin/mobpool"
plutil -lint "$APP/Contents/Info.plist"
codesign --verify "$APP"
test -x "$APP/Contents/MacOS/Mobpool"
"$CLI" --help >/dev/null
"$CLI" gui --help >/dev/null

# GUI server: real startup, HTTP 200, then SIGTERM must stop it.
LOG=$(mktemp)
"$CLI" gui --port 0 --no-open >"$LOG" 2>&1 &
PID=$!
trap 'kill "$PID" 2>/dev/null || true' EXIT
URL=""
for _ in $(seq 1 75); do
  URL=$(sed -n 's/.*running at \(http[^ ]*\).*/\1/p' "$LOG" | head -1)
  [ -n "$URL" ] && break
  sleep 0.2
done
cat "$LOG"
test -n "$URL"
curl -fsS "$URL" >/dev/null
kill -TERM "$PID"
for _ in $(seq 1 50); do
  kill -0 "$PID" 2>/dev/null || break
  sleep 0.2
done
if kill -0 "$PID" 2>/dev/null; then
  echo "GUI server did not exit on SIGTERM" >&2
  exit 1
fi
trap - EXIT

# Orphan guard: with MOBPOOL_GUI_WATCH_STDIN=1 (what the app sets), stdin
# EOF must shut the server down on its own. This mirrors the app exactly:
# stdin is a pipe held open by the parent, and EOF arrives when the parent
# goes away. A small Python driver owns the pipe end so the check does not
# depend on shell background-job stdin handling (which differs between
# macOS bash 3.2 hosts and runners).
python3 - <<'PY'
import os
import subprocess
import sys

cli = "dist/mobpool.app/Contents/Resources/bin/mobpool"
env = dict(os.environ, MOBPOOL_GUI_WATCH_STDIN="1")
proc = subprocess.Popen(
    [cli, "gui", "--port", "0", "--no-open"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    env=env,
    text=True,
)
try:
    first = proc.stdout.readline()
    print("server first line:", first.strip())
    if "running at" not in first:
        proc.kill()
        out, _ = proc.communicate(timeout=10)
        print("unexpected server output:\n" + out, file=sys.stderr)
        sys.exit(1)
    proc.stdin.close()
    rc = proc.wait(timeout=15)
    print(f"server exited on stdin EOF rc={rc}")
except subprocess.TimeoutExpired:
    proc.kill()
    out, _ = proc.communicate(timeout=10)
    print("server did not exit on stdin EOF; output:\n" + out, file=sys.stderr)
    sys.exit(1)
PY
