#!/usr/bin/env python3
"""Stop: run the project's gate (.claude/gate.py or .claude/gate.sh) when files were edited.

Blocks Claude from finishing (exit 2) while the gate fails, up to stop_gate_max_blocks
consecutive times per session, so a broken gate can never trap the session. After such a
release it remembers the gate output; an identical failure later in the session is not
blocked again. A pass is cached by working-tree fingerprint, so an unchanged tree is not gated
twice.

The gate is code from the repository, so it runs only for a project the user approved with
harness_trust.py; otherwise Claude is told once per session to ask the user to review and approve.

While a contract is active (.claude/state/contract.md) it also skips plan mode, a halted run and
turns where a writing subagent is still running (its SubagentStop gate covers the work), and
counts identical failures: the loop breaker asks for the advisor at workflow_advise_at and the
run halts at workflow_max_same_failure.

When the gate passes or does not apply, the review check asks once for a fresh-context `reviewer`
run after a large change. The size comes from git (harness_common.diff_snapshot), so edits made
through Bash or scripts count too: the lines added since the review base in tracked and untracked
files, nothing under .claude/ and not the progress file. review_min_lines in total, or
review_min_files files with review_min_files_lines together, block (exit 2) up to
review_max_blocks times; the next Stop releases and moves the base to the current tree. The first
Stop without a base only records it, and lines committed after the base stop counting. The base
lives in its own review state file (harness_common.review_state_load/save), where other hooks can
move it, for example when a reviewer runs. No review check with review_gate off, in plan mode,
during a contract (the judge reviews), in a session running on a solo model (solo_models: it works
without subagents) or outside a git work tree.

Usage guard (harness_limits.py): at the stop level the gate blocks at most once (one repair
attempt, then the pause is recorded), and at the wrap-up or stop level the review check is
skipped; the pause record names the review as the next step instead.
"""

import hashlib
import importlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
diff_growth = _common.diff_growth
diff_rebase = _common.diff_rebase
diff_snapshot = _common.diff_snapshot
load_config = _common.load_config
load_state = _common.load_state
project_dir_from = _common.project_dir_from
read_event = _common.read_event
review_state_load = _common.review_state_load
review_state_save = _common.review_state_save
save_state = _common.save_state
tail = _common.tail
run_project_gate = _common.run_project_gate
_workflow = importlib.import_module("harness_workflow")
_limits = importlib.import_module("harness_limits")

TIMING_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s?(?:ms|s|secs?|seconds?|mins?|minutes?)\b|\b\d{1,2}:\d{2}:\d{2}\b",
    re.IGNORECASE,
)
SAME_AS_RELEASED = "gate still failing with the same findings as before (already reported)"
REVIEW_HELP = (
    "Harness review check: {files} files changed since the last review ({lines} added lines): {listed}. "
    'Before reporting done, get a fresh-context review: Agent(subagent_type="reviewer", prompt="Goal: <what the '
    "change must do>. Unchanged: <what must not change>. Evidence: <tests and commands already run, with "
    'results>. Review `git diff` (and untracked files) for: <files>"). Fix blocking findings, then finish. If the '
    "user told you in this session to skip the review, say so in one line and finish; this check blocks once per "
    "change."
)
REVIEW_RELEASED = "Harness review check: released without a review (block limit reached)."
REVIEW_LIST_MAX = 15


def output_hash(output):
    """sha256 of the gate output with timing values (12.3s, 450 ms, 00:01:02) replaced by <t>."""
    lines = [TIMING_RE.sub("<t>", line).rstrip() for line in output.splitlines()]
    return hashlib.sha256("\n".join(lines).encode("utf-8", errors="replace")).hexdigest()


def untrusted_notice(session_id, state, message):
    """Tell Claude once per session that the project's own code was not run; never block again."""
    if state.get("trust_noticed"):
        return 0
    state["trust_noticed"] = True
    save_state(session_id, state)
    sys.stderr.write(message + "\n")
    return 2


def gate_check(event, session_id, project, cfg):
    """The project gate: 2 with its findings while it fails (see the module docstring), else 0."""
    if not cfg.get("stop_gate", True):
        return 0

    state = load_state(session_id)
    if not state["edited"]:
        return 0

    paths = _workflow.Paths(project)
    in_contract = paths.contract.exists()
    if in_contract:
        if event.get("permission_mode") == "plan" or paths.halted.exists():
            return 0
        if _workflow.load_dispatch(paths)["bindings"]:
            return 0

    result = run_project_gate(project, cfg)
    if result is None:
        if state.get("untrusted_tools"):
            status, labels = _common.project_trust(project)
            if status != "trusted":
                return untrusted_notice(session_id, state, _common.untrusted_message(project, status, labels))
        return 0
    code, output = result
    if code is None:
        return untrusted_notice(session_id, state, output)

    if code == 0:
        state["edited"] = []
        state["blocks"] = 0
        state.pop("released_hash", None)
        save_state(session_id, state)
        return 0

    digest = output_hash(output)
    if state.get("released_hash") == digest:
        state["edited"] = []
        state["blocks"] = 0
        save_state(session_id, state)
        sys.stderr.write(SAME_AS_RELEASED + "\n")
        return 0

    feedback = ""
    if in_contract:
        feedback, halted = _workflow.failure_in_contract(project, cfg, "gate:main", output, None)
        if halted:
            state["edited"] = []
            state["blocks"] = 0
            save_state(session_id, state)
            sys.stderr.write(
                "Harness halted after identical gate failures. Read .claude/state/halted.md, report what blocks "
                "progress, and stop.\n"
            )
            return 0

    state["blocks"] = int(state.get("blocks", 0)) + 1
    save_state(session_id, state)
    max_blocks = int(cfg.get("stop_gate_max_blocks", 3))
    if _limits.evaluate(cfg)["level"] == "stop":
        max_blocks = min(max_blocks, 1)
    if state["blocks"] > max_blocks:
        state["edited"] = []
        state["blocks"] = 0
        state["released_hash"] = digest
        save_state(session_id, state)
        sys.stderr.write("Harness stop gate still failing after the maximum retries; releasing the session.\n")
        return 0

    sys.stderr.write(
        "The gate found problems that are new relative to `.claude/gate-baseline.json`. Fix them. "
        "If one was not caused by this session, say so and tell the user; never edit the baseline.\n\n"
        + tail(output, 6000)
        + feedback
        + "\n"
    )
    return 2


def review_needed(growth, cfg):
    """review_min_lines added in total, or review_min_files files with review_min_files_lines together."""
    total = sum(growth.values())
    if total >= int(cfg.get("review_min_lines", 100)):
        return True
    return len(growth) >= int(cfg.get("review_min_files", 3)) and total >= int(cfg.get("review_min_files_lines", 30))


def review_listing(growth):
    """Up to REVIEW_LIST_MAX paths, most added lines first, then "and N more"."""
    paths = sorted(growth, key=lambda path: (-growth[path], path))
    listed = ", ".join(paths[:REVIEW_LIST_MAX])
    if len(paths) > REVIEW_LIST_MAX:
        listed += f" and {len(paths) - REVIEW_LIST_MAX} more"
    return listed


def review_check(event, session_id, project, cfg):
    """2 with REVIEW_HELP while the change since the review base needs a review (see the module docstring), else 0."""
    if not cfg.get("review_gate", True) or event.get("permission_mode") == "plan":
        return 0
    if _workflow.contract_active(project) or _workflow.solo_session(event, cfg):
        return 0
    if _limits.evaluate(cfg)["level"] != "ok":
        return 0
    current = diff_snapshot(project, cfg)
    if current is None:
        return 0
    state = review_state_load(session_id)
    if state["base"] is None:
        state["base"] = current
        state["blocks"] = 0
        review_state_save(session_id, state)
        return 0
    growth = diff_growth(diff_rebase(project, state["base"], current), current)
    if not review_needed(growth, cfg):
        if state["blocks"]:
            state["blocks"] = 0
            review_state_save(session_id, state)
        return 0
    if state["blocks"] >= int(cfg.get("review_max_blocks", 1)):
        state["base"] = current
        state["blocks"] = 0
        review_state_save(session_id, state)
        sys.stderr.write(REVIEW_RELEASED + "\n")
        return 0
    state["blocks"] += 1
    review_state_save(session_id, state)
    help_text = REVIEW_HELP.format(files=len(growth), lines=sum(growth.values()), listed=review_listing(growth))
    sys.stderr.write(help_text + "\n")
    return 2


def main():
    event = read_event()
    session_id = event.get("session_id")
    project = project_dir_from(event)
    cfg = load_config(project)
    code = gate_check(event, session_id, project, cfg)
    if code:
        return code
    return review_check(event, session_id, project, cfg)


if __name__ == "__main__":
    sys.exit(main())
