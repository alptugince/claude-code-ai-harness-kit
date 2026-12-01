#!/bin/sh
# Launcher for the ai-harness-kit hooks: harness_run.sh <script.py> [preferred-python]
# Runs the named script from this folder with the first working Python 3.8+ interpreter:
# the optional preferred one, then $HARNESS_PYTHON, python3, python, py. Each candidate is
# probed first, so the Windows Store "python3" stub (which only prints an error) is skipped.

script="$1"
preferred="$2"
if [ -z "$script" ]; then
    echo "ai-harness-kit: harness_run.sh needs the hook script name as its first argument." >&2
    exit 1
fi
case "$0" in
    */*) here="${0%/*}" ;;
    *) here="." ;;
esac
target="$here/$script"

for p in "$preferred" "$HARNESS_PYTHON" python3 python py; do
    [ -n "$p" ] || continue
    if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 8))' </dev/null >/dev/null 2>&1; then
        exec "$p" "$target"
    fi
done

echo "ai-harness-kit: no working Python 3.8+ found for $script (tried the installer's Python, \$HARNESS_PYTHON, python3, python, py). Install Python or set HARNESS_PYTHON to its full path." >&2
exit 1
