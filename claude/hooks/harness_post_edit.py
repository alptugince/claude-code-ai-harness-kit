#!/usr/bin/env python3
"""PostToolUse(Edit|Write|MultiEdit): forbidden-marker scan, format, lint.

Exit code 2 sends the findings back to Claude so it fixes them immediately.

Linting is diff-scoped: the pre-edit text is rebuilt from the event, diffed against the file
after formatting, and only linter findings on changed lines are reported (Write, or an edit that
cannot be located any more, counts as a change to the whole file). Findings that the edit causes
on an unchanged line, such as an import that became unused, are intentionally not reported here;
the stop gate's ratchet baseline catches them as new findings.

Non-blank lines added by main-session edits inside the project (not .claude/, not the progress
file) are counted per file in review_pending for the Stop review check; a reviewer subagent
finishing removes the edits it was dispatched to review.

While a contract is active, identical failures on the same file are counted: the loop breaker
asks for the advisor at workflow_advise_at, and the run halts at workflow_max_same_failure.
"""

import difflib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")
glob_match = _common.glob_match
is_inside = _common.is_inside
load_config = _common.load_config
progress_path = _common.progress_path
load_state = _common.load_state
project_dir_from = _common.project_dir_from
read_event = _common.read_event
save_state = _common.save_state
tail = _common.tail
_workflow = importlib.import_module("harness_workflow")

# Total budget for formatters and linters; the hook itself is registered with a 120 s timeout.
TIME_BUDGET_SECONDS = 100
IS_WINDOWS = os.name == "nt"


def added_lines(old, new):
    """(line number in new, line) for lines of new that are not already present in old."""
    remaining = Counter(line.strip() for line in (old or "").splitlines())
    added = []
    for lineno, line in enumerate((new or "").splitlines(), 1):
        key = line.strip()
        if remaining[key] > 0:
            remaining[key] -= 1
            continue
        added.append((lineno, line))
    return added


def original_content(tool_response):
    """Pre-write file content when the Write tool response carries it; None otherwise."""
    if not isinstance(tool_response, dict):
        return None
    for key in ("originalFile", "original_file"):
        value = tool_response.get(key)
        if isinstance(value, str):
            return value
    return None


def new_lines(tool_name, tool_input, tool_response):
    """[(label, line)] for every line this tool call added."""
    if tool_name == "Write":
        added = added_lines(original_content(tool_response) or "", tool_input.get("content", ""))
        return [(f"new text line {n}", line) for n, line in added]
    if tool_name == "Edit":
        added = added_lines(tool_input.get("old_string", ""), tool_input.get("new_string", ""))
        return [(f"new text line {n}", line) for n, line in added]
    if tool_name == "MultiEdit":
        out = []
        for index, edit in enumerate(tool_input.get("edits", []), 1):
            added = added_lines(edit.get("old_string", ""), edit.get("new_string", ""))
            out.extend((f"edit {index}, new text line {n}", line) for n, line in added)
        return out
    return []


def scan_markers(lines, path, cfg):
    if glob_match(path, cfg.get("marker_exempt_globs", [])):
        return []
    hits = []
    for label, line in lines:
        for pattern in cfg.get("forbidden_markers", []):
            if re.search(pattern, line):
                hits.append(f"  {label}: {line.strip()[:160]}")
                break
    return hits


def check_progress_size(path, cfg):
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    limit = int(cfg.get("progress_max_lines", 80))
    if len(lines) <= limit:
        return []
    return [
        (
            f"{path.name} has {len(lines)} lines (limit {limit}). It is injected into every session, so keep it small: "
            "move completed milestones of finished tasks, old decisions and resolved blockers to "
            ".claude/progress/ARCHIVE.md (newest first, one dated line per item) and shorten the remaining entries "
            "to one line each."
        )
    ]


def local_bin(name, start, stop):
    # On Windows the extensionless node_modules/.bin file is a shell script CreateProcess cannot run.
    names = (f"{name}.cmd", name) if IS_WINDOWS else (name,)
    current = Path(start).resolve()
    stop = Path(stop).resolve()
    while True:
        for candidate_name in names:
            candidate = current / "node_modules" / ".bin" / candidate_name
            if candidate.exists():
                return str(candidate)
        if current == stop or current.parent == current:
            return None
        current = current.parent


# ---------------------------------------------------------------- changed lines
def undo_edit(text, old, new, replace_all=False):
    """Text before one Edit, rebuilt from the text after it; None when the new text cannot be located.

    A pure deletion (empty new text) adds no line to the file, so it is left out of the rebuild: the
    text is returned unchanged and the diff shows only lines that other edits or formatters changed.
    """
    if not new:
        return text
    if replace_all:
        return text.replace(new, old) if new in text else None
    count = text.count(new)
    if count == 0:
        return None
    if count == 1:
        return text.replace(new, old, 1)
    # Several occurrences: keep the one whose undo leaves old_string unique, as Edit requires.
    candidates, start = [], 0
    while True:
        index = text.find(new, start)
        if index < 0:
            break
        candidate = text[:index] + old + text[index + len(new) :]
        if old and candidate.count(old) == 1:
            candidates.append(candidate)
        start = index + 1
    return candidates[0] if len(candidates) == 1 else None


def pre_edit_text(tool_name, tool_input, after_edit):
    """The file text before this tool call, or None when it cannot be rebuilt (Write included)."""
    if after_edit is None:
        return None
    if tool_name == "Edit":
        return undo_edit(
            after_edit,
            tool_input.get("old_string", ""),
            tool_input.get("new_string", ""),
            bool(tool_input.get("replace_all")),
        )
    if tool_name == "MultiEdit":
        text = after_edit
        for edit in reversed(tool_input.get("edits", [])):
            text = undo_edit(text, edit.get("old_string", ""), edit.get("new_string", ""), bool(edit.get("replace_all")))
            if text is None:
                return None
        return text
    return None


def changed_lines(tool_name, tool_input, after_edit, final):
    """1-based line numbers of `final` changed by this tool call (and the formatters), or None for the whole file."""
    before = pre_edit_text(tool_name, tool_input, after_edit)
    if before is None or final is None:
        return None
    matcher = difflib.SequenceMatcher(None, before.splitlines(), final.splitlines(), autojunk=False)
    changed = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


# ---------------------------------------------------------------- linter output parsers
# Each parser returns (findings for this file as [(line, text)], number of findings parsed in total),
# or None when the output is not in the expected format.
def same_file(reported, path, cwd):
    candidate = Path(str(reported).strip())
    if not candidate.is_absolute():
        candidate = Path(cwd) / candidate
    try:
        return os.path.normcase(str(candidate.resolve())) == os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return False


def parse_ruff_json(stdout, stderr, path, cwd):
    try:
        items = json.loads(stdout or "[]")
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    mine = []
    for item in items:
        if same_file(item.get("filename", ""), path, cwd):
            row = int((item.get("location") or {}).get("row", 0))
            code = item.get("code")
            mine.append((row, f"{code} {item.get('message', '')}" if code else item.get("message", "")))
    return mine, len(items)


def parse_eslint_json(stdout, stderr, path, cwd):
    try:
        files = json.loads(stdout or "[]")
    except ValueError:
        return None
    if not isinstance(files, list):
        return None
    mine, total = [], 0
    for entry in files:
        messages = entry.get("messages", [])
        total += len(messages)
        if same_file(entry.get("filePath", ""), path, cwd):
            for msg in messages:
                rule = msg.get("ruleId")
                text = msg.get("message", "")
                mine.append((int(msg.get("line") or 0), f"{text} ({rule})" if rule else text))
    return mine, total


def split_machine_line(line):
    """Split a `dart analyze --format=machine` line on unescaped '|' (\\| and \\\\ are escapes)."""
    parts, current, escaped = [], [], False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "|":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def parse_dart_machine(stdout, stderr, path, cwd):
    mine, total = [], 0
    for line in (stdout + "\n" + stderr).splitlines():
        parts = split_machine_line(line.strip())
        if len(parts) < 8 or parts[0] not in ("INFO", "WARNING", "ERROR") or not parts[4].isdigit():
            continue
        total += 1
        if same_file(parts[3], path, cwd):
            mine.append((int(parts[4]), f"{parts[0].lower()}: {'|'.join(parts[7:])} ({parts[2].lower()})"))
    return mine, total


FILE_LINE_RE = re.compile(
    r"^(?:vet:\s+)?(?P<file>(?:[A-Za-z]:)?[^:\n]+?):(?P<line>\d+)(?::\d+)?:\s*(?P<msg>\S.*)$", re.MULTILINE
)


def parse_file_line(stdout, stderr, path, cwd):
    """`file:line[:col]: message` output: go vet, shellcheck -f gcc, gdlint, ktlint, swiftlint."""
    mine, total = [], 0
    for m in FILE_LINE_RE.finditer(stdout + "\n" + stderr):
        total += 1
        if same_file(m.group("file"), path, cwd):
            mine.append((int(m.group("line")), m.group("msg").strip()))
    return mine, total


# ---------------------------------------------------------------- running tools
def resolve_exe(name):
    """Full path of an executable, including Windows .cmd/.bat shims (npm, flutter, dart, ...)."""
    found = shutil.which(name)
    if found:
        return found
    return name if Path(name).exists() else None


def run(cmd, cwd, deadline):
    """(exit code, stdout, stderr); a tool that cannot run counts as exit 0 with a note in stdout."""
    remaining = deadline - time.monotonic()
    if remaining < 1:
        return 0, f"(skipped {cmd[0]}: post-edit time budget of {TIME_BUDGET_SECONDS}s used up)", ""
    exe = resolve_exe(cmd[0])
    if exe is None:
        return 0, f"(skipped {cmd[0]}: not found)", ""
    try:
        proc = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, text=True, timeout=remaining, check=False)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 0, f"(skipped {cmd[0]}: {exc})", ""


def rust_edition(path, project):
    """edition from the nearest Cargo.toml up to the project root ([package] or [workspace.package])."""
    current = Path(path).resolve().parent
    stop = Path(project).resolve()
    while True:
        manifest = current / "Cargo.toml"
        if manifest.is_file():
            try:
                text = manifest.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            match = re.search(r"""^\s*edition\s*=\s*["'](\d{4})["']""", text, re.MULTILINE)
            if match:
                return match.group(1)
        if current == stop or current.parent == current:
            return "2021"
        current = current.parent


def tools_for(path, project):
    """Return (formatters, linters, skipped): formatters as argv lists, linters as (argv, output parser).

    prettier and eslint from the project's node_modules are code that comes with the repository, so
    they run only for a trusted project (harness_trust.py); skipped is True when they were left out.
    """
    ext = path.suffix.lower()
    f = str(path)
    fmt, lint = [], []
    skipped = False
    if ext == ".dart" and shutil.which("dart"):
        fmt.append(["dart", "format", f])
        lint.append((["dart", "analyze", "--format=machine", f], parse_dart_machine))
    elif ext in (".py", ".pyi") and shutil.which("ruff"):
        fmt.append(["ruff", "format", f])
        lint.append((["ruff", "check", "--output-format=json", f], parse_ruff_json))
    elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte", ".css", ".scss", ".json"):
        prettier = local_bin("prettier", path.parent, project)
        eslint = local_bin("eslint", path.parent, project)
        if (prettier or eslint) and _common.project_trust(project)[0] != "trusted":
            prettier = eslint = None
            skipped = True
        if prettier:
            fmt.append([prettier, "--write", f])
        if eslint and ext not in (".css", ".scss", ".json"):
            lint.append(([eslint, "-f", "json", f], parse_eslint_json))
    elif ext == ".rs" and shutil.which("rustfmt"):
        fmt.append(["rustfmt", "--edition", rust_edition(path, project), f])
    elif ext == ".go" and shutil.which("gofmt"):
        fmt.append(["gofmt", "-w", f])
        if shutil.which("go"):
            lint.append((["go", "vet", str(path.parent)], parse_file_line))
    elif ext in (".sh", ".bash") and shutil.which("shellcheck"):
        lint.append((["shellcheck", "-f", "gcc", f], parse_file_line))
    elif ext == ".gd":
        if shutil.which("gdformat"):
            fmt.append(["gdformat", f])
        if shutil.which("gdlint"):
            lint.append((["gdlint", f], parse_file_line))
    elif ext == ".lua" and shutil.which("stylua"):
        fmt.append(["stylua", f])
    elif ext in (".kt", ".kts") and shutil.which("ktlint"):
        lint.append((["ktlint", f], parse_file_line))
    elif ext == ".swift" and shutil.which("swiftlint"):
        lint.append((["swiftlint", "lint", "--path", f], parse_file_line))
    elif ext in (".c", ".cc", ".cpp", ".h", ".hpp") and shutil.which("clang-format"):
        fmt.append(["clang-format", "-i", f])
    return fmt, lint, skipped


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def lint_problem(cmd, code, stdout, stderr, parser, path, cwd, changed):
    """Problem text for findings on changed lines (changed=None: whole file), or None."""
    label = " ".join([os.path.basename(cmd[0]), *cmd[1:]])
    parsed = parser(stdout, stderr, path, cwd) if parser else None
    if parsed is None or (parsed[1] == 0 and code != 0):
        return f"`{label}` failed:\n{tail(stdout + stderr, 3000)}" if code != 0 else None
    mine = parsed[0]
    reported = sorted(f for f in mine if changed is None or f[0] in changed)
    if not reported:
        return None
    lines = [f"  line {line}: {text}" for line, text in reported]
    ignored = len(mine) - len(reported)
    if ignored:
        lines.append(f"({ignored} pre-existing findings elsewhere in this file were ignored)")
    scope = "this file" if changed is None else "the lines this edit changed"
    return f"`{label}` reported problems on {scope}:\n" + "\n".join(lines)


def main():
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    event = read_event()
    tool_name = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not file_path:
        return 0
    project = project_dir_from(event)
    cfg = load_config(project)
    path = Path(file_path)
    if not path.is_absolute():
        path = Path(project) / path

    problems = []
    added = new_lines(tool_name, tool_input, event.get("tool_response"))
    state = load_state(event.get("session_id"))
    if str(path) not in state["edited"]:
        state["edited"].append(str(path))
    since = state.setdefault("since_progress", [])
    progress = progress_path(project, cfg)
    if cfg.get("progress_enabled", True) and path.resolve() == progress.resolve():
        state["since_progress"] = []
        state["progress_blocks"] = 0
        state["progress_written_at"] = time.time()
        state.pop("first_edit_at", None)
        problems.extend(check_progress_size(path, cfg))
    elif is_inside(path, project) and not is_inside(path, Path(project) / ".claude"):
        state.setdefault("first_edit_at", time.time())
        state["project_edited"] = True
        if str(path) not in since:
            since.append(str(path))
        counted = sum(1 for _label, line in added if line.strip())
        if not event.get("agent_id") and counted:
            # Non-blank lines the main session added since the last reviewer run; the Stop review check reads it.
            key = os.path.normcase(str(path.resolve()))
            pending = state.setdefault("review_pending", {})
            pending[key] = int(pending.get(key, 0)) + counted
    save_state(event.get("session_id"), state)

    markers = scan_markers(added, path, cfg)
    if markers:
        problems.append(
            "Forbidden marker (TODO/FIXME/placeholder/mock/workaround) in "
            f"{path}. Replace it with the real implementation:\n" + "\n".join(markers)
        )

    if path.exists():
        after_edit = read_text(path)
        formatters, linters, skipped = tools_for(path, project)
        if skipped and not state.get("untrusted_tools"):
            state["untrusted_tools"] = True  # the Stop gate tells Claude once per session
            save_state(event.get("session_id"), state)
        if cfg.get("run_formatters", True):
            for cmd in formatters:
                run(cmd, project, deadline)
        if cfg.get("run_linters", True) and linters:
            changed = changed_lines(tool_name, tool_input, after_edit, read_text(path))
            for cmd, parser in linters:
                code, stdout, stderr = run(cmd, project, deadline)
                problem = lint_problem(cmd, code, stdout, stderr, parser, path, project, changed)
                if problem:
                    problems.append(problem)

    in_contract = _workflow.contract_active(project)
    if not problems:
        if in_contract:
            _workflow.clear_failures(_workflow.Paths(project), prefix=f"edit:{path}:")
        return 0
    text = "\n\n".join(problems)
    feedback = ""
    if in_contract:
        feedback, halted = _workflow.failure_in_contract(project, cfg, f"edit:{path}", text, event.get("agent_id"))
        if halted:
            print(
                json.dumps(
                    {
                        "continue": False,
                        "stopReason": f"Harness halted: identical post-edit failure on {path}. "
                        "See .claude/state/halted.md and re-plan.",
                    }
                )
            )
            return 0
    sys.stderr.write("Harness post-edit check:\n" + text + feedback + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
