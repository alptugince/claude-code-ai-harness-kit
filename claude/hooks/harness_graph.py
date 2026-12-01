#!/usr/bin/env python3
"""Graph runner: executes the contract as a graph of headless Claude Code sessions, driven by code.

The main session plans and writes the contract; this runner walks it. Every node runs in a fresh
`claude -p` session (small context), the edges are decided by facts the harness records (a unit's
gate passed, the judge's verdict, the phase), and the state is saved after every node, so a stopped
run resumes where it stopped.

  units      one node per contract unit (U<n> code, D<n> documents); a unit starts when the units
             in its `after:` line are done. Ready units with no dependency between them run in
             parallel (graph_max_parallel), each in its own git worktree made from a snapshot of
             the current tree; their changes are applied back to the main tree when they finish.
             Units claim disjoint files (the contract validator enforces it), so the patches apply
             cleanly. A single ready unit runs in the main tree.
  review     review-pack: the integration gate on the main tree, the pack for the judge
  judge      the cold Opus judge on the fixed prompt; its verdict is captured by the hooks
  FAIL       one fix node per unit named by the BLOCKING lines (ROUND n, Opus), then review again,
             at most graph_max_rounds rounds
  PASS       receipt; with --commit also the local commit and close (never a push)
  REPLAN, a halt, a failing integration gate or a node that fails twice stop the run for the user.

Each node session runs under the same hooks as an interactive one (model pins, unit paths, gate
before an implementer returns, usage guard). Its prompt only asks it to dispatch the node's
subagent, so the orchestrating session itself stays at a few thousand tokens.

Usage limits: before starting any node the runner reads the usage level (harness_limits.py, fed
from the rate_limit_event messages of every node's stream). At wrap-up or stop it starts nothing
new, lets running nodes finish (their own hooks wrap them up), writes the `## Paused (usage limit)`
section of PROGRESS.md (done, cut off, the exact resume command) and exits with 75. With
--wait-for-reset it sleeps until the limit resets and continues by itself.

Command line, from the project folder:
  python harness_graph.py plan [--mermaid]     the graph: layers, parallel groups, edges
  python harness_graph.py run [--max-parallel N] [--wait-for-reset] [--commit] [--dry-run]
  python harness_graph.py status               node states, phase, usage level, last events
  python harness_graph.py reset                forget the runner state (units already done stay done)
  python harness_graph.py enable               turn parallel agents on (needs the Claude Code CLI, logged in)
  python harness_graph.py disable              turn parallel agents off

`run` needs the opt-in `parallel_agents` setting (user config); `enable` finds the CLI, checks with one cheap
headless call that it is logged in, and only then sets it. If the login is lost during a run, the run stops
for the user (exit 3) with the /login instruction instead of retrying.

Exit codes: 0 finished (receipt written), 3 needs the user (halt, REPLAN, FAIL after the last
round, a node that failed twice, the CLI not logged in), 75 paused for a usage limit, 1 error.
Settings (harness config): parallel_agents, graph_max_parallel, graph_node_model, graph_permission_mode,
graph_node_max_turns, graph_node_timeout_minutes, graph_max_rounds, graph_wait_margin_seconds,
graph_worktree_links. HARNESS_CLAUDE overrides the claude command (for example a full path).
"""

import argparse
import concurrent.futures
import contextlib
import datetime
import hashlib
import importlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
_workflow = importlib.import_module("harness_workflow")
_limits = importlib.import_module("harness_limits")
_protect = importlib.import_module("harness_protect")

EXIT_DONE, EXIT_ERROR, EXIT_NEEDS_USER, EXIT_PAUSED = 0, 1, 3, 75
HOOKS_DIR = Path(__file__).resolve().parent
SNAPSHOT_ID = {
    "GIT_AUTHOR_NAME": "harness-graph",
    "GIT_AUTHOR_EMAIL": "harness-graph@localhost",
    "GIT_COMMITTER_NAME": "harness-graph",
    "GIT_COMMITTER_EMAIL": "harness-graph@localhost",
}
NOT_PROTECTED_DIRS = (".claude/state/", ".claude/progress/", ".claude/receipts/")
FINGERPRINT_SKIP_DIRS = (".git", "worktrees", "node_modules", "__pycache__")
FINGERPRINT_HASH_LIMIT = 1024 * 1024
DEFAULT_LINKS = ["node_modules", ".dart_tool", ".venv", "venv"]
BLOCKING_RE = re.compile(r"^BLOCKING\s+(\S+?)(?::\d+)?\s+-\s+(.*)$", re.MULTILINE)
PAUSED_HEADING = "## Paused (usage limit)"
CHILD_ENV_DROP = ("CLAUDE_PROJECT_DIR", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
PARALLEL_OFF = (
    'Parallel agents are off. Say "parallel agents on" (runs: python {hooks}/harness_graph.py enable) to turn '
    "them on; until then dispatch the contract's units in this conversation (contract skill step 4)."
)
LOGIN_CHECK_TIMEOUT = 120


class RunnerError(Exception):
    """A condition the runner reports and stops on (exit 1)."""


# ---------------------------------------------------------------- small helpers
def now():
    return _workflow.now()


def local_time(stamp=None):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))


def git(root, *args, env=None, data=None, check=True, raw=False):
    """stdout of a git command run in root (bytes when raw); raises RunnerError when it fails and check is set."""
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        input=data,
        capture_output=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if check and proc.returncode != 0:
        raise RunnerError(f"git {' '.join(args[:3])} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout if raw else proc.stdout.decode("utf-8", "replace")


def claude_command(cfg):
    raw = os.environ.get("HARNESS_CLAUDE") or cfg.get("graph_claude_command")
    if raw:
        if os.name != "nt":
            return shlex.split(raw)
        # Windows paths keep their backslashes (posix=False); drop the quotes around a token such as
        # "C:\Program Files\...\claude.exe", which posix=False leaves in place.
        return [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'" else tok
            for tok in shlex.split(raw, posix=False)
        ]
    found = shutil.which("claude")
    if not found:
        native = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
        found = str(native) if native.is_file() else None
    if not found:
        raise RunnerError("the `claude` command is not on PATH; install Claude Code or set HARNESS_CLAUDE")
    return [found]


def hooks_hint():
    return HOOKS_DIR.as_posix()


def cli_error_text(text):
    """True for the CLI's own error result ("API Error: ..."), which can come with subtype success."""
    return (text or "").startswith("API Error")


def logged_out(text, stderr=""):
    """True when the CLI itself reports a missing or expired login.

    text is a result text (only the CLI's own "API Error" text counts, never a model summary);
    stderr is the CLI's error output.
    """
    if cli_error_text(text):
        low = text.lower()
        if "/login" in low or "authentication_error" in low:
            return True
    return "please run /login" in (stderr or "").lower()


def login_message(cfg):
    try:
        cli = claude_command(cfg)[0]
    except RunnerError:
        cli = "claude"
    return (
        f'The Claude Code CLI is not logged in. In your own terminal run:\n  "{cli}" /login\n'
        'then say "parallel agents on" again.'
    )


def write_parallel_flag(value):
    """Set parallel_agents in the user config (other keys kept); atomic write.

    Raises RunnerError, writing nothing, when the file exists but is not a JSON object.
    """
    target = _common.USER_CONFIG
    data = {}
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            raise RunnerError(f"{target} is not a valid JSON object; fix or remove it, then try again")
    data["parallel_agents"] = value
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def cmd_enable(cfg):
    try:
        cmd = claude_command(cfg)
    except RunnerError as exc:
        print(f"{exc}. Install Claude Code (https://claude.com/claude-code) or set HARNESS_CLAUDE to its full path.")
        return EXIT_ERROR
    probe = cmd + [
        "-p",
        "Reply with OK",
        "--model",
        "haiku",
        "--max-turns",
        "1",
        "--output-format",
        "json",
        "--setting-sources",
        "project",
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="harness-login-") as tmp:
            proc = subprocess.run(
                probe,
                cwd=tmp,
                env=child_env(tmp),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=LOGIN_CHECK_TIMEOUT,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"The Claude Code CLI check failed: {exc}")
        return EXIT_ERROR
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    output = (stdout + "\n" + stderr).strip()
    result_text, is_error = "", False
    for line in stdout.splitlines():
        with contextlib.suppress(ValueError):
            reply = json.loads(line)
            if isinstance(reply, dict) and reply.get("type") == "result":
                result_text, is_error = str(reply.get("result") or ""), bool(reply.get("is_error"))
    failed = proc.returncode != 0 or is_error or cli_error_text(result_text)
    if failed and logged_out(result_text, stderr):
        print(login_message(cfg))
        return EXIT_ERROR
    if failed:
        print("The Claude Code CLI check failed:\n" + "\n".join(output.splitlines()[:5]))
        return EXIT_ERROR
    try:
        write_parallel_flag(True)
    except RunnerError as exc:
        print(exc)
        return EXIT_ERROR
    print(
        "Parallel agents are on. Contracts with 3+ units can now run through "
        f"`python {hooks_hint()}/harness_graph.py run`: ready independent units run in parallel git worktrees, "
        "one headless Claude Code session per unit."
    )
    return EXIT_DONE


def cmd_disable():
    try:
        write_parallel_flag(False)
    except RunnerError as exc:
        print(exc)
        return EXIT_ERROR
    print("Parallel agents are off. Contracts are dispatched in the conversation.")
    return EXIT_DONE


def capture(func, *args):
    """(exit code, stdout + stderr text) of a workflow CLI function run in this process."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(*args)
    return code, (out.getvalue() + err.getvalue()).strip()


# ---------------------------------------------------------------- runner state
def contract_sha(paths):
    return hashlib.sha256(paths.contract.read_bytes()).hexdigest()


def load_state(paths):
    state = _workflow.load_json(paths.graph, {})
    sha = contract_sha(paths)
    if state.get("contract_sha") != sha:
        state = {"contract_sha": sha, "status": "new", "round": 1, "nodes": {}, "fixes": {}, "log": []}
    state.setdefault("nodes", {})
    state.setdefault("fixes", {})
    state.setdefault("log", [])
    state.setdefault("round", 1)
    return state


def save_state(paths, state):
    state["updated"] = now()
    state["log"] = state["log"][-200:]
    _workflow.save_json(paths, paths.graph, state)


def note(paths, state, node, event, detail=""):
    state["log"].append({"ts": now(), "node": node, "event": event, "detail": detail[:500]})
    save_state(paths, state)
    print(f"[graph] {node}: {event}" + (f" - {detail.splitlines()[0][:200]}" if detail else ""), flush=True)


def node_state(state, node_id):
    return state["nodes"].setdefault(node_id, {"status": "pending", "attempts": 0})


@contextlib.contextmanager
def runner_lock(paths):
    """One runner per project: .claude/state/graph.lock holds the pid of the running one."""
    _common.project_state_dir(paths.root)
    lock = paths.state / "graph.lock"
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = None
    if pid and pid != os.getpid() and pid_alive(pid):
        raise RunnerError(f"another graph runner (pid {pid}) is working on this project")
    lock.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def pid_alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True, check=False)
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------- the graph
def build(paths):
    """{"units": [...], "layers": [[ids]], "edges": [(from, to, label)]} from the contract."""
    units = _workflow.parse_units(paths)
    layers = _workflow.unit_layers(units)
    edges = [(dep, u["id"], "after") for u in units for dep in u["after"]]
    last = [u["id"] for u in units if not any(u["id"] in other["after"] for other in units)]
    edges += [(uid, "review", "done") for uid in last]
    edges += [
        ("review", "judge", "pack built"),
        ("judge", "receipt", "PASS"),
        ("judge", "fix", "FAIL"),
        ("fix", "review", "round + 1"),
        ("judge", "stop", "REPLAN"),
    ]
    return {"units": units, "layers": layers, "edges": edges}


def mermaid(graph):
    lines = ["flowchart LR"]
    for unit in graph["units"]:
        lines.append(f'  {unit["id"]}["{unit["id"]} {unit["model"]}: {unit["title"]}"]')
    lines += [
        '  review(["review-pack + integration gate"])',
        '  judge{{"judge (Opus, cold)"}}',
        '  fix["fix round (Opus)"]',
        '  receipt(["receipt + commit"])',
        '  stop(["stop: re-plan"])',
    ]
    for src, dst, label in graph["edges"]:
        lines.append(f"  {src} -->|{label}| {dst}")
    return "\n".join(lines)


def cmd_plan(paths, cfg, args):
    errors = _workflow.validate_contract(paths, cfg, deep=True)
    if errors:
        print("Contract invalid:\n" + "\n".join(f"- {e}" for e in errors), file=sys.stderr)
        return EXIT_ERROR
    graph = build(paths)
    if args.mermaid:
        print(mermaid(graph))
        return EXIT_DONE
    width = int(cfg.get("graph_max_parallel", 2))
    done = _workflow.units_done(paths)
    by_id = {u["id"]: u for u in graph["units"]}
    for index, layer in enumerate(graph["layers"], 1):
        mode = "parallel" if len(layer) > 1 and width > 1 else "sequential"
        print(f"layer {index} ({mode}, up to {width} at a time):")
        for uid in layer:
            unit = by_id[uid]
            flag = "done" if uid in done else "todo"
            after = f" after {', '.join(unit['after'])}" if unit["after"] else ""
            print(f"  {uid} [{flag}] {unit['model']}: {unit['title']}{after}")
    print("then: review-pack -> judge -> PASS: receipt | FAIL: fix round, review again | REPLAN: stop")
    return EXIT_DONE


# ---------------------------------------------------------------- node sessions
UNIT_PROMPT = """You are one node of the harness graph runner. Your only job is to dispatch one subagent and report its answer.

1. Call the Agent tool exactly once with subagent_type "{agent}", model "{model}" and this prompt (copy it exactly):
<<<
{brief}
>>>
2. When it returns, reply with its final report verbatim and stop.

Do not read, edit or run anything yourself and do not dispatch any other agent. If the Agent call is refused, reply with the refusal text verbatim and stop."""

JUDGE_PROMPT = """You are one node of the harness graph runner. Your only job is to run the cold judge.

Call the Agent tool exactly once with subagent_type "judge", model "opus" and exactly this prompt:
{prompt}

When it returns, reply with its verdict verbatim and stop. Do nothing else. If the call is refused, reply with the refusal text verbatim."""


def unit_brief(unit, round_no=1, findings=None):
    lines = [f"UNIT: {unit['id']}"]
    if round_no >= 2:
        lines.append(f"ROUND: {round_no}")
        lines.append("Fix these judge findings and add a test for each:")
        lines += findings or []
    else:
        lines.append(unit["brief"] or f"Implement unit {unit['id']} ({unit['title']}) as the contract describes.")
        lines.append("Read .claude/state/contract.md for the goal, your paths and the acceptance criteria.")
    return "\n".join(lines)


def child_env(cwd):
    env = {k: v for k, v in os.environ.items() if k not in CHILD_ENV_DROP}
    env["HARNESS_GRAPH_NODE"] = "1"
    return env


def model_usage(result):
    """{family: {input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens}} of a result."""
    totals = {}
    usage = result.get("modelUsage") if isinstance(result.get("modelUsage"), dict) else {}
    names = {
        "inputTokens": "input_tokens",
        "cacheCreationInputTokens": "cache_creation_input_tokens",
        "cacheReadInputTokens": "cache_read_input_tokens",
        "outputTokens": "output_tokens",
    }
    for model, fields in usage.items():
        if not isinstance(fields, dict):
            continue
        bucket = totals.setdefault(_workflow.normalize_model(model) or "unknown", {})
        for source, target in names.items():
            if isinstance(fields.get(source), int):
                bucket[target] = bucket.get(target, 0) + fields[source]
    return totals


def kill_tree(proc):
    """Kill the node process and the tool processes it started."""
    if os.name == "nt":
        done = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
        if done.returncode == 0:
            return
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    with contextlib.suppress(OSError):
        proc.kill()


def run_session(paths, cfg, cwd, node_id, prompt):
    """Run one headless node session in cwd; returns {"ok", "text", "cost", "usage", "limited", "error"}.

    Every rate_limit_event of the stream updates the usage readings; the stream and stderr are kept in
    .claude/state/graph-logs/ of the main project.
    """
    logs = paths.state / "graph-logs"
    logs.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", node_id)
    stream_log = logs / f"{safe}.jsonl"
    err_log = logs / f"{safe}.err"
    cmd = claude_command(cfg) + [
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        str(cfg.get("graph_node_model", "sonnet")),
        "--permission-mode",
        str(cfg.get("graph_permission_mode", "acceptEdits")),
        "--max-turns",
        str(int(cfg.get("graph_node_max_turns", 40))),
    ]
    timeout = float(cfg.get("graph_node_timeout_minutes", 90)) * 60
    outcome = {"ok": False, "text": "", "cost": 0.0, "usage": {}, "limited": False, "error": ""}
    with open(stream_log, "w", encoding="utf-8") as out_fh, open(err_log, "w", encoding="utf-8") as err_fh:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=child_env(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err_fh,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            outcome["error"] = f"could not start claude: {exc}"
            return outcome
        timed_out = []

        def expire():
            timed_out.append(True)
            kill_tree(proc)

        timer = threading.Timer(timeout, expire)
        timer.start()
        try:
            for line in proc.stdout:
                out_fh.write(line)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if _limits.record_stream(message, cfg):
                    continue
                if message.get("type") == "result":
                    outcome["text"] = str(message.get("result") or "")
                    outcome["ok"] = (
                        message.get("subtype") == "success"
                        and not message.get("is_error")
                        and not cli_error_text(outcome["text"])
                    )
                    outcome["cost"] = float(message.get("total_cost_usd") or 0)
                    outcome["usage"] = model_usage(message)
                    outcome["limited"] = "usage_limit" in json.dumps(message.get("api_error_status") or "")
                    if not outcome["ok"]:
                        outcome["error"] = f"{message.get('subtype')}: {outcome['text'][:300]}"
            proc.wait()
        finally:
            timer.cancel()
    if not outcome["ok"] or proc.returncode != 0:
        stderr_text = ""
        with contextlib.suppress(OSError):
            stderr_text = err_log.read_text(encoding="utf-8", errors="replace")
        if logged_out(outcome["text"], stderr_text):
            outcome["ok"] = False
            outcome["logged_out"] = True
    if timed_out:
        outcome["ok"] = False
        outcome["error"] = f"timed out after {timeout / 60:g} minutes (graph_node_timeout_minutes); node killed"
    if proc.returncode != 0 and not outcome["error"]:
        outcome["error"] = f"claude exited with {proc.returncode} (see {err_log.relative_to(paths.root).as_posix()})"
        outcome["ok"] = False
    if not outcome["text"] and not outcome["error"]:
        outcome["error"] = "the session ended without a result message"
    _workflow.log_event(
        paths, "graph_node", node=node_id, cost_usd=outcome["cost"], usage=outcome["usage"], ok=outcome["ok"]
    )
    return outcome


def done_count(tree_paths, unit_id):
    return sum(
        1 for e in _workflow.read_events(tree_paths) if e.get("event") == "subagent_done" and e.get("unit") == unit_id
    )


# ---------------------------------------------------------------- worktrees
def tree_object(root, base, excludes):
    """Tree object of root's current files (tracked and untracked, ignored left out), via a throwaway index."""
    with tempfile.TemporaryDirectory(prefix="harness-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if base:
            git(root, "read-tree", base, env=env)
        specs = [":(exclude).claude/state"] + [f":(exclude){name}" for name in excludes]
        git(root, "add", "-A", "--", ".", *specs, env=env)
        return git(root, "write-tree", env=env).strip()


def snapshot(root, excludes=()):
    """A commit object of the main tree as it is now (uncommitted work included); HEAD and the index stay."""
    head = git(root, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    tree = tree_object(root, head or None, excludes)
    args = ["commit-tree", tree, "-m", "harness graph snapshot"] + (["-p", head] if head else [])
    return git(root, *args, env=SNAPSHOT_ID).strip()


def worktree_root(paths):
    key = hashlib.sha256(str(paths.root).encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / "harness-graph-worktrees" / key


def links_for(paths, cfg):
    names = cfg.get("graph_worktree_links")
    names = names if isinstance(names, list) else DEFAULT_LINKS
    return [n for n in names if isinstance(n, str) and (paths.root / n).exists()]


def make_worktree(paths, cfg, unit_id, base):
    """A detached worktree of the snapshot, with the contract state and dependency folders of the main tree."""
    target = worktree_root(paths) / unit_id
    if target.exists():
        git(paths.root, "worktree", "remove", "--force", str(target), check=False)
        shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    git(paths.root, "worktree", "add", "--detach", str(target), base)
    tree = _workflow.Paths(target)
    _common.project_state_dir(target)
    for source in (paths.contract, paths.dispatch, paths.override, paths.phase, paths.events, paths.doc_models):
        if source.exists():
            shutil.copy2(source, tree.state / source.name)
    copied = len(_workflow.read_events(tree))
    (tree.state / "graph-base-events").write_text(str(copied), encoding="utf-8")
    linked = []
    for name in links_for(paths, cfg):
        link = target / name
        if link.exists():
            continue
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(paths.root / name, link, target_is_directory=(paths.root / name).is_dir())
            linked.append(name)
        except OSError:
            continue
    return target, linked


def under_claude(rel):
    """Under .claude/ outside the notes and state folders (case-insensitive, as on Windows)."""
    lower = rel.lower()
    return lower.startswith(".claude/") and not lower.startswith(NOT_PROTECTED_DIRS)


def unclaimed_protected(root, cfg, unit, base, after_tree, project=None):
    """Paths changed between base and after_tree that the harness protects and the unit's paths: do not claim.

    Protected: matched by protected_deny_globs / protected_ask_globs (as harness_protect.decide does, against the
    absolute path in the main project), named package.json, or under .claude/ outside .claude/state/,
    .claude/progress/ and .claude/receipts/ (case-insensitive, as on Windows). Every path is listed (renames off,
    deletions included); a new or changed symlink outside the unit's paths counts too, as it can point at a
    protected file. __pycache__ folders and .pyc files are ignored. root is where git runs (a worktree or the
    project); project is the main project root the globs are matched in.
    """
    raw = git(root, "diff", "--raw", "-z", "--no-renames", base, after_tree, raw=True)
    tokens = raw.split(b"\0")
    found = []
    for meta, name in zip(tokens[0::2], tokens[1::2], strict=False):
        fields = meta.decode("ascii", "replace").lstrip(":").split()
        rel = name.decode("utf-8", "replace")
        if "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        lower = rel.lower()
        protected = (
            _protect.decide((Path(project or root) / rel).as_posix(), cfg)[0] is not None
            or lower.rsplit("/", 1)[-1] == "package.json"
            or under_claude(rel)
            or (len(fields) > 1 and fields[1] == "120000")
        )
        if protected and not _workflow.path_allowed(rel, unit["paths"]):
            found.append(rel)
    return found


def protected_fingerprint(root, cfg=None):
    """{relative posix path: sha256, 'size:<bytes>:<mtime_ns>' (over 1 MiB), 'unreadable:<bytes>:<mtime_ns>' or
    'symlink:target'} of every file under .claude/ (not state, progress, receipts or __pycache__; a protected glob
    of cfg still counts progress and receipts) and of package.json: covers the gitignored ones
    (settings.local.json) that a git tree leaves out. .git, worktrees and node_modules are not walked."""
    root = Path(root)
    found = {}

    def entry(full, rel):
        try:
            if os.path.islink(full):
                found[rel] = "symlink:" + os.readlink(full)
                return
            stat = os.lstat(full)
            if stat.st_size > FINGERPRINT_HASH_LIMIT:
                found[rel] = f"size:{stat.st_size}:{stat.st_mtime_ns}"
            else:
                found[rel] = hashlib.sha256(Path(full).read_bytes()).hexdigest()
        except OSError:
            try:
                stat = os.lstat(full)
                found[rel] = f"unreadable:{stat.st_size}:{stat.st_mtime_ns}"
            except OSError:
                found[rel] = "unreadable"

    for folder, dirs, files in os.walk(root / ".claude", followlinks=False):
        rel_dir = Path(folder).relative_to(root).as_posix()
        dirs[:] = [d for d in dirs if d not in FINGERPRINT_SKIP_DIRS and f"{rel_dir}/{d}" != ".claude/state"]
        for name in files + [d for d in dirs if os.path.islink(os.path.join(folder, d))]:
            rel = f"{rel_dir}/{name}"
            if not under_claude(rel) and not (
                cfg is not None and _protect.decide((root / rel).as_posix(), cfg)[0] is not None
            ):
                continue
            entry(os.path.join(folder, name), rel)
    if os.path.lexists(root / "package.json"):
        entry(root / "package.json", "package.json")
    return found


def fingerprint_changes(unit, before, after):
    return [
        rel
        for rel in sorted(set(before) | set(after))
        if before.get(rel) != after.get(rel) and not _workflow.path_allowed(rel, unit["paths"])
    ]


def check_worktree(cfg, unit, target, base, linked, project):
    """(after_tree, protected files outside the unit's paths) of a finished worktree; nothing is applied or merged.
    Globs are matched against the main project's paths. A halted worktree is not checked (after_tree None)."""
    if _workflow.Paths(target).halted.exists():
        return None, []
    after_tree = tree_object(target, base, linked)
    return after_tree, unclaimed_protected(target, cfg, unit, base, after_tree, project)


def collect_worktree(paths, unit, target, base, after_tree):
    """Apply the worktree's changes to the main tree and merge its harness records; returns (ok, detail)."""
    unit_id = unit["id"]
    tree = _workflow.Paths(target)
    try:
        before = int((tree.state / "graph-base-events").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = 0
    new_events = _workflow.read_events(tree)[before:]
    with open(paths.events, "a", encoding="utf-8") as fh:
        for event in new_events:
            if event.get("event") != "graph_node":
                fh.write(json.dumps(event) + "\n")
    data, theirs = _workflow.load_dispatch(paths), _workflow.load_dispatch(tree)
    data["escalated"].update(theirs.get("escalated") or {})
    _workflow.save_json(paths, paths.dispatch, data)
    if tree.halted.exists():
        shutil.copy2(tree.halted, paths.halted)
        _workflow.set_phase(paths, "HALTED", f"{unit_id} halted in its worktree")
        return False, tree.halted.read_text(encoding="utf-8")
    patch = git(target, "diff", "--binary", "--no-renames", "--no-color", "--full-index", base, after_tree, raw=True)
    if patch.strip():
        proc = subprocess.run(
            ["git", "-C", str(paths.root), "apply", "--binary", "--whitespace=nowarn", "-"],
            input=patch,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            return False, "its changes did not apply to the main tree: " + proc.stderr.decode("utf-8", "replace")
    return True, f"{len(patch.splitlines())} patch lines applied"


def drop_worktree(paths, target):
    git(paths.root, "worktree", "remove", "--force", str(target), check=False)
    shutil.rmtree(target, ignore_errors=True)
    git(paths.root, "worktree", "prune", check=False)


# ---------------------------------------------------------------- node runners
def dispatch_prompt(paths, unit, round_no=1, findings=None):
    data = _workflow.load_dispatch(paths)
    model, _why = _workflow.effective_model(paths, unit, round_no, data)
    agent = _workflow.IMPLEMENTER if unit["kind"] == "code" else _workflow.DOC_WRITER
    return UNIT_PROMPT.format(agent=agent, model=model, brief=unit_brief(unit, round_no, findings))


def run_unit_here(paths, cfg, state, unit, round_no=1, findings=None):
    node_id = unit["id"] if round_no == 1 else f"{unit['id']}-round{round_no}"
    entry = node_state(state, node_id)
    entry.update(status="running", started=now(), attempts=entry["attempts"] + 1, where="main tree")
    note(paths, state, node_id, "started", f"attempt {entry['attempts']} in the main tree")
    state.pop("stop_reason", None)
    before = done_count(paths, unit["id"])
    excludes = links_for(paths, cfg)
    start = snapshot(paths.root, excludes)
    fingerprint = protected_fingerprint(paths.root, cfg)
    outcome = run_session(paths, cfg, paths.root, node_id, dispatch_prompt(paths, unit, round_no, findings))
    ok = done_count(paths, unit["id"]) > before and not paths.halted.exists()
    outside = unclaimed_protected(paths.root, cfg, unit, start, tree_object(paths.root, start, excludes), paths.root)
    for rel in fingerprint_changes(unit, fingerprint, protected_fingerprint(paths.root, cfg)):
        if rel not in outside:
            outside.append(rel)
    if outside:
        ok = False
        outcome = {**outcome, "error": PROTECTED_ERROR + ", ".join(outside)}
        protected_halt(paths, state, node_id, outcome["error"], applied=True)
    return finish_node(paths, state, node_id, ok, outcome)


def run_unit_worktree(paths, cfg, base, unit):
    """Runs in a worker thread: (unit, ok, outcome, detail). State is written by the caller only."""
    target, linked = None, None
    try:
        target, linked = make_worktree(paths, cfg, unit["id"], base)
        tree = _workflow.Paths(target)
        before = done_count(tree, unit["id"])
        outcome = run_session(paths, cfg, target, unit["id"], dispatch_prompt(tree, unit))
        ok = done_count(tree, unit["id"]) > before and not tree.halted.exists()
        return unit, ok, outcome, target, linked
    except (RunnerError, OSError) as exc:
        return unit, False, {"error": str(exc), "text": "", "cost": 0.0, "limited": False}, target, linked


def run_parallel(paths, cfg, state, batch):
    state.pop("stop_reason", None)
    base = snapshot(paths.root)
    for unit in batch:
        entry = node_state(state, unit["id"])
        entry.update(status="running", started=now(), attempts=entry["attempts"] + 1, where="worktree")
        note(paths, state, unit["id"], "started", f"attempt {entry['attempts']} in a worktree (parallel)")
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
        futures = [pool.submit(run_unit_worktree, paths, cfg, base, unit) for unit in batch]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda r: _workflow.unit_sort_key(r[0]["id"]))
    # every finished worktree is checked before any patch is applied or any record merged
    checked, violations = {}, {}
    for unit, ok, _outcome, target, linked in results:
        if target is not None and (ok or _workflow.Paths(target).halted.exists()):
            checked[unit["id"]] = check_worktree(cfg, unit, target, base, linked, paths.root)
            if checked[unit["id"]][1]:
                violations[unit["id"]] = PROTECTED_ERROR + ", ".join(checked[unit["id"]][1])
    if violations:
        ids = list(violations)
        error = "; ".join([violations[ids[0]]] + [f"{uid} {violations[uid]}" for uid in ids[1:]])
        protected_halt(paths, state, ids[0], error, applied=False)
    all_ok = True
    for unit, ok, outcome, target, _linked in results:
        detail = ""
        if target is not None:
            if unit["id"] in violations:
                ok, detail = False, violations[unit["id"]]
            elif violations:
                if ok:
                    ok = False
                    detail = "not applied: the run halted (another unit of its batch changed protected files)"
            elif ok:
                ok, detail = collect_worktree(paths, unit, target, base, checked[unit["id"]][0])
            elif unit["id"] in checked:
                collect_worktree(paths, unit, target, base, None)
            drop_worktree(paths, target)
        if detail and not ok:
            outcome = {**outcome, "error": detail}
        all_ok = finish_node(paths, state, unit["id"], ok, outcome) and all_ok
    return all_ok


PROTECTED_ERROR = "changed protected files outside its paths: "


def protected_halt(paths, state, node_id, error, applied):
    """A node changed files that control the harness (settings, gate, hooks, package.json) outside its unit.

    Never retried: the run halts (a new contract is needed to continue, so the unit cannot count as done) and
    stops for the user. In a worktree nothing reached the main tree; in the main tree the change is there.
    """
    where = (
        "the change is in your work tree: review and revert it "
        "(if you edited these files yourself while the run was going, that is the cause)"
        if applied
        else "nothing was applied"
    )
    _workflow.halt(paths, f"{node_id} {error}", f"{where}; then rewrite the contract to continue")
    state["stop_reason"] = f"{node_id} {error}; {where}"


def finish_node(paths, state, node_id, ok, outcome):
    """Record a node's end. A node that failed while the usage guard is above ok was refused or wrapped up by
    the guard, not broken: it goes back to pending and the attempt is not counted."""
    entry = node_state(state, node_id)
    entry.update(
        status="done" if ok else "failed",
        finished=now(),
        cost_usd=round(float(entry.get("cost_usd", 0)) + float(outcome.get("cost") or 0), 4),
    )
    detail = outcome.get("error") or outcome.get("text") or ""
    event = "done" if ok else "failed"
    if not ok and outcome.get("logged_out"):
        entry.update(status="pending", attempts=max(0, entry["attempts"] - 1))
        event = "stopped: the Claude Code CLI is not logged in (not counted as an attempt)"
        state.setdefault("stop_reason", login_message(_common.load_config(paths.root)))
    elif not ok and _limits.evaluate(_common.load_config(paths.root))["level"] != "ok":
        entry.update(status="pending", attempts=max(0, entry["attempts"] - 1))
        event = "stopped by the usage guard (not counted as an attempt)"
    note(paths, state, node_id, event, detail)
    return ok


def run_judge(paths, cfg, state):
    entry = node_state(state, f"judge-round{state['round']}")
    entry.update(status="running", started=now(), attempts=entry["attempts"] + 1)
    note(paths, state, f"judge-round{state['round']}", "started")
    outcome = run_session(
        paths,
        cfg,
        paths.root,
        f"judge-round{state['round']}",
        JUDGE_PROMPT.format(prompt=_workflow.JUDGE_REVIEW_PROMPT),
    )
    ok = paths.verdict.exists()
    finish_node(paths, state, f"judge-round{state['round']}", ok, outcome)
    return ok


def fixes_from_verdict(paths, verdict):
    """{unit id: [BLOCKING lines]} and the lines no unit owns."""
    fixes, orphans = {}, []
    for match in BLOCKING_RE.finditer(verdict):
        rel = _workflow.rel_path(match.group(1), paths) or match.group(1)
        owners = _workflow.units_for_path(paths, rel)
        if owners:
            fixes.setdefault(owners[0], []).append(match.group(0).strip())
        else:
            orphans.append(match.group(0).strip())
    return fixes, orphans


# ---------------------------------------------------------------- usage pause and progress file
def replace_section(text, heading, body):
    """text with the `heading` section replaced by body (removed when body is None); added after Updated: if new."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower() == heading.lower()), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        replacement = [] if body is None else [heading, *body]
        lines[start:end] = replacement
        if body is None and start < len(lines) and not lines[start].strip():
            del lines[start]
    elif body is not None:
        anchor = next((i for i, line in enumerate(lines) if line.startswith("Updated:")), None)
        if anchor is None:
            anchor = next((i for i, line in enumerate(lines) if line.startswith("# ")), -1)
        lines[anchor + 1 : anchor + 1] = ["", heading, *body]
    return "\n".join(lines).rstrip() + "\n"


def set_updated(text):
    stamp = f"Updated: {local_time()}"
    if re.search(r"^Updated:.*$", text, re.MULTILINE):
        return re.sub(r"^Updated:.*$", stamp, text, count=1, flags=re.MULTILINE)
    return text


def write_pause(paths, cfg, info, state, next_nodes):
    """Write the `## Paused (usage limit)` section (and Next step) of the progress file; returns its path."""
    progress = _common.progress_path(paths.root, cfg)
    units = _workflow.parse_units(paths)
    done = _workflow.units_done(paths)
    resume = f"python {hooks_hint()}/harness_graph.py run"
    resets = _limits.clock(info["resets_at"]) if info["resets_at"] else "unknown"
    pause = [
        f"- When: {local_time()}; why: {info['reason']}",
        "- Done: "
        + (
            ", ".join(sorted(done, key=_workflow.unit_sort_key)) + " (each unit's gate passed)"
            if done
            else "no unit finished yet"
        ),
        "- Cut off: nothing; the runner starts no node at this level and running nodes were allowed to finish",
        f"- Next: after the reset ({resets}) run `{resume}`; next nodes: {', '.join(next_nodes) or 'review'}",
    ]
    next_step = [
        f"Resume the graph after the usage reset ({resets}): `{resume}` (next: {', '.join(next_nodes) or 'review'})."
    ]
    if progress.exists():
        text = progress.read_text(encoding="utf-8")
    else:
        goal = (_workflow.contract_section(paths, "Goal").splitlines() or ["contract task"])[0]
        milestones = [f"- [{'x' if u['id'] in done else ' '}] {u['id']} {u['title']}" for u in units]
        text = "\n".join(
            [
                f"# Progress: {paths.root.name}",
                f"Updated: {local_time()}",
                "",
                "## Current task",
                f"{goal.rstrip('.')}. Started {datetime.date.today().isoformat()}.",
                "Done when: the judge passes the contract in .claude/state/contract.md and the receipt is written",
                "",
                "## Next step",
                "",
                "## Context pointers",
                "- .claude/state/contract.md: the plan, units, paths and acceptance criteria",
                f"- `python {hooks_hint()}/harness_graph.py status`: node states and the runner log",
                "",
                "## Milestones",
                *milestones,
                "",
                "## Decisions",
                "",
                "## Blockers / open questions",
                "",
                "## Backlog",
            ]
        )
    text = replace_section(text, "## Next step", next_step)
    text = replace_section(text, PAUSED_HEADING, pause)
    progress.write_text(set_updated(text), encoding="utf-8")
    return progress


def clear_pause(paths, cfg):
    progress = _common.progress_path(paths.root, cfg)
    if progress.exists():
        text = progress.read_text(encoding="utf-8")
        if PAUSED_HEADING.lower() in text.lower():
            progress.write_text(set_updated(replace_section(text, PAUSED_HEADING, None)), encoding="utf-8")


def next_nodes(paths, state):
    units = _workflow.parse_units(paths)
    done = _workflow.units_done(paths)
    phase = _workflow.current_phase(paths)
    if phase == "FIX":
        return [f"{uid}-round{state['round']}" for uid in state.get("fixes", {})]
    if phase == "REVIEW":
        return ["judge"] if not paths.verdict.exists() else ["receipt"]
    ready = [u["id"] for u in units if u["id"] not in done and set(u["after"]) <= done]
    return ready


# ---------------------------------------------------------------- the run loop
def needs_user(paths, state, reason):
    state["status"] = "needs_user"
    state["reason"] = reason
    note(paths, state, "graph", "needs the user", reason)
    print(f"\nThe graph stopped and needs you: {reason}", file=sys.stderr)
    return EXIT_NEEDS_USER


def wait_or_pause(paths, cfg, state, info, wait):
    """Pause for the usage level: write the progress file, then sleep until the reset (wait) or exit 75."""
    pending = next_nodes(paths, state)
    progress = write_pause(paths, cfg, info, state, pending)
    state["status"] = "paused_usage"
    state["reason"] = info["reason"]
    note(paths, state, "graph", "paused for a usage limit", f"{info['reason']}; progress: {progress.name}")
    if not wait or not info["resets_at"]:
        print(
            f"\nPaused at a safe point: {info['reason']}. {progress.name} has the pause record. Resume with "
            f"`python {hooks_hint()}/harness_graph.py run` after the reset"
            + ("" if info["resets_at"] else " (the reset time was not reported, so --wait-for-reset cannot wait)")
            + ".",
            file=sys.stderr,
        )
        return EXIT_PAUSED
    delay = max(0.0, float(info["resets_at"]) - time.time()) + float(cfg.get("graph_wait_margin_seconds", 120))
    print(
        f"[graph] waiting {int(delay // 60)} minutes for the usage reset ({_limits.clock(info['resets_at'])})",
        flush=True,
    )
    time.sleep(delay)
    clear_pause(paths, cfg)
    state["status"] = "running"
    save_state(paths, state)
    return None


def finish_receipt(paths, cfg, state, commit):
    message = paths.review / "commit-msg.txt"
    if _workflow.current_phase(paths) == "RECEIPT" and message.exists():
        written = (
            sorted(paths.receipts.glob("*.md"), key=lambda p: p.stat().st_mtime) if paths.receipts.exists() else []
        )
        receipt = written[-1].relative_to(paths.root).as_posix() if written else None
    else:
        code, output = capture(_workflow.cmd_receipt, paths, cfg, ["--rounds", str(state["round"])])
        if code != 0:
            return needs_user(paths, state, f"receipt refused: {output}")
        note(paths, state, "receipt", "done", output)
        receipt = json.loads(output[output.index("{") :]).get("receipt") if "{" in output else None
    if commit:
        pack = _workflow.load_json(paths.pack, {})
        files = [
            f
            for f in pack.get("files", [])
            if (paths.root / f).exists() or git(paths.root, "ls-files", "--", f, check=False).strip()
        ]
        if receipt:
            files.append(receipt)
        if not files:
            return needs_user(paths, state, "nothing to commit: the review pack lists no files")
        # The pathspec limits the commit to the task's files; anything the user staged before stays staged.
        git(paths.root, "add", "-A", "--", *files)
        git(paths.root, "commit", "-q", "-F", str(paths.review / "commit-msg.txt"), "--", *files)
        sha = git(paths.root, "rev-parse", "--short", "HEAD").strip()
        state["status"] = "done"
        note(paths, state, "commit", "done", f"commit {sha}; task state archived")
        capture(_workflow.cmd_close, paths)
        print(
            f"\nDone: commit {sha}, receipt {receipt}. Not pushed. Run /ship step 6 (harden) for the failure classes in the receipt."
        )
        return EXIT_DONE
    state["status"] = "done"
    save_state(paths, state)
    print(
        f"\nDone: judge PASS, receipt {receipt}. Commit with `git commit -F .claude/state/review/commit-msg.txt` after "
        f"checking `git status --short`, then `python {hooks_hint()}/harness_workflow.py close` (or rerun with --commit)."
    )
    return EXIT_DONE


def step(paths, cfg, state, args):
    """Run the next node(s); returns an exit code to stop with, or None to continue."""
    if paths.halted.exists() or _workflow.current_phase(paths) == "HALTED":
        return needs_user(
            paths, state, "the harness halted; read .claude/state/halted.md, re-plan and save the contract"
        )
    phase = _workflow.current_phase(paths)
    if phase == "REPLAN":
        return needs_user(
            paths, state, "the judge asked for a new plan (REPLAN); re-plan in plan mode and save the contract"
        )
    if phase == "RECEIPT":
        if args.commit:
            return finish_receipt(paths, cfg, state, True)
        print("The receipt is written (phase RECEIPT); commit and close, or rerun with --commit.")
        return EXIT_DONE
    if phase == "FIX":
        units = {u["id"]: u for u in _workflow.parse_units(paths)}
        for uid, findings in sorted(state.get("fixes", {}).items()):
            node_id = f"{uid}-round{state['round']}"
            if node_state(state, node_id)["status"] == "done":
                continue
            if node_state(state, node_id)["attempts"] >= 2:
                return needs_user(paths, state, f"fix node {node_id} failed twice")
            run_unit_here(paths, cfg, state, units[uid], state["round"], findings)
            return needs_user(paths, state, state.pop("stop_reason")) if "stop_reason" in state else None
    units = _workflow.parse_units(paths)
    done = _workflow.units_done(paths)
    pending = [u for u in units if u["id"] not in done]
    if pending and phase != "FIX":
        ready = [u for u in pending if set(u["after"]) <= done]
        failed = [u["id"] for u in ready if node_state(state, u["id"])["attempts"] >= 2]
        if failed:
            return needs_user(paths, state, f"unit {', '.join(failed)} failed twice; see `harness_graph.py status`")
        width = max(1, int(args.max_parallel or cfg.get("graph_max_parallel", 2)))
        batch = ready[:width]
        if len(batch) == 1:
            run_unit_here(paths, cfg, state, batch[0])
            if "stop_reason" in state:
                return needs_user(paths, state, state.pop("stop_reason"))
        else:
            run_parallel(paths, cfg, state, batch)
            if "stop_reason" in state:
                return needs_user(paths, state, state.pop("stop_reason"))
        return None
    if phase in (None, "CONTRACT", "EXECUTE", "FIX"):
        code, output = capture(_workflow.cmd_review_pack, paths, cfg)
        if code != 0:
            return needs_user(paths, state, f"review-pack failed (integration gate): {output[-1500:]}")
        note(paths, state, "review", "done", f"round {state['round']} pack built")
        return None
    if phase == "REVIEW":
        if not paths.verdict.exists():
            if node_state(state, f"judge-round{state['round']}")["attempts"] >= 2:
                return needs_user(paths, state, "the judge node produced no verdict twice")
            run_judge(paths, cfg, state)
            return needs_user(paths, state, state.pop("stop_reason")) if "stop_reason" in state else None
        verdict = paths.verdict.read_text(encoding="utf-8")
        if re.search(r"^VERDICT:\s*PASS\b", verdict, re.MULTILINE):
            return finish_receipt(paths, cfg, state, args.commit)
        return needs_user(paths, state, "the verdict was not captured as PASS, FAIL or REPLAN; read verdict.md")
    return needs_user(paths, state, f"no rule for phase {phase}")


def after_verdict(paths, cfg, state):
    """FAIL verdict just captured (phase FIX): plan the fix nodes, or stop after the last round."""
    if _workflow.current_phase(paths) != "FIX":
        return None
    verdict = paths.verdict.read_text(encoding="utf-8") if paths.verdict.exists() else ""
    record = _workflow.load_json(_workflow.verdict_record_path(paths), {})
    digest = f"{record.get('fingerprint')}:{hashlib.sha256(verdict.encode('utf-8')).hexdigest()}"
    if state.get("handled_verdict") == digest:
        return None
    state["handled_verdict"] = digest
    if state["round"] >= int(cfg.get("graph_max_rounds", 2)):
        blocking = "\n".join(m.group(0) for m in BLOCKING_RE.finditer(verdict))
        return needs_user(paths, state, f"judge FAIL after round {state['round']}:\n{blocking}")
    fixes, orphans = fixes_from_verdict(paths, verdict)
    if orphans or not fixes:
        return needs_user(
            paths, state, "judge FAIL with findings outside every unit:\n" + "\n".join(orphans or [verdict[:800]])
        )
    state["round"] += 1
    state["fixes"] = fixes
    note(paths, state, "judge", "FAIL", f"round {state['round']} fixes: {', '.join(sorted(fixes))}")
    return None


def cmd_run(paths, cfg, args):
    if not args.dry_run and cfg.get("parallel_agents") is not True:
        print(PARALLEL_OFF.format(hooks=hooks_hint()), file=sys.stderr)
        return EXIT_ERROR
    if not paths.contract.exists():
        print("No contract at .claude/state/contract.md; plan the task with the contract skill first.", file=sys.stderr)
        return EXIT_ERROR
    errors = _workflow.validate_contract(paths, cfg, deep=True)
    if errors:
        print("Contract invalid:\n" + "\n".join(f"- {e}" for e in errors), file=sys.stderr)
        return EXIT_ERROR
    if git(paths.root, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        print("The graph runner needs a git work tree (worktrees, diffs, the review pack).", file=sys.stderr)
        return EXIT_ERROR
    if args.dry_run:
        return cmd_plan(paths, cfg, argparse.Namespace(mermaid=False))
    claude_command(cfg)
    if not _workflow.current_phase(paths):
        _workflow.set_phase(paths, "CONTRACT", "graph runner started")
    with runner_lock(paths):
        state = load_state(paths)
        if state.get("status") == "paused_usage":
            clear_pause(paths, cfg)
        state["status"] = "running"
        note(paths, state, "graph", "run started", f"phase {_workflow.current_phase(paths)}, round {state['round']}")
        while True:
            info = _limits.evaluate(cfg)
            if info["level"] != "ok":
                code = wait_or_pause(paths, cfg, state, info, args.wait_for_reset)
                if code is not None:
                    return code
                continue
            code = step(paths, cfg, state, args)
            if code is not None:
                return code
            code = after_verdict(paths, cfg, state)
            if code is not None:
                return code


def cmd_status(paths, cfg):
    state = _workflow.load_json(paths.graph, {})
    print(f"parallel agents: {'on' if cfg.get('parallel_agents') is True else 'off'}")
    print(
        f"phase: {_workflow.current_phase(paths) or 'none'}; runner: {state.get('status', 'never run')}; round {state.get('round', 1)}"
    )
    if state.get("reason"):
        print(f"reason: {state['reason']}")
    for node_id, entry in sorted(state.get("nodes", {}).items()):
        print(
            f"  {node_id:16} {entry.get('status', '?'):8} attempts {entry.get('attempts', 0)}  "
            f"${entry.get('cost_usd', 0):.2f}  {entry.get('where', '')}"
        )
    if paths.contract.exists():
        done = _workflow.units_done(paths)
        print(
            f"units done: {', '.join(sorted(done, key=_workflow.unit_sort_key)) or 'none'}; next: {', '.join(next_nodes(paths, load_state(paths))) or '-'}"
        )
    info = _limits.evaluate(cfg)
    print(f"usage guard: {info['level']}" + (f" ({info['reason']})" if info["reason"] else ""))
    for entry in state.get("log", [])[-8:]:
        print(f"  {entry['ts']} {entry['node']}: {entry['event']} {entry.get('detail', '')[:120]}")
    return EXIT_DONE


def cmd_reset(paths):
    if paths.graph.exists():
        paths.graph.unlink()
    print("Graph runner state removed; units already done stay done (their events are kept).")
    return EXIT_DONE


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--mermaid", action="store_true")
    run = sub.add_parser("run")
    run.add_argument("--max-parallel", type=int)
    run.add_argument("--wait-for-reset", action="store_true")
    run.add_argument("--commit", action="store_true", help="commit locally after the receipt (never pushes)")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    sub.add_parser("reset")
    sub.add_parser("enable")
    sub.add_parser("disable")
    args = parser.parse_args(argv)
    paths = _workflow.Paths(_workflow.find_project())
    cfg = _common.load_config(paths.root)
    try:
        if args.command == "plan":
            if not paths.contract.exists():
                print("No contract at .claude/state/contract.md.", file=sys.stderr)
                return EXIT_ERROR
            return cmd_plan(paths, cfg, args)
        if args.command == "run":
            return cmd_run(paths, cfg, args)
        if args.command == "status":
            return cmd_status(paths, cfg)
        if args.command == "enable":
            return cmd_enable(cfg)
        if args.command == "disable":
            return cmd_disable()
        return cmd_reset(paths)
    except (RunnerError, RuntimeError) as exc:
        print(f"graph runner error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
