#!/usr/bin/env python3
"""Contract workflow for large tasks, and model routing for documents.

Large tasks run plan -> contract -> one subagent per work unit -> gate -> cold judge -> receipt.
Everything contract-related is active only while <project>/.claude/state/contract.md exists, so
small work runs without a contract, keeps the light hooks and costs no extra tokens. Document routing is always active:
reading documents is Haiku's job, writing them is Haiku's job unless the Opus judge (or the
contract the Opus planner wrote) assigns Sonnet or Opus.

Delegation follows the main session's model. A session whose last call ran on a model in
solo_models (Sonnet and Haiku by default) is already cheap, so it works alone: documents are read
and written directly, there is no turn note and no new contract (an active one stays enforced).
The model comes from the transcript; a session with no call yet counts as delegating.

Hook events, dispatched on hook_event_name:
  UserPromptSubmit     main session: the tree at the first prompt becomes the review base when
                       there is none, the prompt starts a new turn for the turn note, and the
                       context note comes once each time the last call's context climbs into a
                       higher band of context_nudge_tokens; then the --opus / --sonnet / --auto
                       prompt flag (executor for code units)
  PreToolUse Agent     implementer: contract unit and its model; doc-writer: DOC paths and the
                       model the judge or the contract allows (Haiku by default); doc-reader and
                       explorer: Haiku only; reviewer: Sonnet only, and a dispatch by the main
                       session records the tree it reviews; worker: Sonnet (Haiku allowed), never
                       Opus and never during a contract; judge: Opus only, REVIEW only on the
                       fixed cold prompt; one writing subagent at a time
  PreToolUse Read      main session: binary documents and large text documents go to doc-reader;
                       local .env files are never read (main session and subagents)
  PreToolUse Grep      no search of a local .env file by path or glob
  PreToolUse edits     .claude/state is written by the hooks only (contract.md excepted); while a
                       contract is active the main session edits no project files and every
                       writing subagent stays inside its unit; outside a contract, large document
                       writes by the main session go to doc-writer
  PostToolUse          contract.md written (Edit, Write, MultiEdit): validate it and clear a halt;
                       Agent: record resolvedModel; main session outside a contract: the turn
                       note once per turn when the turn's model calls have re-read turn_nudge_tokens
                       of context in total, the edit note once per turn
                       on an Opus session's opus_edit_nudge-th project edit, and the plan note
                       after ExitPlanMode when the session runs on Opus
  SubagentStart        bind an implementer or doc-writer to its dispatch, a judge to its mode
  SubagentStop         reviewer: the tree it was dispatched on becomes the review base;
                       implementer: run the project gate (exit 2 keeps it working);
                       judge: store the verdict and escalations (REVIEW) or DOC-MODEL decisions
                       (DOC-TRIAGE), and record the verdict's hash outside the project for
                       `receipt`; record tokens

Graph and phases: units may name `after: U1, D2`; a unit is dispatched only after those are done,
and the contract is rejected for unknown references, cycles and two units claiming one file. The
task's phase (.claude/state/phase.json: CONTRACT, EXECUTE, REVIEW, FIX, RECEIPT, HALTED, REPLAN)
decides what may happen next; see PHASE_MOVES. harness_graph.py runs the whole graph headless.

Usage guard (harness_limits.py): a wrap-up or stop level adds a note to the prompt and once per
level to tool results; wrap-up refuses new writing subagents and workers, stop refuses every
subagent.

Command line (python harness_workflow.py <command>), run from the project folder:
  status | release | unit-of <path>... | review-pack | receipt [--rounds N] | close
"""

import datetime
import fnmatch
import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
glob_match = _common.glob_match
load_config = _common.load_config
project_dir_from = _common.project_dir_from
project_state_dir = _common.project_state_dir
progress_path = _common.progress_path
run_project_gate = _common.run_project_gate
tree_fingerprint = _common.tree_fingerprint
git_output = _common.git_output
tail = _common.tail

IMPLEMENTER = "implementer"
DOC_WRITER = "doc-writer"
DOC_READER = "doc-reader"
EXPLORER = "explorer"
JUDGE = "judge"
REVIEWER = "reviewer"
WORKER = "worker"
TEST_RUNNER = "test-runner"
WRITERS = (IMPLEMENTER, DOC_WRITER)
CODE_MODELS = ("opus", "sonnet")
DOC_MODELS = ("haiku", "sonnet", "opus")
WORKER_MODELS = ("sonnet", "haiku")
MODEL_RANK = {"haiku": 0, "sonnet": 1, "opus": 2}
FIXED_MODELS = {DOC_READER: "haiku", EXPLORER: "haiku", JUDGE: "opus", REVIEWER: "sonnet", TEST_RUNNER: "haiku"}
DEFAULT_AGENT_MODELS = {
    TEST_RUNNER: "haiku",
    IMPLEMENTER: "sonnet",
    DOC_WRITER: "haiku",
    DOC_READER: "haiku",
    EXPLORER: "haiku",
    JUDGE: "opus",
    REVIEWER: "sonnet",
    WORKER: "sonnet",
}
PENDING_STALE_SECONDS = 90
ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}

CONTRACT_TEMPLATE = """# Contract
## Goal
<one sentence: what is true when this task is done>

## Work units
### U1 | opus | <short title>
paths: lib/features/example/data/**, test/features/example/data/**
why: <the complexity signal that needs opus>

### U2 | sonnet | <short title>
paths: lib/features/example/ui/**, lib/l10n/*.arb, test/features/example/ui/**
why: <why routine work is enough>

### D1 | haiku | <short title>
paths: docs/example.md

## Acceptance criteria
- <observable behaviour> - <test or gate check that proves it>

## Out of scope
- <what must not change>
"""


# ---------------------------------------------------------------- paths and state
class Paths:
    def __init__(self, project):
        self.root = Path(project).resolve()
        self.state = self.root / ".claude" / "state"
        self.contract = self.state / "contract.md"
        self.dispatch = self.state / "dispatch.json"
        self.failures = self.state / "failures.json"
        self.halted = self.state / "halted.md"
        self.events = self.state / "events.jsonl"
        self.override = self.state / "executor_override"
        self.doc_models = self.state / "doc-models.json"
        self.transcript = self.state / "transcript_path"
        self.review = self.state / "review"
        self.verdict = self.review / "verdict.md"
        self.pack = self.review / "pack.json"
        self.gate_log = self.state / "gate.log"
        self.receipts = self.root / ".claude" / "receipts"
        self.phase = self.state / "phase.json"
        self.graph = self.state / "graph.json"


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def save_json(paths, path, data):
    project_state_dir(paths.root)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def log_event(paths, kind, **fields):
    project_state_dir(paths.root)
    with open(paths.events, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now(), "event": kind, **fields}) + "\n")


def read_events(paths):
    out = []
    try:
        lines = paths.events.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def rel_path(raw, paths):
    """Path relative to the project with forward slashes, or None when it is outside the project."""
    if not raw:
        return None
    path = Path(os.path.expanduser(str(raw)))
    if not path.is_absolute():
        path = paths.root / path
    try:
        return Path(os.path.abspath(path)).relative_to(paths.root).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(paths.root).as_posix()
        except (OSError, ValueError):
            return None


def contract_active(project):
    return Paths(project).contract.exists()


def is_state_path(rel):
    return rel == ".claude/state" or rel.startswith(".claude/state/")


# ---------------------------------------------------------------- documents
def doc_suffix(name, cfg):
    lowered = name.lower()
    for suffix in cfg.get("doc_binary_suffixes", []):
        if lowered.endswith(suffix):
            return "binary"
    for suffix in cfg.get("doc_suffixes", []):
        if lowered.endswith(suffix):
            return "text"
    return None


def doc_exempt(path_text, project, cfg):
    norm = str(path_text).replace("\\", "/")
    if glob_match(norm, cfg.get("doc_exempt_globs", [])):
        return True
    try:
        return Path(norm).resolve() == progress_path(project, cfg).resolve()
    except OSError:
        return False


def is_local_env_file(name):
    return (name == ".env" or name.startswith(".env.")) and name not in ENV_TEMPLATES


def added_line_count(tool_name, tool_input):
    if tool_name == "Write":
        return len(str(tool_input.get("content", "")).splitlines())
    if tool_name == "Edit":
        new = len(str(tool_input.get("new_string", "")).splitlines())
        old = len(str(tool_input.get("old_string", "")).splitlines())
        return max(0, new - old) if old else new
    if tool_name == "MultiEdit":
        total = 0
        for edit in tool_input.get("edits", []) or []:
            total += added_line_count("Edit", edit)
        return total
    return 0


# ---------------------------------------------------------------- contract
UNIT_HEAD_RE = re.compile(r"^###\s+([UD]\d+)\s*\|\s*([A-Za-z]+)\s*\|\s*(.+?)\s*$", re.IGNORECASE)


def norm_glob(item):
    item = item.strip().strip("`").strip()
    while item.startswith("./"):
        item = item[2:]
    return item.lstrip("/")


def contract_section(paths, name):
    try:
        lines = paths.contract.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    out, inside = [], False
    for line in lines:
        if line.strip().startswith("## "):
            inside = line.strip()[3:].strip().lower() == name.lower()
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def parse_units(paths):
    try:
        lines = paths.contract.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    units, inside, current = [], False, None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            inside = stripped[3:].strip().lower() == "work units"
            current = None
            continue
        if not inside:
            continue
        match = UNIT_HEAD_RE.match(stripped)
        if match:
            uid = match.group(1).upper()
            current = {
                "id": uid,
                "kind": "doc" if uid.startswith("D") else "code",
                "model": match.group(2).lower(),
                "title": match.group(3),
                "paths": [],
                "why": "",
                "after": [],
                "brief": [],
            }
            units.append(current)
            continue
        if current is None:
            continue
        lowered = stripped.lower()
        if lowered.startswith("paths:"):
            current["paths"].extend(g for g in (norm_glob(p) for p in stripped.split(":", 1)[1].split(",")) if g)
        elif lowered.startswith("why:"):
            current["why"] = stripped.split(":", 1)[1].strip()
        elif lowered.startswith("after:"):
            refs = (r.strip().strip("`").upper() for r in stripped.split(":", 1)[1].split(","))
            current["after"].extend(r for r in refs if r and r not in ("-", "NONE"))
        elif stripped:
            current["brief"].append(stripped)
    for unit in units:
        unit["brief"] = "\n".join(unit["brief"])
    return units


def literal_prefix(glob):
    """The directory part of a glob before its first wildcard: "lib/a/**" -> "lib/a/", "lib/*.dart" -> "lib/"."""
    cut = len(glob)
    for char in "*?[":
        index = glob.find(char)
        if index != -1:
            cut = min(cut, index)
    head = glob[:cut]
    if cut == len(glob):
        return head
    return head[: head.rfind("/") + 1] if "/" in head else ""


def subtree_root(glob):
    """"lib/auth/" for "lib/auth/**" or "lib/auth/"; None for any other glob."""
    if glob.endswith("/"):
        return glob
    if glob.endswith("/**") and literal_prefix(glob) == glob[:-2]:
        return glob[:-2]
    return None


def globs_overlap(a, b):
    """True when the two globs surely share files that do not exist yet: equal globs, or a whole folder ("lib/**")
    that contains the other glob's literal part ("lib/auth/**", "lib/main.dart"). Files that exist already are
    checked exactly against both globs (validate_contract), so this static check stays free of false alarms."""
    if a == b:
        return True
    for whole, other in ((a, b), (b, a)):
        root = subtree_root(whole)
        if root is not None and (literal_prefix(other) or other).startswith(root):
            return True
    return False


def project_files(paths):
    """Tracked and untracked, non-ignored files of the project (relative, forward slashes); [] outside git."""
    out = git_output(paths.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".", ":(exclude).claude/state")
    return sorted({os.fsdecode(e) for e in (out or b"").split(b"\0") if e})


def dependency_cycle(units):
    """One cycle of `after:` references as a list of ids (first id repeated at the end), or None."""
    graph = {u["id"]: [d for d in u["after"]] for u in units}
    state = {}

    def visit(node, trail):
        state[node] = "open"
        for dep in graph.get(node, []):
            if dep not in graph:
                continue
            if state.get(dep) == "open":
                return trail[trail.index(dep) :] + [dep] if dep in trail else [node, dep, node]
            if dep not in state:
                found = visit(dep, trail + [dep])
                if found:
                    return found
        state[node] = "done"
        return None

    for uid in graph:
        if uid not in state:
            found = visit(uid, [uid])
            if found:
                return found
    return None


def unit_layers(units):
    """Units grouped in dependency order: every unit's `after:` units sit in earlier layers."""
    remaining = {u["id"]: set(u["after"]) for u in units}
    layers = []
    while remaining:
        ready = sorted((uid for uid, deps in remaining.items() if not deps & set(remaining)), key=unit_sort_key)
        if not ready:
            raise RuntimeError("the contract's `after:` references form a cycle")
        layers.append(ready)
        for uid in ready:
            remaining.pop(uid)
    return layers


def unit_sort_key(uid):
    return (uid[0] != "U", int(uid[1:]) if uid[1:].isdigit() else 0)


def path_allowed(rel, globs):
    for pattern in globs:
        if pattern.endswith("/"):
            pattern += "**"
        if fnmatch.fnmatchcase(rel, pattern):
            return True
        if pattern.endswith("/**") and (rel == pattern[:-3] or rel.startswith(pattern[:-2])):
            return True
    return False


def validate_contract(paths, cfg, deep=False):
    """Errors of the contract; deep=True also checks every existing project file against the unit paths (git)."""
    if not paths.contract.exists():
        return ["no contract at .claude/state/contract.md"]
    errors = []
    goal = contract_section(paths, "Goal")
    if not goal or goal.startswith("<"):
        errors.append("## Goal is missing or still the template text")
    units = parse_units(paths)
    if not units:
        errors.append("## Work units has no unit headings like `### U1 | opus | title` or `### D1 | haiku | title`")
    seen, owners = set(), {}
    for unit in units:
        uid = unit["id"]
        if uid in seen:
            errors.append(f"{uid}: duplicate unit id")
        seen.add(uid)
        allowed = DOC_MODELS if unit["kind"] == "doc" else CODE_MODELS
        if unit["model"] not in allowed:
            errors.append(f"{uid}: model must be one of {', '.join(allowed)}, got '{unit['model']}'")
        if unit["title"].startswith("<"):
            errors.append(f"{uid}: title is still the template text")
        if not unit["paths"]:
            errors.append(f"{uid}: needs a `paths:` line with at least one glob")
        needs_why = unit["kind"] == "code" or unit["model"] != "haiku"
        if needs_why and (not unit["why"] or unit["why"].startswith("<")):
            what = "the model choice" if unit["kind"] == "code" else "why this document needs more than haiku"
            errors.append(f"{uid}: needs a `why:` line explaining {what}")
        for glob in unit["paths"]:
            if glob.startswith("<"):
                errors.append(f"{uid}: path '{glob}' is template text")
            if unit["kind"] == "doc" and doc_suffix(glob.rsplit("/", 1)[-1], cfg) != "text":
                errors.append(f"{uid}: doc unit path '{glob}' must name text documents ({', '.join(cfg.get('doc_suffixes', []))})")
            owner = owners.get(glob)
            if owner and owner != uid:
                errors.append(f"{uid}: path '{glob}' is already owned by {owner}; every file belongs to one unit")
            owners[glob] = uid
        for dep in unit["after"]:
            if dep == uid:
                errors.append(f"{uid}: `after:` names the unit itself")
            elif dep not in {u["id"] for u in units}:
                errors.append(f"{uid}: `after:` names {dep}, which is not a unit of this contract")
    errors.extend(overlap_errors(paths, units, deep))
    cycle = dependency_cycle(units)
    if cycle:
        errors.append("`after:` references form a cycle: " + " -> ".join(cycle))
    criteria = contract_section(paths, "Acceptance criteria")
    if not re.search(r"^\s*[-*]\s+[^<\s]", criteria, re.MULTILINE):
        errors.append("## Acceptance criteria needs at least one `- ` item")
    return errors


def overlap_errors(paths, units, deep):
    """Two units claiming the same file: an existing file both match, or globs that surely share a folder."""
    errors, reported = [], set()
    for i, first in enumerate(units):
        for second in units[i + 1 :]:
            for a in first["paths"]:
                for b in second["paths"]:
                    pair = (first["id"], second["id"])
                    if a != b and pair not in reported and globs_overlap(a, b):
                        reported.add(pair)
                        errors.append(
                            f"{second['id']}: path '{b}' overlaps {first['id']}'s '{a}'; every file belongs to one unit "
                            "(split the folder into separate globs)"
                        )
    files = project_files(paths) if deep and len(units) > 1 else []
    for rel in files:
        owners = [u["id"] for u in units if path_allowed(rel, u["paths"])]
        pair = tuple(owners[:2])
        if len(owners) > 1 and pair not in reported:
            reported.add(pair)
            errors.append(f"{rel} matches the paths of {', '.join(owners)}; every file belongs to one unit")
    return errors


def units_for_path(paths, rel):
    return [u["id"] for u in parse_units(paths) if path_allowed(rel, u["paths"])]


# ---------------------------------------------------------------- routing state
def load_dispatch(paths):
    data = {"pending": None, "bindings": {}, "escalated": {}, "judges_pending": [], "judges": {}}
    loaded = load_json(paths.dispatch, {})
    data.update(loaded)
    if isinstance(data.get("escalated"), list):
        data["escalated"] = {u: "opus" for u in data["escalated"]}
    return data


def normalize_model(value):
    lowered = (value or "").strip().lower()
    for family in ("opus", "sonnet", "haiku", "fable"):
        if family in lowered:
            return family
    return lowered


def solo_model(model, cfg):
    """True when model (a model id or family name) is one of cfg["solo_models"]."""
    family = normalize_model(model)
    return bool(family) and family in {normalize_model(m) for m in cfg.get("solo_models", [])}


def solo_session(event, cfg):
    """True when the main session's last call ran on a solo model; False in a subagent or before any call."""
    if event.get("agent_id"):
        return False
    last = usage_module().last_call(event.get("transcript_path"))
    return last is not None and solo_model(last["model"], cfg)


def executor_override(paths):
    try:
        value = paths.override.read_text(encoding="utf-8").strip().lower()
    except OSError:
        value = ""
    if value in CODE_MODELS:
        return value, f"forced by the user's --{value} prompt flag"
    env = os.environ.get("HARNESS_EXECUTOR", "").strip().lower()
    if env in CODE_MODELS:
        return env, f"forced by HARNESS_EXECUTOR={env}"
    return None, ""


def effective_model(paths, unit, round_no, dispatch):
    escalated = dispatch.get("escalated", {}).get(unit["id"])
    if unit["kind"] == "doc":
        if escalated and MODEL_RANK.get(escalated, 0) > MODEL_RANK.get(unit["model"], 0):
            return escalated, f"escalated to {escalated} by the judge or after a halt"
        return unit["model"], f"planner assigned {unit['model']}" + (f": {unit['why']}" if unit["why"] else "")
    forced, reason = executor_override(paths)
    if forced:
        return forced, reason
    if round_no >= 2:
        return "opus", f"fix round {round_no} escalates to opus"
    if escalated:
        return "opus", "unit escalated to opus after a halt"
    return unit["model"], f"planner assigned {unit['model']}: {unit['why']}"


def escalate_unit(paths, unit_id, model=None):
    if not unit_id:
        return None
    data = load_dispatch(paths)
    units = {u["id"]: u for u in parse_units(paths)}
    unit = units.get(unit_id)
    if unit is None:
        return None
    if model is None:
        if unit["kind"] == "code":
            model = "opus"
        else:
            current = data["escalated"].get(unit_id, unit["model"])
            model = DOC_MODELS[min(MODEL_RANK.get(current, 0) + 1, len(DOC_MODELS) - 1)]
    data["escalated"][unit_id] = model
    save_json(paths, paths.dispatch, data)
    log_event(paths, "escalated", unit=unit_id, model=model)
    return unit_id


def bound(paths, agent_id):
    if not agent_id:
        return {}
    return load_dispatch(paths)["bindings"].get(agent_id) or {}


# ---------------------------------------------------------------- phase state machine
# The contract task moves through fixed phases; every hook and command checks the move it makes.
#   CONTRACT  a valid contract was saved (also after a halt or a REPLAN: saving re-plans)
#   EXECUTE   units are being dispatched, each only after its `after:` units are done
#   REVIEW    review-pack built the pack; the cold judge is next; no unit dispatch
#   FIX       the judge said FAIL; ROUND 2+ dispatches fix its findings, then review-pack again
#   RECEIPT   the judge said PASS and the receipt was written; commit, then close
#   HALTED    identical failures stopped the run; re-plan and save the contract
#   REPLAN    the judge said the approach or the contract is wrong; re-plan and save the contract
PHASES = ("CONTRACT", "EXECUTE", "REVIEW", "FIX", "RECEIPT", "HALTED", "REPLAN")
PHASE_MOVES = {
    None: {"CONTRACT", "EXECUTE", "REVIEW", "HALTED"},
    "CONTRACT": {"CONTRACT", "EXECUTE", "HALTED"},
    "EXECUTE": {"CONTRACT", "EXECUTE", "REVIEW", "HALTED"},
    "REVIEW": {"CONTRACT", "REVIEW", "FIX", "RECEIPT", "REPLAN", "HALTED"},
    "FIX": {"CONTRACT", "FIX", "REVIEW", "HALTED"},
    "RECEIPT": {"CONTRACT", "RECEIPT"},
    "HALTED": {"CONTRACT", "HALTED"},
    "REPLAN": {"CONTRACT", "REPLAN"},
}


def current_phase(paths):
    """The task's phase, or None for a contract written before phases existed (treated as EXECUTE)."""
    phase = load_json(paths.phase, {}).get("phase")
    return phase if phase in PHASES else None


def set_phase(paths, phase, why):
    """Move to phase; returns an error text when the move is not allowed from the current phase, else None."""
    data = load_json(paths.phase, {})
    current = data.get("phase") if data.get("phase") in PHASES else None
    if phase not in PHASE_MOVES[current]:
        return f"the task is in phase {current or 'none'}; it cannot move to {phase} ({why})"
    if current != phase:
        history = data.get("history") if isinstance(data.get("history"), list) else []
        history.append({"from": current, "to": phase, "why": why, "ts": now()})
        save_json(paths, paths.phase, {"phase": phase, "history": history[-50:]})
        log_event(paths, "phase", phase=phase, why=why)
    return None


def units_done(paths):
    """Ids of the units whose writing subagent finished (an implementer only after its gate passed)."""
    return {e.get("unit") for e in read_events(paths) if e.get("event") == "subagent_done" and e.get("unit")}


def limits_module():
    """harness_limits, imported on first use."""
    return importlib.import_module("harness_limits")


# ---------------------------------------------------------------- loop breaker and halt
def signature(text):
    normalized = re.sub(r"\d+", "#", text)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha1(normalized.encode("utf-8", "replace"), usedforsecurity=False).hexdigest()[:16]


def record_failure(paths, source, text):
    data = load_json(paths.failures, {})
    key = f"{source}:{signature(text)}"
    data[key] = int(data.get(key, 0)) + 1
    save_json(paths, paths.failures, data)
    log_event(paths, "failure", source=source, signature=key, count=data[key])
    return data[key]


def clear_failures(paths, prefix=None):
    if not paths.failures.exists():
        return
    if prefix is None:
        paths.failures.unlink()
        return
    data = {k: v for k, v in load_json(paths.failures, {}).items() if not k.startswith(prefix)}
    save_json(paths, paths.failures, data)


def loop_feedback(count, cfg):
    advise_at = int(cfg.get("workflow_advise_at", 2))
    max_same = int(cfg.get("workflow_max_same_failure", 3))
    if advise_at <= count < max_same:
        return (
            f"\nLOOP BREAKER: this exact failure has now happened {count} times. Do not try another variation "
            "of the same fix. Call the advisor (if available) with the failing output and what you already "
            f"tried, then follow it. At {max_same} identical failures the harness halts the run."
        )
    return ""


def halt(paths, reason, detail):
    project_state_dir(paths.root)
    paths.halted.write_text(
        f"# Harness halted\n\n- When: {now()}\n- Reason: {reason}\n\n"
        f"## Last output\n```\n{tail(detail, 3000)}\n```\n\n"
        "## To resume\nSwitch to plan mode, decide what was wrong with the approach, then rewrite "
        ".claude/state/contract.md. Saving the contract clears the halt.\n",
        encoding="utf-8",
    )
    log_event(paths, "halt", reason=reason)
    set_phase(paths, "HALTED", reason)


def failure_in_contract(project, cfg, source, text, agent_id):
    """Count an identical failure while a contract is active.

    Returns (extra feedback, halted). At workflow_max_same_failure the run halts and the bound
    unit is escalated (code units to opus, doc units one model up).
    """
    paths = Paths(project)
    if not paths.contract.exists():
        return "", False
    count = record_failure(paths, source, text)
    if count >= int(cfg.get("workflow_max_same_failure", 3)):
        unit = escalate_unit(paths, bound(paths, agent_id).get("unit"))
        halt(paths, f"identical failure ({source}) {count} times" + (f"; unit {unit} escalated" if unit else ""), text)
        return "", True
    return loop_feedback(count, cfg), False


# ---------------------------------------------------------------- hook output helpers
def pre_tool_decision(decision, reason):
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


def deny(reason):
    return pre_tool_decision("deny", reason)


DISPATCH_HELP = (
    'Dispatch it: Agent(subagent_type="implementer", model="<unit model>", prompt="UNIT: U1\\n<plan notes>") '
    'or, for a document unit, Agent(subagent_type="doc-writer", model="<unit model>", prompt="UNIT: D1\\n<brief>").'
)
DOC_READ_HELP = (
    'Documents are read by the doc-reader subagent on Haiku, which returns only what you need: '
    'Agent(subagent_type="doc-reader", prompt="FILE: {path}\\nQUESTION: <what you need from it>"). '
    "For one known section of a text document, Read it with offset and a limit of at most {lines} lines."
)
CODE_READ_HELP = (
    "Harness: {path} has {lines} lines. Read the part you need: Grep for the symbol first, then Read with offset and "
    "a limit of at most {max_lines} lines. For a broad sweep across many files use the explorer subagent."
)
DOC_WRITE_HELP = (
    "Documents are written by the doc-writer subagent, on Haiku by default: "
    'Agent(subagent_type="doc-writer", prompt="DOC: {path}\\n<brief: audience, purpose, facts and sources, length>"). '
    "Only the Opus judge assigns Sonnet or Opus: when the document is important (published, legal, security, "
    'a spec that drives implementation), first ask Agent(subagent_type="judge", prompt="DOC-TRIAGE\\nDOC: {path}\\n'
    '<audience, purpose, cost of an error>") and dispatch with the model it returns. '
    "Edits adding at most {lines} lines may be made directly."
)
CONTRACT_SOLO_DENY = (
    "Harness: this session runs on a model that works without subagents (solo_models: Sonnet and Haiku by "
    "default), so it starts no contract. Do the work directly in this session; the planned, delegated contract "
    "workflow runs when the session is on Opus."
)


# ---------------------------------------------------------------- PreToolUse
ENV_DENY = "Harness: {name} holds local secrets and is not read. Use .env.example for the variable names."


def pre_read(event, project, cfg):
    tool_input = event.get("tool_input") or {}
    raw = tool_input.get("file_path")
    if not raw:
        return 0
    path = Path(os.path.expanduser(str(raw)))
    if not path.is_absolute():
        path = Path(project) / path
    if is_local_env_file(path.name):
        return deny(ENV_DENY.format(name=path.name))
    if event.get("agent_id"):
        return 0
    if path.suffix.lower() in cfg.get("code_suffixes", []):
        return pre_read_code(path, tool_input, cfg)
    if not cfg.get("doc_routing", True) or doc_exempt(path.as_posix(), project, cfg):
        return 0
    kind = doc_suffix(path.name, cfg)
    if kind is None:
        return 0
    max_lines = int(cfg.get("doc_read_max_lines", 150))
    if kind == "text":
        try:
            size = path.stat().st_size
        except OSError:
            return 0
        if size <= int(cfg.get("doc_read_max_bytes", 16000)):
            return 0
        limit = tool_input.get("limit")
        if isinstance(limit, int) and 0 < limit <= max_lines:
            return 0
    if solo_session(event, cfg):
        return 0
    return deny(DOC_READ_HELP.format(path=path.as_posix(), lines=max_lines))


def count_lines(path):
    lines, last = 0, b""
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            lines += chunk.count(b"\n")
            last = chunk[-1:]
    return lines + (1 if last and last != b"\n" else 0)


def pre_read_code(path, tool_input, cfg):
    """Main session: a large code file is read in ranges, never whole."""
    max_lines = int(cfg.get("code_read_max_lines", 300))
    if max_lines <= 0:
        return 0
    limit = tool_input.get("limit")
    if isinstance(limit, int) and 0 < limit <= max_lines:
        return 0
    try:
        if path.stat().st_size <= int(cfg.get("code_read_max_bytes", 12000)):
            return 0
        lines = count_lines(path)
    except OSError:
        return 0
    offset = tool_input.get("offset")
    remaining = lines - offset + 1 if isinstance(offset, int) and offset > 1 else lines
    if remaining <= max_lines:
        return 0
    return deny(CODE_READ_HELP.format(path=path.as_posix(), lines=lines, max_lines=max_lines))


def pre_grep(event):
    """Grep (main session and subagents) must not search a local .env file by path or glob."""
    tool_input = event.get("tool_input") or {}
    raw_path = str(tool_input.get("path") or "")
    if raw_path and is_local_env_file(Path(raw_path).name):
        return deny(ENV_DENY.format(name=Path(raw_path).name))
    raw_glob = str(tool_input.get("glob") or "")
    for part in re.split(r"[{},\s]+", raw_glob):
        name = part.replace("\\", "/").rsplit("/", 1)[-1]
        if name.startswith(".env") and name.rstrip("*") not in ENV_TEMPLATES:
            return deny(ENV_DENY.format(name=name))
    return 0


def pre_edit(event, project, cfg):
    paths = Paths(project)
    tool_name = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    raw = tool_input.get("file_path") or tool_input.get("notebook_path")
    rel = rel_path(raw, paths)
    if rel is None:
        return 0
    agent_id = event.get("agent_id")
    agent_type = event.get("agent_type") or ""
    if is_state_path(rel):
        if rel == ".claude/state/contract.md" and not agent_id:
            if not paths.contract.exists() and solo_session(event, cfg):
                return deny(CONTRACT_SOLO_DENY)
            return 0
        return deny(
            "Harness: .claude/state is written by the harness hooks only (the main session may write contract.md)."
        )
    is_doc = doc_suffix(rel.rsplit("/", 1)[-1], cfg) == "text" and not doc_exempt(str(paths.root / rel), project, cfg)
    small = added_line_count(tool_name, tool_input) <= int(cfg.get("doc_write_max_lines", 30))

    if paths.contract.exists():
        return pre_edit_contract(paths, cfg, rel, agent_id, agent_type, is_doc, small)

    binding = bound(paths, agent_id)
    if agent_type == DOC_WRITER:
        allowed = binding.get("paths") or []
        if not path_allowed(rel, allowed):
            return deny(f"Harness: this doc-writer was dispatched for {', '.join(allowed) or 'no file'}; {rel} is not one of them.")
        return 0
    if is_doc and not agent_id and cfg.get("doc_routing", True) and not small and not solo_session(event, cfg):
        return deny(DOC_WRITE_HELP.format(path=rel, lines=cfg.get("doc_write_max_lines", 30)))
    return 0


def pre_edit_contract(paths, cfg, rel, agent_id, agent_type, is_doc, small):
    if rel.startswith(".claude/progress/") or doc_exempt_progress(paths, rel, cfg):
        return 0
    if paths.halted.exists():
        return deny(
            "Harness is HALTED (.claude/state/halted.md). Stop editing and report back; the main session re-plans "
            "in plan mode and rewrites .claude/state/contract.md to resume."
        )
    errors = validate_contract(paths, cfg)
    if errors:
        return deny(
            "Harness: the contract is invalid; fix .claude/state/contract.md first:\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\n\nTemplate:\n"
            + CONTRACT_TEMPLATE
        )
    owners = units_for_path(paths, rel)
    if not agent_id:
        where = f"{rel} belongs to {', '.join(owners)}" if owners else f"{rel} is in no work unit"
        return deny(f"Harness: while a contract is active, work units are written by subagents ({where}). {DISPATCH_HELP}")
    if agent_type not in WRITERS:
        return deny(f"Harness: the {agent_type or 'unknown'} agent may not edit project files while a contract is active.")
    units = {u["id"]: u for u in parse_units(paths)}
    unit = units.get(bound(paths, agent_id).get("unit") or "")
    if unit is None:
        return deny("Harness: this subagent was not dispatched for a unit of the current contract. Stop and report.")
    if not path_allowed(rel, unit["paths"]):
        hint = f" It belongs to {', '.join(owners)}." if owners else " No unit owns it."
        return deny(
            f"Harness: {rel} is outside unit {unit['id']} ({', '.join(unit['paths'])}).{hint} Do not edit it; finish "
            "your unit and report the needed change under needs-outside-unit."
        )
    doc_owner = [o for o in owners if o.startswith("D") and o != unit["id"]]
    if doc_owner:
        return deny(f"Harness: {rel} is document unit {doc_owner[0]}'s file; it is written by its doc-writer.")
    if unit["kind"] == "code" and is_doc and not small:
        return deny(
            f"Harness: {rel} is a document and this edit adds more than {cfg.get('doc_write_max_lines', 30)} lines. "
            "Documents are written by doc-writer units; report it under needs-outside-unit so the plan gets a D unit."
        )
    return 0


def doc_exempt_progress(paths, rel, cfg):
    try:
        return (paths.root / rel).resolve() == progress_path(paths.root, cfg).resolve()
    except OSError:
        return False


UNIT_REF_RE = re.compile(r"\bUNIT:\s*([UD]\d+)\b", re.IGNORECASE)
ROUND_RE = re.compile(r"\bROUND:\s*(\d+)\b", re.IGNORECASE)
DOC_REF_RE = re.compile(r"^\s*DOC:\s*(\S.*?)\s*$", re.IGNORECASE | re.MULTILINE)


def is_stale(entry):
    """True when a dispatch recorded at entry["ts"] is older than PENDING_STALE_SECONDS."""
    try:
        started = datetime.datetime.strptime(entry["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (KeyError, ValueError, TypeError):
        return True
    return (datetime.datetime.now(datetime.timezone.utc) - started).total_seconds() > PENDING_STALE_SECONDS


def pending_busy(data):
    pending = data.get("pending")
    if pending and is_stale(pending):
        data["pending"] = None
        pending = None
    return pending or (next(iter(data["bindings"].values())) if data["bindings"] else None)


JUDGE_REVIEW_PROMPT = (
    "Review the change in .claude/state/review/ (contract.md, diff.patch, gate.log). "
    "Return your verdict in the required format."
)


def pre_judge(paths, prompt):
    """REVIEW runs only on the fixed cold prompt; remember each dispatch's mode for SubagentStart."""
    mode = "triage" if prompt.lstrip().upper().startswith("DOC-TRIAGE") else "review"
    if mode == "review" and " ".join(prompt.split()).lower() != " ".join(JUDGE_REVIEW_PROMPT.split()).lower():
        return deny(
            "Harness: the judge reviews with a cold context and gets nothing from the author. Dispatch it with "
            f"exactly this prompt: {JUDGE_REVIEW_PROMPT} (or start the prompt with DOC-TRIAGE for document triage)."
        )
    data = load_dispatch(paths)
    queue = [e for e in data.get("judges_pending") or [] if not is_stale(e)]
    queue.append({"mode": mode, "ts": now()})
    data["judges_pending"] = queue
    save_json(paths, paths.dispatch, data)
    return 0


WORKER_MODEL_DENY = (
    "Harness: the worker runs on sonnet (haiku for read-only summaries). Work that needs Opus stays in the main "
    "session."
)
WORKER_CONTRACT_DENY = (
    "Harness: during a contract, code is written by implementer units and documents by doc-writer units "
    "(contract skill)."
)


def pre_worker(paths, requested):
    """worker: never during a contract; Sonnet by default, Haiku allowed, any other model denied."""
    if paths.contract.exists():
        return deny(WORKER_CONTRACT_DENY)
    if requested not in WORKER_MODELS:
        return deny(WORKER_MODEL_DENY)
    return 0


def dispatch_order_error(paths, unit, round_no):
    """Why this unit may not be dispatched now (phase, `after:` order, fix rounds), or None."""
    phase = current_phase(paths)
    if phase == "REVIEW":
        return (
            "Harness: the review pack is built and the judge reviews it now (phase REVIEW). Run the judge; a FAIL verdict "
            "opens the FIX phase for ROUND 2 dispatches. To change the plan instead, rewrite the contract."
        )
    if phase in ("RECEIPT", "REPLAN", "HALTED"):
        return f"Harness: the task is in phase {phase}; no unit is dispatched. " + {
            "RECEIPT": "Commit and close it (`/ship` steps 5 and 6).",
            "REPLAN": "The judge asked for a new plan: switch to plan mode and rewrite the contract.",
            "HALTED": "Read .claude/state/halted.md, re-plan and rewrite the contract.",
        }[phase]
    if round_no >= 2 and phase != "FIX":
        return "Harness: ROUND 2 dispatches fix a judge's FAIL findings (phase FIX); this task has no FAIL verdict to fix."
    if round_no < 2 and phase == "FIX":
        return f"Harness: phase FIX: dispatch {unit['id']} with `ROUND: 2` and the judge's BLOCKING lines for it."
    waiting = [dep for dep in unit["after"] if dep not in units_done(paths)]
    if waiting and round_no < 2:
        return (
            f"Harness: {unit['id']} runs after {', '.join(unit['after'])}; not done yet: {', '.join(waiting)}. "
            "Dispatch those first (`harness_workflow.py status` shows which units are ready)."
        )
    return None


def pre_agent(event, project, cfg):
    paths = Paths(project)
    tool_input = event.get("tool_input") or {}
    agent_type = tool_input.get("subagent_type") or ""
    requested = normalize_model(tool_input.get("model") or DEFAULT_AGENT_MODELS.get(agent_type, ""))
    blocked = limits_module().agent_block(cfg, agent_type, WRITERS + (WORKER,))
    if blocked:
        return deny(blocked)
    if agent_type in FIXED_MODELS:
        want = FIXED_MODELS[agent_type]
        if requested != want:
            return deny(f'Harness: the {agent_type} agent runs on {want}. Dispatch again with model: "{want}" or no model.')
        if agent_type == JUDGE:
            return pre_judge(paths, tool_input.get("prompt") or "")
        if agent_type == REVIEWER and not event.get("agent_id"):
            record_review_dispatch(event, project, cfg)
        return 0
    if agent_type == WORKER:
        return pre_worker(paths, requested)
    if agent_type not in WRITERS:
        return 0
    prompt = tool_input.get("prompt") or ""
    active = paths.contract.exists()
    if agent_type == IMPLEMENTER and not active:
        return deny(
            "Harness: implementers work on contract units. For a large task write .claude/state/contract.md "
            "(contract skill); for small work hand the step to a `worker` subagent."
        )
    if active:
        if paths.halted.exists():
            return deny("Harness is HALTED. Re-plan and rewrite .claude/state/contract.md before dispatching.")
        errors = validate_contract(paths, cfg)
        if errors:
            return deny("Contract invalid; fix .claude/state/contract.md first:\n" + "\n".join(f"- {e}" for e in errors))
    data = load_dispatch(paths)
    running = pending_busy(data)
    if running:
        return deny(
            f"Harness: a writing subagent is already running ({running.get('unit') or ', '.join(running.get('paths', []))}). "
            "Units run one at a time; wait for it. If it was interrupted, run "
            "`python <hooks>/harness_workflow.py release` and dispatch again."
        )
    if active:
        match = UNIT_REF_RE.search(prompt)
        units = {u["id"]: u for u in parse_units(paths)}
        kind = "doc" if agent_type == DOC_WRITER else "code"
        choices = [uid for uid, u in units.items() if u["kind"] == kind]
        if not match or match.group(1).upper() not in units or units[match.group(1).upper()]["kind"] != kind:
            return deny(f"Harness: start the {agent_type} prompt with `UNIT: <id>`, one of {', '.join(choices) or '(none)'}.")
        unit = units[match.group(1).upper()]
        round_match = ROUND_RE.search(prompt)
        round_no = int(round_match.group(1)) if round_match else 1
        refused = dispatch_order_error(paths, unit, round_no)
        if refused:
            return deny(refused)
        want, reason = effective_model(paths, unit, round_no, data)
        if requested != want:
            return deny(f'Harness: unit {unit["id"]} must run on {want} ({reason}). Dispatch again with model: "{want}".')
        data["pending"] = {
            "agent_type": agent_type,
            "unit": unit["id"],
            "paths": unit["paths"],
            "model": want,
            "round": round_no,
            "reason": reason,
            "ts": now(),
        }
        save_json(paths, paths.dispatch, data)
        log_event(paths, "dispatch", agent_type=agent_type, unit=unit["id"], model=want, round=round_no, reason=reason)
        if current_phase(paths) in (None, "CONTRACT"):
            set_phase(paths, "EXECUTE", f"{unit['id']} dispatched")
        return 0
    # doc-writer outside a contract
    docs = []
    for raw in DOC_REF_RE.findall(prompt):
        rel = rel_path(raw.strip().strip("`"), paths)
        if rel is None or doc_suffix(rel.rsplit("/", 1)[-1], cfg) != "text":
            return deny(f"Harness: DOC: {raw} is not a text document inside the project.")
        docs.append(rel)
    if not docs:
        return deny(
            "Harness: start the doc-writer prompt with one `DOC: <path>` line per document it may write, then the brief."
        )
    decisions = load_json(paths.doc_models, {})
    wanted = {decisions.get(d, {}).get("model", "haiku") for d in docs}
    if len(wanted) > 1:
        return deny("Harness: these documents were assigned different models by the judge; dispatch one doc-writer per model.")
    want = wanted.pop()
    if requested != want:
        source = "the judge's DOC-TRIAGE decision" if any(d in decisions for d in docs) else (
            "the default; only the Opus judge's DOC-TRIAGE can assign sonnet or opus"
        )
        return deny(f'Harness: doc-writer for {", ".join(docs)} runs on {want} ({source}). Dispatch with model: "{want}".')
    data["pending"] = {"agent_type": agent_type, "unit": None, "paths": docs, "model": want, "ts": now()}
    save_json(paths, paths.dispatch, data)
    log_event(paths, "dispatch", agent_type=agent_type, docs=docs, model=want)
    return 0


# ---------------------------------------------------------------- review state and notes
CONTEXT_NOTE = (
    "Harness: this conversation's context is ~{k}k tokens and every model call re-reads all of it. If this prompt "
    "starts a new, unrelated task, offer to continue it in a fresh session (update PROGRESS.md first when it "
    "exists); if it continues the current task, carry on."
)
TURN_NOTE = (
    "Harness: this turn has re-read ~{k}k tokens of context over {calls} model calls (every call re-reads the "
    "whole context). If implementation steps remain (code edits, run/test/fix or screenshot loops, bulk "
    "reading), hand them to a `worker` subagent (Sonnet, starts near 8k context) with a precise brief and check "
    "its report; keep design decisions and critical code here."
)
PLAN_NOTE = (
    "Harness: plan approved. If this session keeps running on Opus, give every implementation step to `worker` "
    "subagents (Sonnet) with each step's brief; implement here only trivial edits and critical code (security, "
    "auth, crypto, payments, personal data, concurrency, schemas and migrations, the plan's riskiest assumption). "
    "Keep design decisions and the final check here. Large tasks use the contract skill."
)
EDIT_NOTE = (
    "Harness: this Opus session has made {n} project edits this turn. Opus implements only trivial edits and "
    "critical code (security, auth, crypto, payments, personal data, concurrency, schemas and migrations, the "
    "plan's riskiest assumption). Hand the rest of this implementation to a `worker` subagent (Sonnet) with a "
    "precise brief and check its report."
)
TURN_NOTE_TOOLS = ("Bash", "PowerShell", "Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Agent", "Task")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit")


def usage_module():
    """harness_usage, imported on first use: only the notes read the transcript."""
    return importlib.import_module("harness_usage")


def nudge_key(event):
    """Session key of the note state (the context band): its own file, never the shared session state."""
    return f"{event.get('session_id') or 'unknown'}-nudge"


def turn_claim(event):
    """Marker file of a turn whose turn note was given; a new prompt removes it."""
    return _common._state_path(event.get("session_id"), "-turn-note")


def record_review_dispatch(event, project, cfg):
    """A reviewer dispatched by the main session reviews the tree as it is now: keep that snapshot."""
    session_id = event.get("session_id")
    state = _common.review_state_load(session_id)
    state["dispatch"] = _common.diff_snapshot(project, cfg)
    _common.review_state_save(session_id, state)


def reviewer_stop(event, project, cfg):
    """A reviewer finished: the tree it was dispatched on (else the current one) becomes the review base."""
    session_id = event.get("session_id")
    state = _common.review_state_load(session_id)
    base = state["dispatch"] if state["dispatch"] is not None else _common.diff_snapshot(project, cfg)
    state.update(base=base, dispatch=None, blocks=0)
    _common.review_state_save(session_id, state)
    return 0


def record_review_base(event, project, cfg):
    """A session without a review base takes the tree at this prompt; outside a git work tree nothing is stored."""
    session_id = event.get("session_id")
    state = _common.review_state_load(session_id)
    if state["base"] is not None:
        return
    snapshot = _common.diff_snapshot(project, cfg)
    if snapshot is None:
        return
    state.update(base=snapshot, blocks=0)
    _common.review_state_save(session_id, state)


def edit_count_file(event):
    """Per-turn edit count for the edit note: one line per counted edit."""
    return _common._state_path(event.get("session_id"), "-edits")


def edit_claim(event):
    """Marker file of a turn whose edit note was given; a new prompt removes it."""
    return _common._state_path(event.get("session_id"), "-edit-note")


def new_turn(event):
    """A prompt starts a new turn: remove both notes' markers and the edit count so the notes may come again.

    A file that cannot be removed only costs this turn a note, so the error does not stop the hook.
    """
    for path in (turn_claim(event), edit_count_file(event), edit_claim(event)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def context_note(event, cfg):
    """CONTEXT_NOTE when the last call's context climbed into a higher band of context_nudge_tokens, else None.

    The stored band follows the context down as well (after a compaction), so every climb into a band notes once.
    0 turns the note off; an unreadable transcript means no note.
    """
    size = int(cfg.get("context_nudge_tokens", 60000))
    if size <= 0:
        return None
    last = usage_module().last_call(event.get("transcript_path"))
    if last is None:
        return None
    key = nudge_key(event)
    state = _common.load_state(key)
    previous = state.get("ctx_band")
    previous = previous if isinstance(previous, int) and not isinstance(previous, bool) else 0
    band = last["ctx"] // size
    if band != previous:
        state["ctx_band"] = band
        _common.save_state(key, state)
    if band >= 1 and band > previous:
        return CONTEXT_NOTE.format(k=round(last["ctx"] / 1000))
    return None


def turn_note(event, cfg):
    """TURN_NOTE once per turn when the turn is long, else None.

    Long means the model calls since the last prompt have re-read turn_nudge_tokens of context in total (0 turns
    the note off). Parallel tool calls run their PostToolUse hooks at the same time, so the note goes to the
    hook that creates the turn's marker file (exclusive create): exactly one.
    """
    minimum = int(cfg.get("turn_nudge_tokens", 250000))
    if minimum <= 0:
        return None
    claim = turn_claim(event)
    if claim.exists():
        return None
    stats = usage_module().turn_stats(event.get("transcript_path"))
    if stats["ctx_sum"] < minimum:
        return None
    if solo_model(stats["model"], cfg):
        return None
    try:
        with open(claim, "x", encoding="utf-8") as handle:
            json.dump({"calls": stats["calls"], "ctx_sum": stats["ctx_sum"]}, handle)
    except OSError:
        return None
    return TURN_NOTE.format(calls=stats["calls"], k=round(stats["ctx_sum"] / 1000))


def plan_note(event):
    """PLAN_NOTE after an approved plan when the session's last call ran on Opus, else None."""
    last = usage_module().last_call(event.get("transcript_path"))
    if last is None or normalize_model(last["model"]) != "opus":
        return None
    return PLAN_NOTE


def edit_note(event, paths, cfg):
    """EDIT_NOTE once per turn when an Opus (non-solo) main session makes its opus_edit_nudge-th project edit.

    Edits outside the project, under .claude/ and to PROGRESS.md are bookkeeping and do not count. 0 turns the
    note off; an unreadable transcript means no note.
    """
    limit = int(cfg.get("opus_edit_nudge", 3))
    if limit <= 0:
        return None
    rel = rel_path((event.get("tool_input") or {}).get("file_path"), paths)
    if rel is None:
        return None
    folded = rel.casefold()
    if folded.startswith(".claude/") or folded == str(cfg.get("progress_file", "PROGRESS.md")).casefold():
        return None
    last = usage_module().last_call(event.get("transcript_path"))
    if last is None or solo_model(last["model"], cfg):
        return None
    counter = edit_count_file(event)
    try:
        # Appends add exactly one line each, so parallel hooks cannot lose an edit; the count is the number of
        # lines after this one. Another process holding the file briefly (Windows) is waited out.
        for attempt in range(100):
            try:
                with open(counter, "a", encoding="utf-8") as handle:
                    handle.write("1\n")
                break
            except PermissionError:
                if attempt == 99:
                    return None
                time.sleep(0.02)
        for attempt in range(100):
            try:
                count = len(counter.read_text(encoding="utf-8").splitlines())
                break
            except PermissionError:
                if attempt == 99:
                    return None
                time.sleep(0.02)
        if count < limit:
            return None
        with open(edit_claim(event), "x", encoding="utf-8") as handle:
            handle.write(str(count))
    except OSError:
        return None
    return EDIT_NOTE.format(n=count)


def session_notes(event, paths, cfg):
    """The edit note, the turn note or the plan note for a tool the main session ran outside a contract."""
    tool_name = event.get("tool_name", "")
    notes = []
    if tool_name in EDIT_TOOLS:
        notes.append(edit_note(event, paths, cfg))
    if tool_name in TURN_NOTE_TOOLS:
        notes.append(turn_note(event, cfg))
    elif tool_name == "ExitPlanMode":
        notes.append(plan_note(event))
    return [note for note in notes if note]


# ---------------------------------------------------------------- PostToolUse
def post_tool(event, project, cfg):
    """Contract checks and agent records, then the session notes; all notes go out in one JSON object."""
    paths = Paths(project)
    tool_name = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    code, notes = 0, []
    if tool_name in ("Agent", "Task"):
        agent_returned(paths, event)
    elif tool_name in EDIT_TOOLS and rel_path(tool_input.get("file_path"), paths) == ".claude/state/contract.md":
        code, notes = contract_saved(paths, project, cfg)
    if not event.get("agent_id") and not paths.contract.exists():
        notes += session_notes(event, paths, cfg)
    usage = limits_module().session_note(event, cfg)
    if usage:
        notes.append(usage)
    if notes:
        output = {"hookEventName": "PostToolUse", "additionalContext": " ".join(notes)}
        print(json.dumps({"hookSpecificOutput": output}))
    return code


def agent_returned(paths, event):
    """Log the model an Agent call for a writing subagent or the judge resolved to."""
    tool_input = event.get("tool_input") or {}
    agent_type = tool_input.get("subagent_type") or ""
    if agent_type not in WRITERS and agent_type != JUDGE:
        return
    response = event.get("tool_response") if isinstance(event.get("tool_response"), dict) else {}
    log_event(
        paths,
        "agent_returned",
        agent_type=agent_type,
        requested=normalize_model(tool_input.get("model") or DEFAULT_AGENT_MODELS.get(agent_type, "")),
        resolved=response.get("resolvedModel"),
    )


def contract_saved(paths, project, cfg):
    """contract.md was written: (2, []) with the errors on stderr while it is invalid, else (0, notes)."""
    errors = validate_contract(paths, cfg, deep=True)
    if errors:
        sys.stderr.write("Contract saved but invalid; fix it:\n" + "\n".join(f"- {e}" for e in errors) + "\n")
        return 2, []
    clear_failures(paths)
    if paths.halted.exists():
        paths.halted.unlink()
    set_phase(paths, "CONTRACT", "contract saved")
    data = load_dispatch(paths)
    ids = {u["id"] for u in parse_units(paths)}
    data["escalated"] = {u: m for u, m in data["escalated"].items() if u in ids}
    save_json(paths, paths.dispatch, data)
    contract_text = paths.contract.read_text(encoding="utf-8")
    log_event(paths, "contract_saved", sha256=hashlib.sha256(contract_text.encode("utf-8")).hexdigest())
    notes = []
    forced, reason = executor_override(paths)
    if forced:
        notes.append(f"Executor {reason}: every code unit runs on {forced}.")
    if _common.gate_command(project) is None:
        notes.append("This project has no .claude/gate.py, so units are not gated; run /bootstrap-harness first.")
    return 0, notes


# ---------------------------------------------------------------- subagents
def subagent_start(event, project, cfg):
    agent_type = event.get("agent_type") or ""
    if agent_type == JUDGE:
        paths = Paths(project)
        data = load_dispatch(paths)
        queue = [e for e in data.get("judges_pending") or [] if not is_stale(e)]
        if queue:
            data["judges"][event.get("agent_id") or ""] = queue.pop(0)["mode"]
        data["judges_pending"] = queue
        save_json(paths, paths.dispatch, data)
        return 0
    if agent_type not in WRITERS:
        return 0
    paths = Paths(project)
    data = load_dispatch(paths)
    pending = data.get("pending") or {}
    if pending.get("agent_type") != agent_type:
        return 0
    agent_id = event.get("agent_id") or ""
    data["bindings"][agent_id] = {**pending, "started": now()}
    data["pending"] = None
    save_json(paths, paths.dispatch, data)
    log_event(paths, "subagent_start", agent_id=agent_id, agent_type=agent_type, unit=pending.get("unit"))
    return 0


def transcript_usage(path_text):
    if not path_text:
        return {}
    path = Path(os.path.expanduser(str(path_text)))
    if not path.is_file():
        return {}
    seen = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                continue
            key = message.get("id") or entry.get("uuid") or str(len(seen))
            seen[key] = (message.get("model") or "", message["usage"])
    totals = {}
    for model, usage in seen.values():
        bucket = totals.setdefault(normalize_model(model) or "unknown", {})
        for field in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
            value = usage.get(field)
            if isinstance(value, int):
                bucket[field] = bucket.get(field, 0) + value
    return totals


# A line may start with Markdown decoration (indent, heading, emphasis) before the keyword; a quoted
# line (">") is someone else's verdict, not the judge's.
_LEAD = r"^[ \t#*_]*"
VERDICT_RE = re.compile(_LEAD + r"VERDICT[*_]*\s*:[*_\s]*(PASS|FAIL|REPLAN)\b", re.MULTILINE)
ESCALATE_RE = re.compile(_LEAD + r"ESCALATE\s+([UD]\d+)\s+(haiku|sonnet|opus)\b", re.IGNORECASE | re.MULTILINE)
DOC_MODEL_RE = re.compile(r"^DOC-MODEL:\s*(\S.*?)\s*\|\s*(haiku|sonnet|opus)\s*\|\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
HANDBACK_TOOL = "SubagentHandback"


def claude_projects_dirs():
    """Folders where Claude Code keeps session transcripts: CLAUDE_CONFIG_DIR's and ~/.claude's projects/."""
    roots = [Path.home() / ".claude"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        roots.insert(0, Path(os.path.expanduser(os.environ["CLAUDE_CONFIG_DIR"])))
    return [Path(os.path.abspath(root / "projects")) for root in roots]


def own_subagent_transcript(path_text, agent_id):
    """The subagent's own transcript (<projects>/**/subagents/agent-<agent_id>.jsonl), else None.

    Only that file is trusted: a verdict read from anywhere the main session writes could be forged.
    """
    if not path_text or not agent_id or not re.fullmatch(r"[A-Za-z0-9_-]+", agent_id):
        return None
    path = Path(os.path.abspath(os.path.expanduser(str(path_text))))
    if os.path.islink(path) or not path.is_file():
        return None
    real = Path(os.path.realpath(path))
    if real.name != f"agent-{agent_id}.jsonl" or real.parent.name != "subagents":
        return None
    for root in claude_projects_dirs():
        if real.is_relative_to(Path(os.path.realpath(root))):
            return real
    return None


def handback_report(path_text, agent_id):
    """Text of the subagent's last SubagentHandback call in its own transcript ("" when there is none).

    A background subagent delivers its report through that tool, so its final message holds no report text.
    """
    path = own_subagent_transcript(path_text, agent_id)
    if path is None:
        return ""
    report = ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "assistant":
                continue
            if entry.get("agentId") != agent_id:
                continue
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") != HANDBACK_TOOL:
                    continue
                text = (block.get("input") or {}).get("message")
                if isinstance(text, str) and text.strip():
                    report = text
    return report


def judge_reply(event):
    """The judge's report: its final message, else its hand-back report when the final message has no result."""
    message = event.get("last_assistant_message") or ""
    if VERDICT_RE.search(message) or DOC_MODEL_RE.search(message):
        return message
    return handback_report(event.get("agent_transcript_path"), event.get("agent_id") or "") or message


def verdict_record_path(paths):
    """Where the harness records the verdict it captured: outside the project, keyed by project path."""
    key = hashlib.sha256(str(paths.root).encode("utf-8")).hexdigest()[:16]
    return _common.STATE_DIR / "verdicts" / f"{key}.json"


def text_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def capture_judge(paths, message, mode):
    """Store DOC-MODEL lines from a DOC-TRIAGE judge and the verdict from a REVIEW judge, nothing else."""
    if mode is None:
        log_event(paths, "judge_unbound", note="no dispatch recorded for this judge; reply not captured")
        return
    notes = []
    decisions = DOC_MODEL_RE.findall(message) if mode == "triage" else []
    if decisions:
        stored = load_json(paths.doc_models, {})
        for raw, model, why in decisions:
            rel = rel_path(raw.strip().strip("`"), paths)
            if rel is None:
                continue
            stored[rel] = {"model": model.lower(), "why": why, "ts": now()}
            notes.append(f"{rel}={model.lower()}")
        save_json(paths, paths.doc_models, stored)
        log_event(paths, "doc_triage", decisions=notes)
    if mode == "review" and VERDICT_RE.search(message):
        paths.review.mkdir(parents=True, exist_ok=True)
        verdict_text = message.strip() + "\n"
        paths.verdict.write_text(verdict_text, encoding="utf-8")
        record = verdict_record_path(paths)
        record.parent.mkdir(parents=True, exist_ok=True)
        pack = load_json(paths.pack, {})
        record.write_text(
            json.dumps({"sha256": text_sha(verdict_text), "fingerprint": pack.get("fingerprint"), "ts": now()}),
            encoding="utf-8",
        )
        units = {u["id"]: u for u in parse_units(paths)}
        for uid, model in ESCALATE_RE.findall(message):
            uid, model = uid.upper(), model.lower()
            unit = units.get(uid)
            if unit is None:
                continue
            if unit["kind"] == "code" and model != "opus":
                continue
            escalate_unit(paths, uid, model)
        verdict = VERDICT_RE.search(message).group(1)
        log_event(paths, "verdict", verdict=verdict)
        if verdict == "FAIL":
            set_phase(paths, "FIX", "judge verdict FAIL")
        elif verdict == "REPLAN":
            set_phase(paths, "REPLAN", "judge verdict REPLAN")


def reset_review_blocks(session_id):
    """A new prompt: a review block from an interrupted turn must not release the next large change."""
    state = _common.load_state(session_id)
    if state.get("review_blocks"):
        state["review_blocks"] = 0
        _common.save_state(session_id, state)


def subagent_stop(event, project, cfg):
    agent_type = event.get("agent_type") or ""
    if agent_type == REVIEWER:
        return reviewer_stop(event, project, cfg)
    paths = Paths(project)
    agent_id = event.get("agent_id") or ""
    if agent_type == JUDGE:
        data = load_dispatch(paths)
        mode = data["judges"].pop(agent_id, None)
        if paths.dispatch.exists():
            save_json(paths, paths.dispatch, data)
        capture_judge(paths, judge_reply(event), mode)
    if agent_type not in WRITERS and agent_type != JUDGE:
        return 0
    binding = bound(paths, agent_id)
    if agent_type == IMPLEMENTER and paths.contract.exists() and not paths.halted.exists():
        result = run_project_gate(project, cfg)
        if result is not None and result[0] is not None:
            code, output = result
            if code == 0:
                clear_failures(paths, prefix="gate:")
            else:
                feedback, halted = failure_in_contract(project, cfg, f"gate:{binding.get('unit')}", output, agent_id)
                if not halted:
                    sys.stderr.write(
                        "The project gate failed, so this unit is not done. Fix the new findings (never edit the "
                        f"baseline):\n{tail(output, 6000)}{feedback}\n"
                    )
                    return 2
    data = load_dispatch(paths)
    data["bindings"].pop(agent_id, None)
    if paths.state.exists():
        save_json(paths, paths.dispatch, data)
        log_event(
            paths,
            "subagent_done",
            agent_type=agent_type,
            unit=binding.get("unit"),
            docs=binding.get("paths") if binding.get("unit") is None else None,
            model=binding.get("model"),
            usage=transcript_usage(event.get("agent_transcript_path")),
        )
    return 0


# ---------------------------------------------------------------- UserPromptSubmit
FLAG_RE = re.compile(r"^\s*--(opus|sonnet|auto)\b", re.IGNORECASE)


def prompt_flag(event, project, cfg):
    match = FLAG_RE.match(event.get("prompt") or "")
    if not match or not _common.is_project(project):
        return 0
    paths = Paths(project)
    project_state_dir(project)
    flag = match.group(1).lower()
    if flag == "auto":
        if paths.override.exists():
            paths.override.unlink()
        print(
            "Harness: executor override cleared (--auto). The planner assigns opus or sonnet per code unit. "
            "The --auto token is a harness flag, not part of the request."
        )
    else:
        paths.override.write_text(flag, encoding="utf-8")
        print(
            f"Harness: the user forced every code unit of this task onto {flag} (--{flag}). Plan units as usual but "
            f"mark every code unit `{flag}`; document units keep their own model. The --{flag} token is a harness "
            "flag, not part of the request."
        )
    log_event(paths, "executor_override", value=flag)
    return 0


def prompt_submit(event, project, cfg):
    """Main session: review base, a new turn and the context note; then the prompt flag (both may print)."""
    if not event.get("agent_id"):
        record_review_base(event, project, cfg)
        new_turn(event)
        note = context_note(event, cfg)
        if note:
            print(note)
        usage = limits_module().note_for(limits_module().evaluate(cfg))
        if usage:
            print(usage)
    return prompt_flag(event, project, cfg)


# ---------------------------------------------------------------- hook entry
def hook_main():
    event = _common.read_event()
    project = project_dir_from(event)
    cfg = load_config(project)
    name = event.get("hook_event_name", "")
    tool = event.get("tool_name", "")
    if event.get("transcript_path") and not event.get("agent_id") and contract_active(project):
        Paths(project).transcript.write_text(str(event["transcript_path"]), encoding="utf-8")
    if name == "UserPromptSubmit":
        return prompt_submit(event, project, cfg)
    if name == "PreToolUse":
        if tool in ("Agent", "Task"):
            return pre_agent(event, project, cfg)
        if tool == "Read":
            return pre_read(event, project, cfg)
        if tool == "Grep":
            return pre_grep(event)
        if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            return pre_edit(event, project, cfg)
        return 0
    if name == "PostToolUse":
        return post_tool(event, project, cfg)
    if name == "SubagentStart":
        return subagent_start(event, project, cfg)
    if name == "SubagentStop":
        return subagent_stop(event, project, cfg)
    return 0


# ---------------------------------------------------------------- command line
def find_project():
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).resolve()
    top = git_output(os.getcwd(), "rev-parse", "--show-toplevel")
    return Path(top.decode().strip()).resolve() if top else Path.cwd().resolve()


def git_text(paths, *args):
    out = git_output(paths.root, *args, timeout=120)
    if out is None:
        raise RuntimeError(f"git {' '.join(args)} failed in {paths.root}")
    return out.decode("utf-8", errors="replace")


def base_commit(paths):
    candidates = []
    if os.environ.get("HARNESS_BASE"):
        candidates.append(os.environ["HARNESS_BASE"])
    head_ref = git_output(paths.root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if head_ref:
        candidates.append(head_ref.decode().strip().replace("refs/remotes/", ""))
    candidates += ["main", "master", "develop"]
    for ref in candidates:
        base = git_output(paths.root, "merge-base", "HEAD", ref)
        if base:
            return base.decode().strip()
    head = git_output(paths.root, "rev-parse", "HEAD")
    if head:
        return head.decode().strip()
    object_format = git_output(paths.root, "rev-parse", "--show-object-format")
    if object_format is None:
        raise RuntimeError(f"{paths.root} is not a git work tree")
    return EMPTY_TREE.get(object_format.decode().strip(), EMPTY_TREE["sha1"])


EMPTY_TREE = {
    "sha1": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
    "sha256": "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321",
}


EXCLUDES = (":(exclude).claude/state", ":(exclude).claude/receipts")


def untracked_files(paths):
    """Untracked, non-ignored files; local .env files are left out so their secrets never reach the judge."""
    out = git_output(paths.root, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", *EXCLUDES) or b""
    names = (os.fsdecode(e) for e in out.split(b"\0") if e)
    return sorted(n for n in names if not is_local_env_file(n.rsplit("/", 1)[-1]))


def full_diff(paths, base):
    """Diff of tracked changes against base plus every untracked, non-ignored file; the index is not touched."""
    parts = [git_text(paths, "diff", "--no-color", "--no-ext-diff", base, "--", ".", *EXCLUDES)]
    for rel in untracked_files(paths):
        data = (paths.root / rel).read_bytes() if (paths.root / rel).is_file() else b""
        if b"\0" in data[:8192]:
            parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\nBinary file {rel} added\n")
            continue
        lines = data.decode("utf-8", errors="replace").splitlines()
        body = "".join(f"+{line}\n" for line in lines)
        parts.append(
            f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n{body}"
        )
    return "".join(p if p.endswith("\n") or not p else p + "\n" for p in parts)


def changed_files(paths, base):
    tracked = git_text(paths, "diff", "--name-only", base, "--", ".", *EXCLUDES).splitlines()
    return sorted({p for p in tracked if p.strip()} | set(untracked_files(paths)))


def cmd_status(paths, cfg):
    data = load_dispatch(paths)
    forced, reason = executor_override(paths)
    lines = [f"contract: {'active' if paths.contract.exists() else 'none'}"]
    lines.append(f"phase: {current_phase(paths) or 'none'}")
    lines.append(f"executor override: {forced or 'none'}" + (f" ({reason})" if forced else ""))
    done = units_done(paths)
    for unit in parse_units(paths):
        model, why = effective_model(paths, unit, 1, data)
        state = "done" if unit["id"] in done else "ready" if set(unit["after"]) <= done else "waiting"
        after = f"  after {', '.join(unit['after'])}" if unit["after"] else ""
        lines.append(
            f"{unit['id']}  {model:6}  {state:7}  {unit['title']}  [{', '.join(unit['paths'])}]{after}  - {why}"
        )
    for doc, decision in sorted(load_json(paths.doc_models, {}).items()):
        lines.append(f"doc {doc}: {decision.get('model')} (judge: {decision.get('why')})")
    running = [b.get("unit") or ", ".join(b.get("paths", [])) for b in data["bindings"].values()]
    lines.append(f"running: {', '.join(running) or 'none'}")
    lines.append(f"halted: {'yes' if paths.halted.exists() else 'no'}")
    if paths.contract.exists():
        errors = validate_contract(paths, cfg, deep=True)
        lines.extend([f"contract error: {e}" for e in errors] or ["contract: valid"])
    usage = limits_module().evaluate(cfg)
    lines.append(f"usage guard: {usage['level']}" + (f" ({usage['reason']})" if usage["reason"] else ""))
    print("\n".join(lines))
    return 0


def cmd_release(paths):
    data = load_dispatch(paths)
    count = len(data["bindings"]) + (1 if data.get("pending") else 0)
    data["bindings"], data["pending"] = {}, None
    save_json(paths, paths.dispatch, data)
    log_event(paths, "release", count=count)
    print(f"Released {count} writing-subagent slot(s).")
    return 0


def cmd_unit_of(paths, argv):
    if not argv:
        print("usage: harness_workflow.py unit-of <path> [...]", file=sys.stderr)
        return 1
    for arg in argv:
        rel = rel_path(arg, paths) or arg
        owners = units_for_path(paths, rel)
        print(f"{rel}\t{','.join(owners) if owners else '-'}")
    return 0


def gate_for_cli(paths, cfg):
    result = run_project_gate(paths.root, cfg)
    if result is None:
        return False, "no project gate (.claude/gate.py or gate.sh); run /bootstrap-harness"
    code, output = result
    return code == 0, output  # code None: the project is not trusted, output says how to approve it


def cmd_review_pack(paths, cfg):
    errors = validate_contract(paths, cfg, deep=True)
    if errors:
        print("No valid contract to review against:\n" + "\n".join(f"- {e}" for e in errors), file=sys.stderr)
        return 1
    phase = current_phase(paths)
    if phase not in (None, "EXECUTE", "FIX", "REVIEW"):
        print(f"The task is in phase {phase}; review-pack runs after the units (EXECUTE or FIX).", file=sys.stderr)
        return 1
    pending = [u["id"] for u in parse_units(paths) if u["id"] not in units_done(paths)]
    if pending:
        print(
            f"Units not done yet: {', '.join(pending)}. Dispatch them (in `after:` order) before the review, or "
            "re-plan and remove them from the contract.",
            file=sys.stderr,
        )
        return 1
    passed, output = gate_for_cli(paths, cfg)
    if not passed:
        print("The gate is failing; fix it before the review:\n" + tail(output, 6000), file=sys.stderr)
        return 1
    base = base_commit(paths)
    paths.review.mkdir(parents=True, exist_ok=True)
    (paths.review / "contract.md").write_text(paths.contract.read_text(encoding="utf-8"), encoding="utf-8")
    (paths.review / "diff.patch").write_text(full_diff(paths, base), encoding="utf-8")
    gate_log = paths.gate_log.read_text(encoding="utf-8") if paths.gate_log.exists() else output
    (paths.review / "gate.log").write_text(gate_log, encoding="utf-8")
    if paths.verdict.exists():
        paths.verdict.unlink()
    if verdict_record_path(paths).exists():
        verdict_record_path(paths).unlink()
    files = changed_files(paths, base)
    save_json(paths, paths.pack, {"fingerprint": tree_fingerprint(paths.root), "base": base, "files": files})
    set_phase(paths, "REVIEW", "review pack built")
    print(
        json.dumps(
            {
                "contract": ".claude/state/review/contract.md",
                "diff": ".claude/state/review/diff.patch",
                "gate_log": ".claude/state/review/gate.log",
                "verdict": ".claude/state/review/verdict.md (written by the harness from the judge's reply)",
                "changed_files": files,
            },
            indent=2,
        )
    )
    return 0


def usage_rows(title, totals):
    rows = []
    for model, fields in sorted(totals.items()):
        parts = ", ".join(f"{k.replace('_tokens', '').replace('_', ' ')} {v:,}" for k, v in sorted(fields.items()))
        rows.append(f"| {title} | {model} | {parts} |")
    return rows


def cmd_receipt(paths, cfg, argv):
    rounds = argv[argv.index("--rounds") + 1] if "--rounds" in argv and argv.index("--rounds") + 1 < len(argv) else "1"
    if not paths.verdict.exists():
        print("No judge verdict in .claude/state/review/verdict.md; run review-pack and the judge first.", file=sys.stderr)
        return 1
    if current_phase(paths) not in (None, "REVIEW", "RECEIPT"):
        print(f"The task is in phase {current_phase(paths)}; a receipt follows a PASS review.", file=sys.stderr)
        return 1
    verdict_text = paths.verdict.read_text(encoding="utf-8")
    verdict = verdict_text.strip()
    if not re.search(r"^VERDICT:\s*PASS\b", verdict, re.MULTILINE):
        print("The judge's verdict is not PASS; a receipt is written only for passing work.", file=sys.stderr)
        return 1
    pack = load_json(paths.pack, {})
    if pack.get("fingerprint") != tree_fingerprint(paths.root):
        print("Files changed after the review pack; run review-pack and the judge again.", file=sys.stderr)
        return 1
    record = load_json(verdict_record_path(paths), {})
    if record.get("sha256") != text_sha(verdict_text) or record.get("fingerprint") != pack.get("fingerprint"):
        print(
            "verdict.md does not match the judge reply the harness captured for this review pack; "
            "run review-pack and the judge again.",
            file=sys.stderr,
        )
        return 1
    baseline_rel = ".claude/gate-baseline.json"
    baseline_dirty = git_output(paths.root, "status", "--porcelain", "--", baseline_rel)
    if baseline_dirty and baseline_dirty.strip():
        print(
            f"{baseline_rel} has uncommitted changes. It is not part of this task: the user reviews and commits "
            "it separately, then run receipt again.",
            file=sys.stderr,
        )
        return 1
    passed, output = gate_for_cli(paths, cfg)
    if not passed:
        print("The gate is failing; no receipt:\n" + tail(output, 6000), file=sys.stderr)
        return 1
    base = pack.get("base") or base_commit(paths)
    added = removed = 0
    file_rows = []
    for row in git_text(paths, "diff", "--numstat", base, "--", ".", *EXCLUDES).splitlines():
        parts = row.split("\t")
        if len(parts) == 3:
            add, rem, name = parts
            added += int(add) if add.isdigit() else 0
            removed += int(rem) if rem.isdigit() else 0
            file_rows.append(f"| `{name}` | +{add} | -{rem} |")
    for rel in untracked_files(paths):
        count = len((paths.root / rel).read_text(encoding="utf-8", errors="replace").splitlines())
        added += count
        file_rows.append(f"| `{rel}` | +{count} | -0 |")
    branch = (git_output(paths.root, "rev-parse", "--abbrev-ref", "HEAD") or b"(no commits)").decode().strip()
    contract_text = paths.contract.read_text(encoding="utf-8")
    contract_sha = hashlib.sha256(contract_text.encode("utf-8")).hexdigest()[:12]
    goal_section = contract_section(paths, "Goal")
    goal = goal_section.splitlines()[0].strip() if goal_section else "change"
    events = read_events(paths)
    dispatches = [e for e in events if e.get("event") == "dispatch" and e.get("unit")]
    resolved = [e.get("resolved") for e in events if e.get("event") == "agent_returned" and e.get("resolved")]
    unit_rows = []
    for unit in parse_units(paths):
        used = [
            f"{d['model']} (round {d.get('round', 1)}"
            + (", escalated" if "escalat" in d.get("reason", "") else ", forced" if "forced" in d.get("reason", "") else "")
            + ")"
            for d in dispatches
            if d.get("unit") == unit["id"]
        ]
        unit_rows.append(
            f"| {unit['id']} | {unit['title']} | {unit['model']} | {', '.join(used) or 'not dispatched'} | {unit['why'] or '-'} |"
        )
    token_rows = []
    for done in (e for e in events if e.get("event") == "subagent_done" and e.get("usage")):
        token_rows += usage_rows(f"{done.get('agent_type')} {done.get('unit') or ''}".strip(), done["usage"])
    main_transcript = paths.transcript.read_text(encoding="utf-8").strip() if paths.transcript.exists() else ""
    token_rows += usage_rows("main session", transcript_usage(main_transcript))
    failures = sum(1 for e in events if e.get("event") == "failure")
    halts = sum(1 for e in events if e.get("event") == "halt")
    forced, forced_reason = executor_override(paths)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    receipt_path = paths.receipts / f"{stamp}-{re.sub(r'[^A-Za-z0-9._-]+', '-', branch)}.md"
    newline = "\n"
    receipt = f"""# Change receipt {stamp}

- Goal: {goal}
- Branch: `{branch}`, base `{base[:12]}`
- Contract sha256: `{contract_sha}`
- Gate: passed; judge rounds: {rounds}; verdict PASS
- Identical-failure events: {failures}; halts: {halts}
- Diff: {len(file_rows)} files, +{added} / -{removed}
- Executor override: {forced_reason if forced else 'none (planner decided per unit)'}
- Models the subagents actually started on: {', '.join(sorted(set(resolved))) or 'not reported'}

## Acceptance criteria
{contract_section(paths, 'Acceptance criteria') or '- (none listed)'}

## Work units
| Unit | Title | Planned | Ran on | Why |
|---|---|---|---|---|
{newline.join(unit_rows)}

## Tokens
| Who | Model | Tokens |
|---|---|---|
{newline.join(token_rows) or '| - | - | not available |'}

## Judge
```
{verdict}
```

## Files
| File | Added | Removed |
|---|---|---|
{newline.join(file_rows)}

## Contract
{contract_text.strip()}
"""
    paths.receipts.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(receipt, encoding="utf-8")
    rel_receipt = receipt_path.relative_to(paths.root).as_posix()
    subject = goal if len(goal) <= 72 else goal[:69] + "..."
    message = (
        f"{subject}\n\nGate passed; judge PASS after {rounds} round(s). +{added}/-{removed} across "
        f"{len(file_rows)} files.\n\nReceipt: {rel_receipt}\nContract-SHA256: {contract_sha}\n"
    )
    (paths.review / "commit-msg.txt").write_text(message, encoding="utf-8")
    set_phase(paths, "RECEIPT", "receipt written")
    print(json.dumps({"receipt": rel_receipt, "commit_message": ".claude/state/review/commit-msg.txt"}, indent=2))
    return 0


def cmd_close(paths):
    if not paths.state.exists():
        print("Nothing to close.")
        return 0
    archive = paths.state / "archive" / datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive.mkdir(parents=True, exist_ok=True)
    for path in (
        paths.contract,
        paths.failures,
        paths.halted,
        paths.events,
        paths.override,
        paths.dispatch,
        paths.doc_models,
        paths.transcript,
        paths.gate_log,
        paths.state / "gate.json",
        paths.phase,
        paths.graph,
    ):
        if path.exists():
            shutil.move(str(path), str(archive / path.name))
    if paths.review.exists():
        shutil.move(str(paths.review), str(archive / "review"))
    print(f"Task state archived to {archive.relative_to(paths.root).as_posix()}")
    return 0


def cli_main(argv):
    paths = Paths(find_project())
    cfg = load_config(paths.root)
    command, rest = argv[0], argv[1:]
    handlers = {
        "status": lambda: cmd_status(paths, cfg),
        "release": lambda: cmd_release(paths),
        "unit-of": lambda: cmd_unit_of(paths, rest),
        "review-pack": lambda: cmd_review_pack(paths, cfg),
        "receipt": lambda: cmd_receipt(paths, cfg, rest),
        "close": lambda: cmd_close(paths),
    }
    if command not in handlers:
        print(f"unknown command: {command}\n{__doc__}", file=sys.stderr)
        return 1
    try:
        return handlers[command]()
    except RuntimeError as exc:
        print(f"harness error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(cli_main(sys.argv[1:]))
    sys.exit(hook_main())
