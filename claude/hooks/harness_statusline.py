#!/usr/bin/env python3
"""Status line command of the ai-harness-kit: records the plan usage readings for the usage guard.

Claude Code runs it with the status line JSON on stdin. It stores rate_limits (5-hour and weekly
use) through harness_limits.py, then prints the user's own status line command's output when the
installer recorded one (harness_statusline_chain.json), plus the guard's segment once a wrap-up or
stop level is reached; without one it prints "5h N% · 7d M%".
"""

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__":
    limits = importlib.import_module("harness_limits")
    sys.exit(limits.statusline(limits.read_stdin()))
