#!/usr/bin/env python3
"""PreToolUse(Edit|Write|MultiEdit|NotebookEdit): keep the agent from lowering the quality bar.

Denies edits to the gate's ratchet baseline (only the user updates it, with
`python .claude/gate.py --update-baseline`) and asks before edits to the gate itself, its
gate.d checks, harness settings, the harness hooks and the Claude Code settings files
(.claude/settings.json and settings.local.json, project and user scope) where the hooks are
registered. bootstrap-harness creates and changes these legitimately, hence ask, not deny.
Globs come from protected_deny_globs / protected_ask_globs; a leading ~ means the home folder.
"""

import importlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
glob_match = _common.glob_match
load_config = _common.load_config
project_dir_from = _common.project_dir_from
read_event = _common.read_event

DENY_REASON = "only the user updates the baseline: `python .claude/gate.py --update-baseline`"


def expand(patterns):
    return [Path(os.path.expanduser(p)).as_posix() if str(p).startswith("~") else str(p) for p in patterns]


def target_path(tool_input, project):
    raw = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = Path(project) / path
    return Path(os.path.abspath(path)).as_posix()


def decide(path, cfg):
    for pattern in expand(cfg.get("protected_deny_globs", [])):
        if glob_match(path, [pattern]):
            return "deny", f"Blocked by harness protect ({pattern}): {DENY_REASON}."
    for pattern in expand(cfg.get("protected_ask_globs", [])):
        if glob_match(path, [pattern]):
            return (
                "ask",
                f"Harness protect: {path} controls the harness's checks ({pattern}). "
                "Confirm only if this change was requested; it must not weaken a check to make it pass.",
            )
    return None, None


def main():
    event = read_event()
    if event.get("tool_name") not in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return 0
    project = project_dir_from(event)
    path = target_path(event.get("tool_input") or {}, project)
    if path is None:
        return 0
    decision, reason = decide(path, load_config(project))
    if decision is None:
        return 0
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": decision,
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
