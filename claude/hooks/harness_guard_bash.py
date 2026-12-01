#!/usr/bin/env python3
"""PreToolUse(Bash|PowerShell): deny catastrophic commands, ask before risky ones.

Order: bash_deny_patterns (deny), bash_sensitive_patterns (ask, even for a read-only search:
local .env files, the gate baseline, writes to the harness's own files), then bash_ask_patterns
(ask, skipped for a single read-only search command).
"""

import importlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
load_config = _common.load_config
project_dir_from = _common.project_dir_from
read_event = _common.read_event


# A single read-only search command (no chaining, substitution, redirection or second line): ask
# patterns would only match its search text, so they are skipped. A redirect such as `> file`
# writes, so it is excluded and the ask patterns apply; so are `--output` (git log writes a file)
# and `--pre` (rg runs a preprocessor command).
READ_ONLY_SEARCH = re.compile(
    r"^\s*(?:grep|egrep|fgrep|rg|ag|ack|git\s+(?:grep|log))\b(?![^\r\n]*\s--(?:output|pre)\b)[^;&|`$<>\r\n]*$",
    re.IGNORECASE,
)


def decide(command, cfg):
    for pattern in cfg.get("bash_deny_patterns", []):
        if re.search(pattern, command, re.IGNORECASE):
            return "deny", f"Blocked by harness guard (pattern: {pattern}). Use a safer, scoped command."
    for pattern in cfg.get("bash_sensitive_patterns", []):
        if re.search(pattern, command, re.IGNORECASE):
            return (
                "ask",
                f"Harness guard: this command touches local secrets or the harness's own checks (pattern: {pattern}). "
                "Confirm only if you asked for it.",
            )
    if READ_ONLY_SEARCH.match(command):
        return None, None
    for pattern in cfg.get("bash_ask_patterns", []):
        if re.search(pattern, command, re.IGNORECASE):
            return (
                "ask",
                f"Harness guard: this command is destructive or irreversible (pattern: {pattern}). Confirm to run.",
            )
    return None, None


def main():
    event = read_event()
    if event.get("tool_name") not in ("Bash", "PowerShell"):
        return 0
    command = (event.get("tool_input") or {}).get("command", "")
    cfg = load_config(project_dir_from(event))
    decision, reason = decide(command, cfg)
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
