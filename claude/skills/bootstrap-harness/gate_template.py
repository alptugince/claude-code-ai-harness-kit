#!/usr/bin/env python3
"""Project gate run by the harness Stop hook (and usable in CI: `python .claude/gate.py`).

Detects the stack in the project root and runs fast, deterministic checks. Every check reports
findings with a stable identity "<check> | <path> | <key>" (no line numbers, so identities survive
edits and reformatting), and the gate compares them with the committed ratchet baseline
.claude/gate-baseline.json. The key is the tool's rule code plus message where the tool has one;
for the Flutter hardcoded checks it is the matched color token with whitespace removed (e.g.
`Colors.red`, `Color(0xFF112233)`, `Color.fromARGB(`) or the Text string literal's content, so
`dart format` re-wrapping a line does not change it. Baselines written by version 1 (whole-line
Flutter keys) are converted in memory; --update-baseline writes version 2.

  python .claude/gate.py
      Normal run (Stop hook, CI). Fails only when a finding is new or more frequent than in the
      baseline, and prints only those findings. Never writes the baseline.
  python .claude/gate.py --update-baseline
      Shrinks the baseline to the current state. Never adds entries.
  python .claude/gate.py --update-baseline --allow-growth
      Records the full current state: the first baseline, or debt the user deliberately accepts.

In a git repository with commits, the gate tolerates a finding only as far as the baseline
committed at HEAD also lists it: an uncommitted baseline, or uncommitted growth, counts for nothing
until a person reviews and commits it, so an agent cannot quietly widen it. A shrink takes effect
at once.

Checks whose name matches a "gate_never_baseline" glob (default ["security:*"]) are never written
to the baseline and fail on every finding. The built-in "security: secrets" check scans text files
for private keys and well-known API token formats. Escape hatch for a deliberate test value: put
the marker  harness: allow-secret  in a comment on the same line. In a git work tree it scans the
files git lists (tracked, plus untracked files that are not ignored), so local gitignored files
such as .env are not flagged; outside git it walks the folder and skips .env / .env.* files
(except .env.example, .env.sample and .env.template).

Project-specific checks live in .claude/gate.d/ (*.py run with Python, *.sh with bash). Each must
exit non-zero on failure and print one line per problem in the form
  FINDING: <file> | <message>
A failing script that prints no FINDING line counts as one "command failed" finding. Scripts named
security_*.py / security_*.sh run as check "security:<script name>" and are never baselined.

Quality checks for every stack: "quality: no mock files outside tests" flags source files named
mock/fake/stub/dummy outside test, fixture and story folders. Flutter adds .arb key and placeholder
parity, hardcoded colors and Text strings, the 16 KB build config (AGP 8.5.1+, NDK r28+) and the
16 KB alignment of native libraries in built APK/AABs.

Settings come from .claude/harness.json:
  {"run_tests": false,
   "gate_never_baseline": ["security:*"],
   "mock_files_check": true,
   "flutter_checks": {"analyze": true, "arb": true, "colors": true, "strings": true, "page_size": true,
                      "android_config": true}}
"""

import argparse
import datetime
import fnmatch
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_DIR = ROOT / ".claude"
BASELINE = CLAUDE_DIR / "gate-baseline.json"
BASELINE_LABEL = ".claude/gate-baseline.json"
SKIP_DIRS = {".git", "build", ".dart_tool", "node_modules", ".venv", "venv", "target", "dist", ".next", "Pods"}
MAX_SCAN_BYTES = 1024 * 1024
MAX_OPAQUE_LINES = 5000
results = []


def settings():
    try:
        data = json.loads((CLAUDE_DIR / "harness.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


CFG = settings()
RUN_TESTS = bool(CFG.get("run_tests", False))
NEVER_BASELINE = CFG.get("gate_never_baseline", ["security:*"])
if not isinstance(NEVER_BASELINE, list):
    NEVER_BASELINE = ["security:*"]


# ---------------------------------------------------------------- findings
def rel(path):
    """Path relative to ROOT with forward slashes; '-' when there is no path."""
    if path is None or not str(path).strip():
        return "-"
    text = str(path).strip()
    candidate = Path(text)
    if not candidate.is_absolute():
        text = text.replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        return text
    for base in (candidate, candidate.resolve()):
        try:
            return base.relative_to(ROOT).as_posix()
        except ValueError:
            continue
    return candidate.as_posix()


def norm(text):
    return " ".join(str(text).split())


def finding(check, path, key, display):
    """(identity, display): identity has no line numbers; display is what a person reads."""
    return f"{check} | {rel(path)} | {norm(key)}", display.rstrip()


def record(name, ok, detail="", findings=None):
    """Store a check result. A failed check without findings becomes one 'command failed' finding."""
    detail = detail.strip()
    findings = list(findings or [])
    if not ok and not findings:
        findings = [(f"{name} | - | command failed", "command failed" + (f"\n{detail}" if detail else ""))]
    results.append({"name": name, "ok": ok and not findings, "detail": detail, "findings": findings})


ROOT_VARIANTS = sorted({str(ROOT), ROOT.as_posix()}, key=len, reverse=True)
LINE_COL_RE = re.compile(r":\d+(?::\d+)?(?=\D|$)|\(\d+(?:,\s*\d+)?\)")
PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z]:)?[\w.@+~-]*(?:[/\\][\w.@+~-]+)+|[\w@+~-][\w.@+~-]*\.[A-Za-z][A-Za-z0-9]{0,9}"
)


def path_in_line(line):
    """A path inside ROOT mentioned on the line (absolute or relative to ROOT), else None."""
    for variant in ROOT_VARIANTS:
        index = line.find(variant)
        if index >= 0:
            tail = re.match(r"[^:()\s\"',]*", line[index + len(variant) :])
            return variant + tail.group(0)
    for match in PATH_TOKEN_RE.finditer(line):
        token = match.group(0).rstrip(".")
        try:
            target = (ROOT / token).resolve()
            target.relative_to(ROOT)
        except (OSError, ValueError):
            continue
        if target.exists():
            return token
    return None


def opaque_findings(name, output):
    """Fallback for tools without machine-readable output: one finding per line naming a file in ROOT."""
    out = []
    for line in output.splitlines()[:MAX_OPAQUE_LINES]:
        path = path_in_line(line)
        if path is None:
            continue
        message = line
        for variant in ROOT_VARIANTS:
            message = message.replace(variant, "")
        message = LINE_COL_RE.sub("", message).lstrip("/\\ ")
        out.append(finding(name, path, message, line.strip()))
    return out


# ---------------------------------------------------------------- parsers
def parse_ruff_json(name, stdout, stderr):
    try:
        items = json.loads(stdout or "[]")
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        path, code, message = item.get("filename"), item.get("code"), item.get("message", "")
        row = (item.get("location") or {}).get("row", "?")
        key = f"{code} {message}" if code else message
        out.append(finding(name, path, key, f"{rel(path)}:{row}: {key}"))
    return out


def parse_eslint_json(name, stdout, stderr):
    try:
        files = json.loads(stdout or "[]")
    except ValueError:
        return None
    if not isinstance(files, list):
        return None
    out = []
    for entry in files:
        path = entry.get("filePath")
        for msg in entry.get("messages", []):
            rule, text = msg.get("ruleId"), msg.get("message", "")
            key = f"{rule} {text}" if rule else text
            out.append(finding(name, path, key, f"{rel(path)}:{msg.get('line', '?')}: {key}"))
    return out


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


def parse_dart_machine(name, stdout, stderr):
    out = []
    for line in (stdout + "\n" + stderr).splitlines():
        parts = split_machine_line(line.strip())
        if len(parts) < 8 or parts[0] not in ("INFO", "WARNING", "ERROR"):
            continue
        severity, _kind, code, path, row, col = parts[:6]
        message = "|".join(parts[7:])
        out.append(
            finding(name, path, f"{code.lower()} {message}", f"{rel(path)}:{row}:{col}: {severity.lower()} {message} ({code.lower()})")
        )
    return out


def parse_cargo_json(name, stdout, stderr):
    """Compiler messages with a primary span; identical ones from several targets (--all-targets) count once."""
    out, seen = [], set()
    for line in stdout.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("reason") != "compiler-message":
            continue
        message = data.get("message") or {}
        if message.get("level") not in ("error", "warning"):
            continue
        spans = [s for s in message.get("spans", []) if s.get("is_primary")]
        if not spans:
            continue
        code = (message.get("code") or {}).get("code") or ""
        path, text = spans[0].get("file_name"), message.get("message", "")
        key = f"{code} {text}".strip()
        where = (path, spans[0].get("line_start"), spans[0].get("column_start"), key)
        if where in seen:
            continue
        seen.add(where)
        out.append(finding(name, path, key, f"{rel(path)}:{spans[0].get('line_start', '?')}: {message['level']}: {key}"))
    return out


POSN_RE = re.compile(r"^(?P<file>.*?):(?P<line>\d+)(?::\d+)?$")


def parse_go_vet_json(name, stdout, stderr):
    text = "\n".join(line for line in (stderr + "\n" + stdout).splitlines() if not line.startswith("#"))
    decoder, index, out = json.JSONDecoder(), 0, []
    while True:
        start = text.find("{", index)
        if start < 0:
            return out
        try:
            obj, index = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        for analyzers in obj.values() if isinstance(obj, dict) else []:
            if not isinstance(analyzers, dict):
                continue
            for analyzer, diagnostics in analyzers.items():
                for diag in diagnostics if isinstance(diagnostics, list) else []:
                    posn = POSN_RE.match(str(diag.get("posn", "")))
                    path, row = (posn.group("file"), posn.group("line")) if posn else (None, "?")
                    key = f"{analyzer}: {diag.get('message', '')}"
                    out.append(finding(name, path, key, f"{rel(path)}:{row}: {key}"))


MYPY_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\n]+):(?P<line>\d+)(?::\d+)?: (?P<sev>error|warning): (?P<msg>.*?)"
    r"(?:\s+\[(?P<code>[\w-]+)\])?\s*$",
    re.MULTILINE,
)


def parse_mypy(name, stdout, stderr):
    out = []
    for m in MYPY_RE.finditer(stdout + "\n" + stderr):
        key = f"[{m.group('code')}] {m.group('msg')}" if m.group("code") else m.group("msg")
        out.append(finding(name, m.group("file"), key, f"{rel(m.group('file'))}:{m.group('line')}: {key}"))
    return out


GDLINT_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\n]+):(?P<line>\d+): Error: (?P<msg>.*?)(?: \((?P<rule>[\w-]+)\))?\s*$", re.MULTILINE
)


def parse_gdlint(name, stdout, stderr):
    out = []
    for m in GDLINT_RE.finditer(stdout + "\n" + stderr):
        key = f"{m.group('rule')}: {m.group('msg')}" if m.group("rule") else m.group("msg")
        out.append(finding(name, m.group("file"), key, f"{rel(m.group('file'))}:{m.group('line')}: {key}"))
    return out


FINDING_RE = re.compile(r"^FINDING:\s*(?P<file>[^|]*?)\s*\|\s*(?P<msg>.*?)\s*$", re.MULTILINE)


def parse_finding_lines(name, stdout, stderr):
    out = []
    for m in FINDING_RE.finditer(stdout + "\n" + stderr):
        path = m.group("file") or None
        out.append(finding(name, path, m.group("msg"), f"{rel(path)}: {m.group('msg')}"))
    return out


# ---------------------------------------------------------------- running tools
def resolve_exe(name):
    """Full path of an executable, including Windows .cmd/.bat shims (npm, flutter, dart, pnpm, yarn, bun)."""
    found = shutil.which(name)
    if found:
        return found
    return name if Path(name).exists() else None


def run(name, cmd, cwd=ROOT, timeout=600, parser=None):
    """Run a tool; findings come from its parser, else from the opaque fallback when it failed."""
    exe = resolve_exe(cmd[0])
    if exe is None:
        record(name, True, f"skipped: {cmd[0]} not installed")
        return
    try:
        proc = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        record(name, False, findings=[(f"{name} | - | timed out", f"timed out after {timeout}s")])
        return
    except OSError as exc:
        record(name, False, f"could not start {cmd[0]}: {exc}")
        return
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    output = stdout + stderr
    findings = parser(name, stdout, stderr) if parser else None
    if not findings and proc.returncode != 0:
        findings = opaque_findings(name, output)
    record(name, proc.returncode == 0 and not findings, output[-4000:] if proc.returncode else "", findings)


def iter_files(base, suffix):
    for path in base.rglob(f"*{suffix}"):
        if not any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            yield path


# ---------------------------------------------------------------- security
SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS access key id", re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")),
    ("GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}")),
    ("GitLab token", re.compile(r"glpat-[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("Stripe live key", re.compile(r"(?:sk|rk)_live_[0-9a-zA-Z]{24,}")),
    ("Anthropic API key", re.compile(r"sk-ant-(?:api|admin)\d{2}-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}")),
    ("npm token", re.compile(r"npm_[A-Za-z0-9]{36}")),
]
ANY_SECRET = re.compile("|".join(f"(?:{rx.pattern})" for _, rx in SECRET_PATTERNS))
ALLOW_SECRET = "harness: allow-secret"


ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def is_local_env_file(filename):
    return (filename == ".env" or filename.startswith(".env.")) and filename not in ENV_TEMPLATES


def git_listed_files():
    """Tracked plus untracked-but-not-ignored files under ROOT, or None when git cannot tell."""
    git = resolve_exe("git")
    if git is None:
        return None
    try:
        proc = subprocess.run(
            [git, "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    files = set()
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        relative = Path(os.fsdecode(entry))
        if not any(part in SKIP_DIRS for part in relative.parts[:-1]):
            files.add(ROOT / relative)
    return sorted(files)


def walked_files():
    """Fallback without git: every file outside SKIP_DIRS, minus local .env files."""
    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        files.extend(Path(dirpath) / f for f in sorted(filenames) if not is_local_env_file(f))
    return files


_PROJECT_FILES = []


def project_files():
    """(files, from_git): the git-listed files, or the walked fallback; computed once per run."""
    if not _PROJECT_FILES:
        files = git_listed_files()
        _PROJECT_FILES.append((files, True) if files is not None else (walked_files(), False))
    return _PROJECT_FILES[0]


def check_secrets():
    name = "security: secrets"
    files, from_git = project_files()
    if not from_git:
        print("[WARN] security: secrets: not a git repository; ignored files could not be excluded")
    found = []
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SCAN_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="ignore")
        if not ANY_SECRET.search(text):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if ALLOW_SECRET in line:
                continue
            for kind, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    found.append(finding(name, path, kind, f"{rel(path)}:{lineno}: {kind} (value not shown)"))
    record(name, not found, findings=found)


# ---------------------------------------------------------------- quality
SOURCE_SUFFIXES = {".dart", ".kt", ".kts", ".java", ".swift", ".m", ".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".rs", ".cs"}
MOCK_NAME_RE = re.compile(r"(^|[_.-])(mock|mocks|fake|fakes|stub|stubs|dummy)([_.-]|$)", re.IGNORECASE)
TEST_PATH_RE = re.compile(
    r"(^|/)(test|tests|__tests__|__mocks__|spec|integration_test|testing|testdata|fixtures|__fixtures__|mocks|stories)(/|$)"
    r"|(_test|\.test|\.spec|_spec|\.stories)\.[A-Za-z]+$|(^|/)test_[^/]*\.py$",
    re.IGNORECASE,
)


def check_mock_files():
    """Source files named mock/fake/stub/dummy outside test folders: test doubles must not ship."""
    name = "quality: no mock files outside tests"
    found = []
    for path in project_files()[0]:
        relative = rel(path)
        if path.suffix.lower() not in SOURCE_SUFFIXES or TEST_PATH_RE.search(relative):
            continue
        if MOCK_NAME_RE.search(path.stem) and path.is_file():
            text = "test double outside test folders"
            found.append(finding(name, path, text, f"{relative}: {text}"))
    record(name, not found, findings=found)


# ---------------------------------------------------------------- Flutter / Dart
def flutter_arb_parity():
    name = "flutter: .arb parity"
    arb_dir = ROOT / "lib" / "l10n"
    template = None
    l10n_yaml = ROOT / "l10n.yaml"
    if l10n_yaml.exists():
        text = l10n_yaml.read_text(encoding="utf-8")
        m = re.search(r"^arb-dir:\s*['\"]?([^'\"\n]+)", text, re.MULTILINE)
        if m:
            arb_dir = ROOT / m.group(1).strip()
        m = re.search(r"^template-arb-file:\s*['\"]?([^'\"\n]+)", text, re.MULTILINE)
        if m:
            template = m.group(1).strip()
    files = sorted(arb_dir.glob("*.arb")) if arb_dir.is_dir() else []
    if not files:
        message = "no .arb files; user-facing strings must be localized"
        record(name, False, findings=[finding(name, arb_dir, message, f"{rel(arb_dir)}: {message}")])
        return

    found = []
    contents = {}
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("top level is not a JSON object")
            contents[f] = data
        except (OSError, ValueError) as exc:
            found.append(finding(name, f, "invalid JSON", f"{rel(f)}: invalid JSON ({exc})"))
    parsed = {f: {k for k in data if not k.startswith("@")} for f, data in contents.items()}
    base_file = next((f for f in files if f.name == template and f in parsed), next(iter(parsed), None))
    if base_file is not None:
        base = parsed[base_file]
        for f, keys in parsed.items():
            for key in sorted(base - keys):
                found.append(finding(name, f, f"missing key {key}", f"{rel(f)}: missing key {key}"))
            for key in sorted(keys - base):
                text = f"key {key} absent from {base_file.name}"
                found.append(finding(name, f, text, f"{rel(f)}: {text}"))
        found.extend(arb_placeholder_findings(name, base_file, contents))
    record(name, not found, findings=found)


ARB_PLACEHOLDER_RE = re.compile(r"\{(\w+)\s*[,}]")


def arb_placeholders(value):
    return set(ARB_PLACEHOLDER_RE.findall(value)) if isinstance(value, str) else set()


def arb_placeholder_findings(name, base_file, contents):
    """Template keys with placeholders need @key.placeholders; every locale uses the same placeholders."""
    found = []
    template = contents[base_file]
    for key in sorted(k for k in template if not k.startswith("@")):
        wanted = arb_placeholders(template[key])
        if not wanted:
            continue
        meta = template.get(f"@{key}")
        if not isinstance(meta, dict) or not isinstance(meta.get("placeholders"), dict):
            text = f"{key} uses placeholders but has no @{key}.placeholders"
            found.append(finding(name, base_file, text, f"{rel(base_file)}: {text}"))
        for f, data in contents.items():
            if f == base_file or key not in data:
                continue
            got = arb_placeholders(data[key])
            if got != wanted:
                text = f"{key} placeholders {sorted(got)} differ from {base_file.name} {sorted(wanted)}"
                found.append(finding(name, f, text, f"{rel(f)}: {text}"))
    return found


def dart_sources():
    lib = ROOT / "lib"
    if not lib.is_dir():
        return []
    out = []
    for p in iter_files(lib, ".dart"):
        name = p.name
        if (
            name.endswith((".g.dart", ".freezed.dart", ".gr.dart", ".mocks.dart"))
            or "l10n" in p.parts
            or "generated" in p.parts
        ):
            continue
        out.append(p)
    return out


COLOR_RE = re.compile(
    r"\bColors\.(?!transparent\b)[a-zA-Z]+|\bColor\(\s*0x[0-9A-Fa-f]{6,8}\s*\)|\bColor\.from(ARGB|RGBO)\("
)
TEXT_RE = re.compile(r"\bText\(\s*(['\"])(?!\$\{?\w+\}?\1)(?=[^'\"]*[A-Za-z])")
TEXT_LITERAL_RE = re.compile(r"""\bText\(\s*(['"])((?:\\.|(?!\1).)*)\1""")
COLORS_LABEL = "flutter: no hardcoded colors outside theme files"
TEXT_LABEL = "flutter: no hardcoded Text strings"


def hardcoded_keys(kind, line):
    """Identity keys for one line: each color token (whitespace removed), or each Text literal's content."""
    if kind == "colors":
        return [re.sub(r"\s+", "", m.group(0)) for m in COLOR_RE.finditer(line)]
    keys = []
    for m in TEXT_RE.finditer(line):
        literal = TEXT_LITERAL_RE.match(line, m.start())
        keys.append(literal.group(2) if literal else line.strip())
    return keys


def flutter_hardcoded(kind):
    label = COLORS_LABEL if kind == "colors" else TEXT_LABEL
    found = []
    for p in dart_sources():
        lowered = rel(p).lower()
        if kind == "colors" and ("theme" in lowered or "color" in p.stem.lower()):
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            for key in hardcoded_keys(kind, line):
                found.append(finding(label, p, key, f"{rel(p)}:{n}: {stripped[:140]}"))
    record(label, not found, findings=found)


def elf_load_aligns(data):
    if data[:4] != b"\x7fELF":
        return None
    is64 = data[4] == 2
    endian = "<" if data[5] == 1 else ">"
    if is64:
        phoff = struct.unpack_from(endian + "Q", data, 0x20)[0]
        phentsize, phnum = struct.unpack_from(endian + "HH", data, 0x36)
    else:
        phoff = struct.unpack_from(endian + "I", data, 0x1C)[0]
        phentsize, phnum = struct.unpack_from(endian + "HH", data, 0x2A)
    aligns = []
    for i in range(phnum):
        off = phoff + i * phentsize
        p_type = struct.unpack_from(endian + "I", data, off)[0]
        if p_type != 1:
            continue
        if is64:
            p_align = struct.unpack_from(endian + "Q", data, off + 48)[0]
        else:
            p_align = struct.unpack_from(endian + "I", data, off + 28)[0]
        aligns.append(p_align)
    return aligns


def flutter_page_size():
    name = "flutter: 16 KB page size"
    out_dirs = [ROOT / "build" / "app" / "outputs"]
    packages = [p for d in out_dirs if d.is_dir() for p in d.rglob("*") if p.suffix in (".apk", ".aab")]
    if not packages:
        record(name, True, "skipped: no built APK/AAB under build/app/outputs (run a release build to verify)")
        return
    found = []
    for pkg in packages:
        with zipfile.ZipFile(pkg) as zf, open(pkg, "rb") as raw:
            for info in zf.infolist():
                entry = info.filename
                if not entry.endswith(".so") or not re.search(r"lib/(arm64-v8a|x86_64)/", entry):
                    continue
                aligns = elf_load_aligns(zf.read(info))
                if aligns is None:
                    text = f"{entry}: not an ELF file"
                    found.append(finding(name, pkg, text, f"{rel(pkg)}: {text}"))
                elif any(a < 16384 for a in aligns):
                    text = f"{entry}: LOAD segment alignment {min(aligns)} < 16384"
                    found.append(finding(name, pkg, text, f"{rel(pkg)}: {text}"))
                if pkg.suffix == ".apk" and info.compress_type == zipfile.ZIP_STORED:
                    raw.seek(info.header_offset)
                    header = raw.read(30)
                    name_len, extra_len = struct.unpack_from("<HH", header, 26)
                    data_offset = info.header_offset + 30 + name_len + extra_len
                    if data_offset % 16384:
                        text = f"{entry}: zip entry not 16 KB aligned"
                        found.append(finding(name, pkg, text, f"{rel(pkg)}: {text} (offset {data_offset})"))
    record(name, not found, findings=found)


AGP_MIN_16K = (8, 5, 1)
NDK_MIN_16K = 28
AGP_SOURCES = (
    ("android/settings.gradle", r"""com\.android\.application["']?\)?\s+version\s+["']([\d.]+)"""),
    ("android/settings.gradle.kts", r"""com\.android\.application["']?\)?\s+version\s+["']([\d.]+)"""),
    ("android/build.gradle", r"""com\.android\.tools\.build:gradle:([\d.]+)"""),
    ("android/build.gradle.kts", r"""com\.android\.tools\.build:gradle:([\d.]+)"""),
    ("android/gradle/libs.versions.toml", r"""^\s*(?:agp|androidGradlePlugin|android-gradle-plugin)\s*=\s*["']([\d.]+)"""),
)


def version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def flutter_android_config():
    """16 KB page size needs AGP 8.5.1+ (zip alignment) and, when ndkVersion is pinned, NDK r28+."""
    name = "flutter: 16 KB build config"
    if not (ROOT / "android").is_dir():
        record(name, True, "skipped: no android/ folder")
        return
    found = []
    agp = None
    for relative, pattern in AGP_SOURCES:
        path = ROOT / relative
        if path.is_file():
            m = re.search(pattern, path.read_text(encoding="utf-8", errors="ignore"), re.MULTILINE)
            if m:
                agp = (path, m.group(1))
                break
    if agp is None:
        text = "Android Gradle Plugin version not found (settings.gradle(.kts), build.gradle(.kts), libs.versions.toml)"
        found.append(finding(name, ROOT / "android", "AGP version not found", f"android: {text}"))
    elif version_tuple(agp[1]) < AGP_MIN_16K:
        text = f"AGP {agp[1]} < 8.5.1: uncompressed native libraries are not 16 KB zip-aligned"
        found.append(finding(name, agp[0], text, f"{rel(agp[0])}: {text}"))
    for gradle in ("android/app/build.gradle", "android/app/build.gradle.kts"):
        path = ROOT / gradle
        if not path.is_file():
            continue
        m = re.search(r"""ndkVersion\s*=?\s*["']([\d.]+)["']""", path.read_text(encoding="utf-8", errors="ignore"))
        if m and version_tuple(m.group(1))[0] < NDK_MIN_16K:
            text = f"ndkVersion {m.group(1)} < r{NDK_MIN_16K}: native code built here is not 16 KB aligned"
            found.append(finding(name, path, text, f"{rel(path)}: {text}"))
    record(name, not found, findings=found)


def check_flutter():
    fc = {"analyze": True, "arb": True, "colors": True, "strings": True, "page_size": True, "android_config": True}
    fc.update(CFG.get("flutter_checks", {}))
    is_flutter = "flutter:" in (ROOT / "pubspec.yaml").read_text(encoding="utf-8")
    if fc["analyze"]:
        # `dart analyze` ships with Flutter and has a machine-readable format; the check keeps its usual name.
        run(
            "flutter analyze" if is_flutter else "dart analyze",
            ["dart", "analyze", "--format=machine"],
            parser=parse_dart_machine,
        )
    if is_flutter:
        if fc["arb"]:
            flutter_arb_parity()
        if fc["colors"]:
            flutter_hardcoded("colors")
        if fc["strings"]:
            flutter_hardcoded("strings")
        if fc["page_size"]:
            flutter_page_size()
        if fc["android_config"]:
            flutter_android_config()
    if RUN_TESTS and (ROOT / "test").is_dir():
        run(
            "flutter test" if is_flutter else "dart test",
            ["flutter", "test"] if is_flutter else ["dart", "test"],
            timeout=1800,
        )


# ---------------------------------------------------------------- Node
def check_node():
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    scripts = pkg.get("scripts", {})
    if (ROOT / "pnpm-lock.yaml").exists():
        runner = ["pnpm", "run"]
    elif (ROOT / "yarn.lock").exists():
        runner = ["yarn", "run"]
    elif (ROOT / "bun.lockb").exists() or (ROOT / "bun.lock").exists():
        runner = ["bun", "run"]
    else:
        runner = ["npm", "run", "--silent"]
    ran = False
    for script in ("lint", "typecheck", "type-check", "check"):
        if script in scripts:
            run(f"{runner[0]} {script}", runner + [script])
            ran = True
    if not ran and (ROOT / "tsconfig.json").exists():
        tsc = ROOT / "node_modules" / ".bin" / "tsc"
        if tsc.exists():
            run("tsc --noEmit", [str(tsc), "--noEmit"])
    if RUN_TESTS and "test" in scripts:
        run(f"{runner[0]} test", runner + ["test"], timeout=1800)


# ---------------------------------------------------------------- Python
def check_python():
    run(
        "ruff check",
        ["ruff", "check", ".", "--extend-exclude", ".claude", "--output-format=json"],
        parser=parse_ruff_json,
    )
    pyproject = ROOT / "pyproject.toml"
    wants_mypy = (ROOT / "mypy.ini").exists() or (
        pyproject.exists() and "[tool.mypy]" in pyproject.read_text(encoding="utf-8")
    )
    if wants_mypy:
        run("mypy", ["mypy", "."], parser=parse_mypy)
    if RUN_TESTS and any((ROOT / d).is_dir() for d in ("tests", "test")):
        run("pytest", ["pytest", "-q"], timeout=1800)


# ---------------------------------------------------------------- Rust / Go / .NET / Godot
def check_rust():
    cargo = resolve_exe("cargo")
    has_clippy = False
    if cargo:
        try:
            probe = subprocess.run([cargo, "clippy", "--version"], capture_output=True, timeout=60, check=False)
            has_clippy = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            has_clippy = False
    if has_clippy:
        run(
            "cargo clippy",
            ["cargo", "clippy", "--all-targets", "--quiet", "--message-format=json", "--", "-D", "warnings"],
            timeout=1800,
            parser=parse_cargo_json,
        )
    else:
        run(
            "cargo check",
            ["cargo", "check", "--all-targets", "--quiet", "--message-format=json"],
            timeout=1800,
            parser=parse_cargo_json,
        )
    if RUN_TESTS:
        run("cargo test", ["cargo", "test", "--quiet"], timeout=1800)


def check_go():
    run("go vet", ["go", "vet", "-json", "./..."], parser=parse_go_vet_json)
    if RUN_TESTS:
        run("go test", ["go", "test", "./..."], timeout=1800)


def check_dotnet():
    run("dotnet build", ["dotnet", "build", "--nologo", "-v", "q"], timeout=1800)
    if RUN_TESTS:
        run("dotnet test", ["dotnet", "test", "--nologo", "-v", "q"], timeout=1800)


def check_godot():
    scripts = [str(p) for p in iter_files(ROOT, ".gd")]
    if scripts:
        run("gdlint", ["gdlint", *scripts], parser=parse_gdlint)


# ---------------------------------------------------------------- project checks
def gate_d_check_name(script):
    return f"security:{script.name}" if script.name.startswith("security_") else f"gate.d/{script.name}"


def check_gate_d():
    gate_d = CLAUDE_DIR / "gate.d"
    if not gate_d.is_dir():
        return
    for script in sorted(gate_d.iterdir()):
        if script.suffix == ".py":
            cmd = [sys.executable, str(script)]
        elif script.suffix == ".sh":
            cmd = ["bash", str(script)]
        else:
            continue
        run(gate_d_check_name(script), cmd, timeout=1800, parser=parse_finding_lines)


def run_checks():
    if (ROOT / "pubspec.yaml").exists():
        check_flutter()
    if (ROOT / "package.json").exists():
        check_node()
    if any((ROOT / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        check_python()
    if (ROOT / "Cargo.toml").exists():
        check_rust()
    if (ROOT / "go.mod").exists():
        check_go()
    if any(ROOT.glob("*.sln")) or any(ROOT.glob("*.csproj")):
        check_dotnet()
    if (ROOT / "project.godot").exists():
        check_godot()
    check_secrets()
    if CFG.get("mock_files_check", True):
        check_mock_files()
    check_gate_d()


# ---------------------------------------------------------------- ratchet baseline
def never_baseline(identity):
    check = identity.split(" | ", 1)[0]
    return any(fnmatch.fnmatchcase(check, str(pattern)) for pattern in NEVER_BASELINE)


def current_counts():
    return Counter(identity for r in results for identity, _ in r["findings"])


def parse_baseline(text, label):
    """{identity: count} from baseline JSON text; {} (every finding new) when it cannot be parsed."""
    try:
        data = json.loads(text)
        entries = {str(k): int(v) for k, v in data.get("findings", {}).items() if int(v) > 0}
        if int(data.get("version", 1)) < 2:
            entries = migrate_v1(entries)
        return entries
    except (ValueError, TypeError, AttributeError) as exc:
        print(f"[WARN] could not read {label} ({exc}); every finding counts as new")
        return {}


def load_baseline():
    """{identity: count} from the working copy of the baseline, or None when there is none."""
    if not BASELINE.exists():
        return None
    try:
        text = BASELINE.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[WARN] could not read {BASELINE_LABEL} ({exc}); every finding counts as new")
        return {}
    return parse_baseline(text, BASELINE_LABEL)


def git_run(*args):
    """CompletedProcess of a git command in ROOT, or None when git is missing or cannot run."""
    git = resolve_exe("git")
    if git is None:
        return None
    try:
        return subprocess.run([git, "-C", str(ROOT), *args], capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def committed_baseline():
    """("none", None) outside git or before the first commit; ("missing", None) when HEAD has no
    baseline; ("ok", entries) with the baseline committed at HEAD."""
    head = git_run("rev-parse", "--verify", "--quiet", "HEAD")
    if head is None or head.returncode != 0:
        return "none", None
    shown = git_run("show", f"HEAD:{BASELINE_LABEL}")
    if shown is None or shown.returncode != 0:
        return "missing", None
    return "ok", parse_baseline(shown.stdout.decode("utf-8", errors="replace"), f"HEAD:{BASELINE_LABEL}")


def trusted_baseline(working):
    """The baseline the gate applies: only what the committed baseline at HEAD also allows.

    An uncommitted baseline, or uncommitted growth of a committed one, could have been written by
    the agent, so it tolerates nothing until a person commits it. Outside git (or before the first
    commit) the working copy is used as is.
    """
    status, committed = committed_baseline()
    if status == "none" or working is None:
        return working
    if status == "missing":
        print(
            f"[WARN] {BASELINE_LABEL} is not committed, so it tolerates nothing yet. Review it and commit it "
            "to accept the findings it lists."
        )
        return {}
    trusted = {i: min(c, committed.get(i, 0)) for i, c in working.items()}
    trusted = {i: c for i, c in trusted.items() if c > 0}
    growth = sum(working.values()) - sum(trusted.values())
    if growth:
        print(
            f"[WARN] {BASELINE_LABEL} has {plural(growth, 'uncommitted entry')} beyond the committed version; "
            "the gate ignores them until the baseline is reviewed and committed."
        )
    return trusted


def migrate_v1(entries):
    """Version 1 keyed the Flutter hardcoded checks by the whole line; re-key them by token or literal."""
    migrated = Counter()
    kinds = {COLORS_LABEL: "colors", TEXT_LABEL: "strings"}
    for identity, count in entries.items():
        parts = identity.split(" | ", 2)
        if len(parts) == 3 and parts[0] in kinds:
            keys = hardcoded_keys(kinds[parts[0]], parts[2]) or [parts[2]]
            for key in keys:
                migrated[f"{parts[0]} | {parts[1]} | {norm(key)}"] += count
        else:
            migrated[identity] += count
    return dict(migrated)


def write_baseline(entries):
    data = {
        "version": 2,
        "updated": datetime.date.today().isoformat(),
        "findings": {k: entries[k] for k in sorted(entries)},
    }
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def report(baseline):
    counts = current_counts()
    base = baseline or {}
    new_ids = {i for i, c in counts.items() if never_baseline(i) or c > base.get(i, 0)}

    for r in results:
        if r["detail"].startswith("skipped"):
            print(f"[SKIP] {r['name']}: {r['detail'][len('skipped: '):]}")
    for r in results:
        shown, noted = [], set()
        for identity, display in r["findings"]:
            if identity not in new_ids:
                continue
            known = 0 if never_baseline(identity) else base.get(identity, 0)
            if known and identity not in noted:
                noted.add(identity)
                shown.append(f"({counts[identity]} found, {known} tolerated by the baseline) {identity}")
            shown.append(display)
        if shown:
            print(f"[FAIL] {r['name']}")
            for item in shown:
                print("    " + item.replace("\n", "\n    "))

    tolerated = sum(min(c, base.get(i, 0)) for i, c in counts.items() if not never_baseline(i))
    shrink = sum(b - min(b, 0 if never_baseline(i) else counts.get(i, 0)) for i, b in base.items())
    if not new_ids:
        print(f"[PASS] no new findings ({plural(len(results), 'check')})")
    if tolerated:
        print(f"{plural(tolerated, 'known issue')} tolerated by {BASELINE_LABEL}")
    if shrink:
        print(f"Baseline can shrink by {shrink}; run: python .claude/gate.py --update-baseline")
    return 1 if new_ids else 0


def update_baseline(baseline, allow_growth):
    counts = current_counts()
    eligible = {i: c for i, c in counts.items() if not never_baseline(i)}
    never = sum(c for i, c in counts.items() if never_baseline(i))
    if allow_growth:
        entries = eligible
    else:
        if baseline is None:
            print(f"No {BASELINE_LABEL} yet. Create it with: python .claude/gate.py --update-baseline --allow-growth")
            return 1
        entries = {i: min(b, eligible.get(i, 0)) for i, b in baseline.items() if not never_baseline(i)}
        entries = {i: c for i, c in entries.items() if c > 0}
        refused = sum(c - baseline.get(i, 0) for i, c in eligible.items() if c > baseline.get(i, 0))
        if refused:
            print(
                f"{plural(refused, 'finding')} not in the baseline {'was' if refused == 1 else 'were'} not added "
                "(shrink-only). Fix them, or accept them as debt with --update-baseline --allow-growth."
            )
    write_baseline(entries)
    print(f"Wrote {BASELINE_LABEL}: {plural(sum(entries.values()), 'finding')} ({len(entries)} distinct)")
    if committed_baseline()[0] != "none":
        print("In a git repository the gate applies the baseline only as committed: review and commit it.")
    if never:
        print(f"{plural(never, 'security finding')} can never be baselined and still fail the gate.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update-baseline", action="store_true", help="shrink the baseline to the current state")
    parser.add_argument(
        "--allow-growth", action="store_true", help="with --update-baseline: record every current finding"
    )
    args = parser.parse_args()
    if args.allow_growth and not args.update_baseline:
        parser.error("--allow-growth only works together with --update-baseline")
    run_checks()
    baseline = load_baseline()
    if args.update_baseline:
        return update_baseline(baseline, args.allow_growth)
    return report(trusted_baseline(baseline))


if __name__ == "__main__":
    sys.exit(main())
