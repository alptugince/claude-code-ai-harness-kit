"""Shared helpers for the ai-harness-kit hooks."""

import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

SHIPPED_DEFAULTS = Path(__file__).resolve().parent / "harness_defaults.json"
USER_CONFIG = Path.home() / ".claude" / "harness" / "config.json"
STATE_DIR = Path.home() / ".claude" / "harness" / "state"
STATE_MAX_AGE_SECONDS = 14 * 86400
LEARNING_STATE_FILE = "self-learning.json"  # holds last_run; never pruned

# Fallbacks. Guard patterns, markers and exempt globs ship in harness_defaults.json next to this
# file, so they travel with the hooks in both user and project scope. The protect globs, the
# document routing keys and the code read keys are repeated here so they still apply if that file
# is missing.
DEFAULTS = {
    "run_formatters": True,
    "run_linters": True,
    "stop_gate": True,
    "stop_gate_max_blocks": 3,
    "stop_gate_timeout_seconds": 900,
    "progress_enabled": True,
    "progress_file": "PROGRESS.md",
    "progress_max_lines": 80,
    "progress_inject_max_chars": 8000,
    "progress_max_blocks": 2,
    "progress_create_nudge_files": 8,
    "progress_create_nudge_minutes": 30,
    "doc_routing": True,
    "doc_suffixes": [".md", ".mdx", ".markdown", ".rst", ".adoc", ".asciidoc", ".tex", ".org"],
    "doc_binary_suffixes": [".pdf", ".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".epub"],
    "doc_exempt_globs": ["**/.claude/**", "**/CLAUDE.md", "**/CLAUDE.local.md", "**/AGENTS.md", "**/MEMORY.md", "**/SKILL.md"],
    "doc_read_max_bytes": 16000,
    "doc_read_max_lines": 150,
    "doc_write_max_lines": 30,
    "review_gate": True,
    "review_min_lines": 100,
    "review_min_files": 3,
    "review_min_files_lines": 30,
    "review_max_blocks": 1,
    "context_nudge_tokens": 60000,
    "turn_nudge_tokens": 250000,
    "opus_edit_nudge": 3,
    "workflow_advise_at": 2,
    "workflow_max_same_failure": 3,
    "solo_models": ["sonnet", "haiku"],
    "usage_guard": True,
    "usage_wrapup_five_hour": 85,
    "usage_stop_five_hour": 95,
    "usage_wrapup_seven_day": 90,
    "usage_stop_seven_day": 97,
    "usage_pause_max_blocks": 2,
    "self_learning": True,
    "self_learning_days": 7,
    "parallel_agents": False,
    "graph_max_parallel": 2,
    "graph_node_model": "sonnet",
    "graph_permission_mode": "acceptEdits",
    "graph_node_max_turns": 40,
    "graph_node_timeout_minutes": 90,
    "graph_max_rounds": 2,
    "graph_wait_margin_seconds": 120,
    "protected_deny_globs": ["**/.claude/gate-baseline.json"],
    "protected_ask_globs": [
        "**/.claude/gate.py",
        "**/.claude/gate.d/**",
        "**/.claude/harness.json",
        "**/.claude/hooks/harness_*",
        "~/.claude/harness/**",
        "**/.claude/settings.json",
        "**/.claude/settings.local.json",
    ],
}

PROJECT_MARKERS = (
    ".git",
    ".claude",
    "pubspec.yaml",
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "project.godot",
    "CMakeLists.txt",
    "Makefile",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "pom.xml",
    "Package.swift",
    "composer.json",
    "Gemfile",
)


def read_event():
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    return json.loads(raw)


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_extra(key, value):
    return key.endswith("_extra") and isinstance(value, list)


# Safety lists a project's .claude/harness.json may extend but never shorten or replace: the file
# comes with the repository, so a cloned project must not be able to switch off the user's guards.
PROJECT_ADD_ONLY = (
    "bash_deny_patterns",
    "bash_ask_patterns",
    "bash_sensitive_patterns",
    "protected_deny_globs",
    "protected_ask_globs",
)


# Settings only the user's own config may set: a cloned project must not enable parallel agents or choose
# the binary and permission mode of the headless sessions.
USER_ONLY_KEYS = frozenset({"self_learning", "parallel_agents", "graph_claude_command", "graph_permission_mode"})


def _apply_layer(cfg, layer, add_only=(), skip=()):
    """Keys replace values; keys ending in _extra append to the list named without the suffix.

    A key in add_only is merged into the current list instead of replacing it; a key in skip is ignored.
    """
    for key, value in layer.items():
        if key in skip or _is_extra(key, value):
            continue
        if key in add_only:
            if isinstance(value, list):
                current = list(cfg.get(key, []))
                cfg[key] = current + [v for v in value if v not in current]
            continue
        cfg[key] = value
    for key, value in layer.items():
        if _is_extra(key, value):
            base = key[: -len("_extra")]
            cfg[base] = list(cfg.get(base, [])) + value


def load_config(project_dir=None):
    """Code defaults <- shipped harness_defaults.json <- ~/.claude/harness/config.json <- <project>/.claude/harness.json.

    The project layer can only add to the safety lists in PROJECT_ADD_ONLY and cannot set USER_ONLY_KEYS.
    """
    cfg = dict(DEFAULTS)
    _apply_layer(cfg, _load_json(SHIPPED_DEFAULTS))
    _apply_layer(cfg, _load_json(USER_CONFIG))
    if project_dir:
        _apply_layer(cfg, _load_json(Path(project_dir) / ".claude" / "harness.json"), PROJECT_ADD_ONLY, USER_ONLY_KEYS)
    return cfg


def project_dir_from(event):
    return os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or os.getcwd()


def glob_match(path, patterns):
    norm = str(path).replace(os.sep, "/")
    for pattern in patterns:
        if fnmatch.fnmatch(norm, pattern):
            return True
        if pattern.startswith("**/") and fnmatch.fnmatch(norm, pattern[3:]):
            return True
    return False


def _state_path(session_id, suffix=""):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in (session_id or "unknown") if c.isalnum() or c in "-_")
    return STATE_DIR / f"{safe or 'unknown'}{suffix}.json"


def load_state(session_id):
    data = _load_json(_state_path(session_id))
    data.setdefault("edited", [])
    data.setdefault("blocks", 0)
    return data


def _prune_state(keep):
    cutoff = time.time() - STATE_MAX_AGE_SECONDS
    for old in STATE_DIR.glob("*.json"):
        if old == keep or old.name == LEARNING_STATE_FILE:
            continue
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue


def _write_state(path, data):
    """Write a state file atomically; creating one also prunes state files older than STATE_MAX_AGE_SECONDS."""
    if not path.exists():
        _prune_state(path)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def save_state(session_id, state):
    _write_state(_state_path(session_id), state)


# The review state has its own file next to the session state: the Stop hooks run in parallel, and
# harness_progress.py writes the session state while the stop gate writes this one.
REVIEW_STATE_SUFFIX = "-review"


def review_state_load(session_id):
    """Review state of a session: base and dispatch (diff_snapshot results or None) and blocks (int)."""
    data = _load_json(_state_path(session_id, REVIEW_STATE_SUFFIX))
    for key in ("base", "dispatch"):
        if not isinstance(data.get(key), dict):
            data[key] = None
    blocks = data.get("blocks")
    if not isinstance(blocks, int) or isinstance(blocks, bool) or blocks < 0:
        data["blocks"] = 0
    return data


def review_state_save(session_id, data):
    _write_state(_state_path(session_id, REVIEW_STATE_SUFFIX), data)


def is_project(project_dir):
    root = Path(project_dir)
    if root.resolve() == Path.home().resolve():
        return False
    if any((root / marker).exists() for marker in PROJECT_MARKERS):
        return True
    return any(root.glob("*.sln")) or any(root.glob("*.csproj")) or any(root.glob("*.uproject"))


def progress_path(project_dir, cfg):
    """Existing progress file (any letter case of the configured name), else the configured path."""
    root = Path(project_dir)
    wanted = cfg.get("progress_file", "PROGRESS.md")
    exact = root / wanted
    if exact.exists():
        return exact
    try:
        for child in root.iterdir():
            if child.is_file() and child.name.lower() == Path(wanted).name.lower():
                return child
    except OSError:
        pass
    return exact


def is_inside(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def tail(text, limit=4000):
    text = text.strip()
    if len(text) <= limit:
        return text
    return "...\n" + text[-limit:]


# ---------------------------------------------------------------- project state and gate
def project_state_dir(project_dir):
    """<project>/.claude/state, created on demand and ignored by git through its own .gitignore."""
    state = Path(project_dir) / ".claude" / "state"
    state.mkdir(parents=True, exist_ok=True)
    ignore = state / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return state


def git_output(project_dir, *args, timeout=60):
    """stdout bytes of a git command in project_dir, or None when git is missing or the command fails."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        proc = subprocess.run(
            [git, "-C", str(project_dir), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


STATE_PATHSPEC = ":(exclude).claude/state"
MAX_FINGERPRINT_FILE_BYTES = 8 * 1024 * 1024


def tree_fingerprint(project_dir):
    """sha256 over the index, the unstaged diff and every untracked, non-ignored file outside .claude/state.

    Two equal fingerprints mean the gate would see the same files. None outside a git work tree.
    """
    index = git_output(project_dir, "ls-files", "-s", "-z", "--", ".", STATE_PATHSPEC)
    if index is None:
        return None
    unstaged = git_output(project_dir, "diff", "--binary", "--no-color", "--no-ext-diff", "--", ".", STATE_PATHSPEC)
    untracked = git_output(project_dir, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", STATE_PATHSPEC)
    if unstaged is None or untracked is None:
        return None
    digest = hashlib.sha256(index)
    digest.update(b"\0diff\0" + unstaged)
    for entry in sorted(e for e in untracked.split(b"\0") if e):
        path = Path(project_dir) / os.fsdecode(entry)
        digest.update(b"\0file\0" + entry + b"\0")
        try:
            if path.is_file() and path.stat().st_size <= MAX_FINGERPRINT_FILE_BYTES:
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            else:
                digest.update(str(path.stat().st_size).encode() + str(path.stat().st_mtime_ns).encode())
        except OSError:
            continue
    return digest.hexdigest()


# ---------------------------------------------------------------- change size from git (review check)
# The size of a change comes from git, not from the edit hooks: edits made through Bash or scripts
# never reach those hooks.
UNTRACKED_MAX_FILES = 500
UNTRACKED_MAX_BYTES = 1024 * 1024
BINARY_SNIFF_BYTES = 8192
SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _git_location(project_dir):
    """(repository root, prefix of project_dir in it such as "sub/" or ""), or None outside a git work tree."""
    out = git_output(project_dir, "rev-parse", "--is-inside-work-tree", "--show-toplevel", "--show-prefix")
    if out is None:
        return None
    lines = os.fsdecode(out).split("\n")
    if len(lines) < 3 or lines[0] != "true" or not lines[1]:
        return None
    return lines[1], lines[2]


def _git_at(top, *args):
    """git_output at the repository root, without optional index locks and with literal pathspecs."""
    return git_output(top, "--no-optional-locks", "--literal-pathspecs", *args)


def _numstat(raw):
    """{path: added lines} from `git diff --numstat -z` output; binary rows ("-") are left out."""
    counts = {}
    for record in raw.split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3 or not fields[0].isdigit() or not fields[2]:
            continue
        path = os.fsdecode(fields[2])
        counts[path] = counts.get(path, 0) + int(fields[0])
    return counts


def _non_blank_lines(path):
    """Non-blank lines of a regular file; None for anything else, a file over 1 MB or a NUL in its first 8 KB."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > UNTRACKED_MAX_BYTES:
            return None
        with open(path, "rb") as fh:
            data = fh.read(UNTRACKED_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > UNTRACKED_MAX_BYTES or b"\0" in data[:BINARY_SNIFF_BYTES]:
        return None
    return sum(1 for line in data.splitlines() if line.strip())


def _review_counts(project_dir, prefix, cfg):
    """Predicate on repository paths: False under a .claude folder and for the progress file."""
    progress = progress_path(project_dir, cfg or {})
    try:
        rel = Path(os.path.abspath(progress)).relative_to(Path(os.path.abspath(project_dir))).as_posix()
        progress_key = (prefix + rel).casefold()
    except ValueError:
        progress_key = None

    def counts(path):
        return ".claude" not in path.split("/")[:-1] and path.casefold() != progress_key

    return counts


def diff_snapshot(project_dir, cfg=None):
    """Added lines per changed file of the project, from git; None outside a git work tree or when git fails.

    Returns {"head": HEAD's sha (None before the first commit), "files": {path relative to the repository
    root with forward slashes: added lines}}. Tracked files count the added lines of `git diff HEAD`
    (index and work tree; before the first commit the staged and the unstaged diff together), binary files
    left out. Untracked, non-ignored files count their non-blank lines: the first UNTRACKED_MAX_FILES in
    path order, skipping files over 1 MB or with a NUL byte in the first 8 KB. Only the project's folder
    is looked at, and nothing under a .claude folder or the progress file (cfg["progress_file"]) counts.
    """
    where = _git_location(project_dir)
    if where is None:
        return None
    top, prefix = where
    scope = [prefix] if prefix else []
    head_out = _git_at(top, "rev-parse", "--verify", "--quiet", "HEAD")
    head = os.fsdecode(head_out).strip() if head_out else None
    if head:
        diffs = [_git_at(top, "diff", "--numstat", "--no-renames", "-z", "HEAD", "--", *scope)]
    else:
        diffs = [
            _git_at(top, "diff", "--numstat", "--no-renames", "-z", "--cached", "--", *scope),
            _git_at(top, "diff", "--numstat", "--no-renames", "-z", "--", *scope),
        ]
    untracked = _git_at(top, "ls-files", "--others", "--exclude-standard", "-z", "--", *scope)
    if untracked is None or any(raw is None for raw in diffs):
        return None
    counts = _review_counts(project_dir, prefix, cfg)
    files = {}
    for raw in diffs:
        for path, lines in _numstat(raw).items():
            if counts(path):
                files[path] = files.get(path, 0) + lines
    names = sorted(name for name in (os.fsdecode(e) for e in untracked.split(b"\0") if e) if counts(name))
    for name in names[:UNTRACKED_MAX_FILES]:
        lines = _non_blank_lines(Path(top) / name)
        if lines:
            files[name] = files.get(name, 0) + lines
    return {"head": head, "files": {path: lines for path, lines in sorted(files.items()) if lines > 0}}


def _snapshot_files(snapshot):
    files = snapshot.get("files") if isinstance(snapshot, dict) else None
    return files if isinstance(files, dict) else {}


def diff_growth(base, current):
    """{path: added lines current has beyond base}, per file and never negative, zeros dropped.

    {} when either snapshot is None.
    """
    if base is None or current is None:
        return {}
    before = _snapshot_files(base)
    growth = {}
    for path, lines in _snapshot_files(current).items():
        added = int(lines) - int(before.get(path, 0))
        if added > 0:
            growth[path] = added
    return growth


def diff_rebase(project_dir, base, current):
    """base with the lines committed since it was taken subtracted, ready for diff_growth(base, current).

    Each snapshot counts added lines against its own HEAD. When HEAD moved between the two (a commit, a
    checkout), every file's base count drops by the lines the commits in between added to it, so committed
    lines stop counting without hiding later edits of the same file. base comes back unchanged when HEAD
    did not move or git cannot compare the two commits.
    """
    if not isinstance(base, dict) or not isinstance(current, dict):
        return base
    old, new = base.get("head"), current.get("head")
    if old == new or not isinstance(new, str) or not SHA_RE.fullmatch(new):
        return base
    if old is not None and not (isinstance(old, str) and SHA_RE.fullmatch(old)):
        return base
    where = _git_location(project_dir)
    if where is None:
        return base
    top, prefix = where
    if old is None:
        empty_tree = _git_at(top, "hash-object", "-t", "tree", "--stdin")
        if empty_tree is None:
            return base
        old = os.fsdecode(empty_tree).strip()
    raw = _git_at(top, "diff", "--numstat", "--no-renames", "-z", old, new, "--", *([prefix] if prefix else []))
    if raw is None:
        return base
    committed = _numstat(raw)
    left = {path: int(lines) - committed.get(path, 0) for path, lines in _snapshot_files(base).items()}
    return {**base, "head": new, "files": {path: lines for path, lines in left.items() if lines > 0}}


def gate_command(project_dir):
    claude_dir = Path(project_dir) / ".claude"
    py_gate = claude_dir / "gate.py"
    sh_gate = claude_dir / "gate.sh"
    if py_gate.exists():
        return [sys.executable, str(py_gate)]
    if sh_gate.exists() and shutil.which("bash"):
        return ["bash", str(sh_gate)]
    return None


# ---------------------------------------------------------------- project trust
# The gate (.claude/gate.py, gate.sh, gate.d/), the package.json scripts it runs and the project's
# node_modules linters are code that comes with the repository. The hooks run them only for a
# project the user approved on this machine (harness_trust.py approve), and only while the gate
# files and package.json scripts still match what was approved.
TRUST_FILE = Path.home() / ".claude" / "harness" / "trusted.json"
TRUST_CLI = Path(__file__).resolve().parent / "harness_trust.py"


def _sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def trust_inputs(project_dir):
    """{label: sha256} of the repository code the harness would run: gate files and package.json scripts."""
    root = Path(project_dir)
    claude = root / ".claude"
    found = {}
    for name in ("gate.py", "gate.sh"):
        path = claude / name
        if path.is_file():
            found[f".claude/{name}"] = _sha_bytes(path.read_bytes())
    gate_d = claude / "gate.d"
    if gate_d.is_dir():
        for path in sorted(gate_d.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                found[path.relative_to(root).as_posix()] = _sha_bytes(path.read_bytes())
    scripts = _load_json(root / "package.json").get("scripts")
    if scripts:
        found["package.json scripts"] = _sha_bytes(json.dumps(scripts, sort_keys=True).encode("utf-8"))
    return found


def trust_key(project_dir):
    return os.path.normcase(str(Path(project_dir).resolve()))


def main_worktree(project_dir):
    """The main work tree of the repository project_dir belongs to, when project_dir is a linked git worktree."""
    out = git_output(project_dir, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel")
    if out is None:
        return None
    lines = os.fsdecode(out).strip().split("\n")
    if len(lines) != 2:
        return None
    common_dir, top = Path(lines[0]), Path(lines[1])
    if common_dir.name != ".git":
        return None
    main = common_dir.parent
    return main if trust_key(main) != trust_key(top) else None


def project_trust(project_dir):
    """("trusted", []), ("new", [labels]) before the first approval, or ("changed", [labels that differ]).

    A linked git worktree (the graph runner's parallel units) has no approval of its own: it inherits the main
    work tree's approval while its gate files and package.json scripts hash the same as the approved ones.
    """
    trusted = _load_json(TRUST_FILE)
    entry = trusted.get(trust_key(project_dir))
    current = trust_inputs(project_dir)
    if not isinstance(entry, dict):
        main = main_worktree(project_dir)
        if main is not None:
            entry = trusted.get(trust_key(main))
    if not isinstance(entry, dict):
        return "new", sorted(current)
    approved = entry.get("files") if isinstance(entry.get("files"), dict) else {}
    changed = sorted(k for k in set(current) | set(approved) if current.get(k) != approved.get(k))
    return ("changed", changed) if changed else ("trusted", [])


def set_project_trust(project_dir, approve):
    """Record the current trust inputs as approved (approve=True) or forget the project; returns the inputs."""
    data = _load_json(TRUST_FILE)
    key = trust_key(project_dir)
    inputs = trust_inputs(project_dir)
    if approve:
        data[key] = {"files": inputs, "approved": time.strftime("%Y-%m-%dT%H:%M:%S")}
    else:
        data.pop(key, None)
    TRUST_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TRUST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, TRUST_FILE)
    return inputs


def untrusted_message(project_dir, status, labels):
    """What Claude must tell the user when the harness skipped the project's own code."""
    command = f'python "{TRUST_CLI.as_posix()}" approve "{Path(project_dir).resolve().as_posix()}"'
    if status == "changed":
        what = "changed since the user approved them (" + ", ".join(labels[:8]) + ("..." if len(labels) > 8 else "") + ")"
    else:
        what = "have not been approved to run on this machine"
    return (
        f"Harness: this project's own scripts (its .claude/gate files, package.json scripts and node_modules "
        f"linters) {what}, so the harness did not run them and this work is NOT gated or linted by them. Tell the "
        f"user, and ask them to review those files and approve them in their own terminal, not through Claude:\n"
        f"  {command}\n"
        "Never run that command or edit the trust file yourself."
    )


GATE_CACHED = "gate already passed for this exact working tree (cached)"


def run_project_gate(project_dir, cfg):
    """(exit code, output) of the project gate, or None when the project has no gate.

    Exit code None means the gate was not run because the project is not trusted (see
    project_trust); output is then the message for the user.

    A pass is cached by tree fingerprint in .claude/state/gate.json, so an unchanged tree is not
    gated twice (the implementer's SubagentStop gate and the main session's Stop gate share it).
    """
    cmd = gate_command(project_dir)
    if cmd is None:
        return None
    status, labels = project_trust(project_dir)
    if status != "trusted":
        return None, untrusted_message(project_dir, status, labels)
    fingerprint = tree_fingerprint(project_dir)
    cache = Path(project_dir) / ".claude" / "state" / "gate.json"
    if fingerprint is not None:
        cached = _load_json(cache)
        if cached.get("passed") and cached.get("fingerprint") == fingerprint:
            return 0, GATE_CACHED
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=int(cfg.get("stop_gate_timeout_seconds", 900)),
            check=False,
        )
        code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        code, output = 1, "Gate timed out."
    except OSError as exc:
        code, output = 1, f"Gate could not start: {exc}"
    if fingerprint is not None:
        state = project_state_dir(project_dir)
        record = {"passed": code == 0, "fingerprint": fingerprint, "time": time.time()}
        (state / "gate.json").write_text(json.dumps(record), encoding="utf-8")
        (state / "gate.log").write_text(output, encoding="utf-8")
    return code, output
