#!/usr/bin/env python3
"""SessionStart / SessionEnd: version the project's auto-memory folder with git.

Every change to ~/.claude/projects/<project>/memory/ becomes a commit tagged with the
session id, so any memory edit can be audited (`git log -p`) and rolled back
(`git revert <sha>`).
"""

import importlib
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
read_event = _common.read_event

GIT_ID = ["-c", "user.name=ai-harness", "-c", "user.email=ai-harness@localhost"]


def git(memory_dir, *args):
    return subprocess.run(
        ["git", *GIT_ID, *args],
        cwd=memory_dir,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def main():
    event = read_event()
    transcript = event.get("transcript_path")
    if not transcript or not shutil.which("git"):
        return 0
    memory_dir = Path(transcript).expanduser().parent / "memory"
    if not memory_dir.is_dir():
        return 0
    if not (memory_dir / ".git").exists():
        git(memory_dir, "init", "-q")
    git(memory_dir, "add", "-A")
    if git(memory_dir, "diff", "--cached", "--quiet").returncode == 0:
        return 0
    label = event.get("hook_event_name", "snapshot")
    session = event.get("session_id", "unknown")
    git(memory_dir, "commit", "-q", "-m", f"{label} session={session}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError):  # never break a session
        sys.exit(0)
