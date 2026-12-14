#!/bin/sh
# mobpool CLI entrypoint bundled in Mobpool.app.
#
# This is deliberately separate from the GUI binary (Contents/MacOS/Mobpool):
# bare `mobpool` must keep meaning `audit`, and Finder launches of the .app
# pass process-serial-number arguments that argparse would reject.
# Symlink THIS file onto PATH to use the bundled CLI from agents/scripts.
set -eu

BIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RESOURCES_DIR=$(dirname -- "$BIN_DIR")
PYZ="$RESOURCES_DIR/mobpool.pyz"

find_python() {
    # First candidate reporting Python >= 3.10 wins. /usr/bin/python3 is
    # tried last and usually rejected: macOS ships 3.9.x there, which would
    # also trigger a Command Line Tools install prompt.
    for cand in "${MOBPOOL_PYTHON:-}" /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 python3 /usr/bin/python3; do
        [ -n "$cand" ] || continue
        case "$cand" in
            */*) [ -x "$cand" ] || continue ;;
            *) command -v "$cand" >/dev/null 2>&1 || continue ;;
        esac
        if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            case "$cand" in
                */*) printf '%s\n' "$cand" ;;
                *) command -v "$cand" ;;
            esac
            return 0
        fi
    done
    return 1
}

PYTHON=$(find_python) || {
    echo "mobpool: Python 3.10+ not found. Install one (e.g. 'brew install python' or from python.org), or set MOBPOOL_PYTHON." >&2
    exit 127
}

# Agents may launch this from Finder-like environments with a minimal PATH;
# make Homebrew tools (simslim, adb, ...) reachable either way.
PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH

exec "$PYTHON" "$PYZ" "$@"
