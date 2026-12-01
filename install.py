#!/usr/bin/env python3
"""Install / uninstall ai-harness-kit for Claude Code.

  python install.py                       # user scope: ~/.claude (all projects)
  python install.py --project /path/repo  # project scope: /path/repo/.claude (shareable via git)
  python install.py --uninstall [--project /path/repo]

On macOS/Linux use `python3` if `python` is not found; on Windows `py install.py` also works.

Existing CLAUDE.md content, settings and hooks are preserved. The kit manages only its own
marked CLAUDE.md block, the skills/agents/hooks/rules recorded in harness-kit-manifest.json, hook
entries that run harness_run.sh or one of the kit's hook scripts, and the settings it added:
"model": "opusplan" and "advisorModel": "opus" when you had not set them, and Read denies for
secret files. Uninstall removes those settings only while they still hold the kit's value. A same-named skill, agent or
hook that is not in the manifest and differs from this version (your own file, or a copy from an
older kit version without a manifest) is moved to harness-kit-backups/<timestamp>/ before the kit
copy is written.
"""

import argparse
import filecmp
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KIT = ROOT / "claude"
SHIPPED_DEFAULTS = KIT / "hooks" / "harness_defaults.json"
PREVIOUS_DEFAULTS = ROOT / "previous_defaults.json"
BEGIN = "<!-- ai-harness-kit:begin -->"
END = "<!-- ai-harness-kit:end -->"
LAUNCHER = "harness_run.sh"
MANIFEST = "harness-kit-manifest.json"
BACKUPS = "harness-kit-backups"
SUBDIRS = ("skills", "agents", "hooks", "rules")

# Skill renamed in this version; removed only when it is provably the old kit copy.
LEGACY_SKILL = "consolidate-memory"
LEGACY_SKILL_NEW_NAME = "memory-dream"
LEGACY_SKILL_DESCRIPTION = "Out-of-band memory consolidation"

# harness_workflow.py after tools: contract and agent records, and the turn and plan notes of the main session.
WORKFLOW_POST_MATCHER = "Edit|Write|MultiEdit|Agent|Task|Bash|PowerShell|Read|Grep|Glob|ExitPlanMode"

HOOKS = [
    ("PreToolUse", "Bash|PowerShell", "harness_guard_bash.py", 15),
    ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit", "harness_protect.py", 15),
    ("PostToolUse", "Edit|Write|MultiEdit", "harness_post_edit.py", 120),
    ("Stop", None, "harness_stop_gate.py", 960),
    ("Stop", None, "harness_progress.py", 30),
    ("SessionStart", None, "harness_memory_snapshot.py", 60),
    ("SessionStart", None, "harness_progress.py", 30),
    ("SessionEnd", None, "harness_memory_snapshot.py", 60),
    ("UserPromptSubmit", None, "harness_workflow.py", 15),
    ("PreToolUse", "Agent|Task|Read|Grep|Edit|Write|MultiEdit|NotebookEdit", "harness_workflow.py", 15),
    ("PostToolUse", WORKFLOW_POST_MATCHER, "harness_workflow.py", 15),
    ("SubagentStart", None, "harness_workflow.py", 15),
    ("SubagentStop", None, "harness_workflow.py", 960),
]

# Settings the kit adds: a key only when the user has not set it; deny rules appended.
SETTINGS_DEFAULTS = {"model": "opusplan", "advisorModel": "opus"}
SECRET_READ_DENY = [
    "Read(**/.env)",
    "Read(**/key.properties)",
    "Read(**/*.jks)",
    "Read(**/*.keystore)",
    "Read(**/*.p12)",
    "Read(**/*.pem)",
]

# Status line: records the plan usage readings (5-hour and weekly) for the usage guard and runs the
# user's own status line command after it (harness_statusline_chain.json next to the hooks).
STATUSLINE_SCRIPT = "harness_statusline.py"
STATUSLINE_CHAIN = "harness_statusline_chain.json"

KIT_HOOK_FILES = sorted({LAUNCHER, *(script for _, _, script, _ in HOOKS)})
KIT_HOOK_RE = re.compile(
    r"(?:^|[\s\"'/\\])(?:" + "|".join(re.escape(name) for name in KIT_HOOK_FILES) + r")(?=$|[\s\"'])"
)

IGNORED_NAMES = {"__pycache__", ".DS_Store"}
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


def ignored(name):
    return name in IGNORED_NAMES or name.endswith(".pyc")


def kit_names(sub):
    return sorted(p.name for p in (KIT / sub).iterdir() if not ignored(p.name))


def targets(project):
    if project:
        root = Path(project).expanduser().resolve()
        if not root.is_dir():
            sys.exit(f"Project folder not found: {root}")
        return root / ".claude", root / "CLAUDE.md", True
    claude = Path.home() / ".claude"
    return claude, claude / "CLAUDE.md", False


def sh_quote(text):
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def hook_command(claude_dir, script, project_scope):
    if project_scope:
        return f'sh "$CLAUDE_PROJECT_DIR/.claude/hooks/{LAUNCHER}" {script}'
    command = f"sh {sh_quote((claude_dir / 'hooks' / LAUNCHER).as_posix())} {script}"
    if sys.executable:
        command += f" {sh_quote(Path(sys.executable).as_posix())}"
    return command


def is_kit_hook(entry):
    return any(KIT_HOOK_RE.search(h.get("command", "")) for h in entry.get("hooks", []))


def read_json_object(path, purpose):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        sys.exit(f"{path} is not valid JSON; fix it before {purpose}.")
    if not isinstance(data, dict):
        sys.exit(f"{path} must contain a JSON object; fix it before {purpose}.")
    return data


def load_settings(path, purpose):
    return read_json_object(path, purpose) if path.exists() else {}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def write_settings(path, data):
    if path.exists():
        shutil.copy2(path, path.with_suffix(".json.bak"))
    write_json(path, data)


def read_claude_md(path):
    """Current CLAUDE.md text; exits when the kit markers are unbalanced or out of order."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    begins, ends = text.count(BEGIN), text.count(END)
    if (begins, ends) == (0, 0):
        return text
    if begins != 1 or ends != 1 or text.index(END) < text.index(BEGIN):
        sys.exit(
            f"{path} has broken ai-harness-kit markers ({begins} x {BEGIN}, {ends} x {END}). "
            "It must contain exactly one begin marker followed by one end marker, or neither. "
            "Fix or remove them by hand, then run the installer again."
        )
    return text


def strip_block(text):
    if BEGIN in text and END in text:
        before, rest = text.split(BEGIN, 1)
        _, after = rest.split(END, 1)
        return (before.rstrip() + "\n\n" + after.lstrip()).strip() + "\n"
    return text


def same_content(a, b):
    """True when a and b hold identical files (directories compared recursively, caches ignored)."""
    if a.is_dir() != b.is_dir():
        return False
    if not a.is_dir():
        return a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False)
    names_a = {p.name for p in a.iterdir() if not ignored(p.name)}
    names_b = {p.name for p in b.iterdir() if not ignored(p.name)}
    return names_a == names_b and all(same_content(a / n, b / n) for n in names_a)


def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def safe_name(name):
    return isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name and "\\" not in name


def load_manifest(claude_dir):
    """{sub: [names]} from the manifest, or None when the kit has no manifest in claude_dir."""
    path = claude_dir / MANIFEST
    if not path.exists():
        return None
    data = read_json_object(path, "running the installer")
    return {sub: [n for n in data.get(sub, []) if safe_name(n)] for sub in SUBDIRS}


def load_settings_record(claude_dir):
    """{"keys": {key: value}, "deny": [rules]} the kit added to settings.json, from the manifest."""
    path = claude_dir / MANIFEST
    data = read_json_object(path, "running the installer") if path.exists() else {}
    record = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    keys = record.get("keys") if isinstance(record.get("keys"), dict) else {}
    deny = [r for r in record.get("deny", []) if isinstance(r, str)] if isinstance(record.get("deny"), list) else []
    statusline = record.get("statusline") if isinstance(record.get("statusline"), dict) else {}
    return {"keys": keys, "deny": deny, "statusline": statusline}


def apply_kit_settings(settings, previous):
    """Add the kit's settings; a key the user set differently is kept. Returns what the kit owns now."""
    record = {"keys": {}, "deny": []}
    for key, value in SETTINGS_DEFAULTS.items():
        ours = key in previous["keys"] and settings.get(key) == previous["keys"][key]
        if key not in settings or ours:
            settings[key] = value
            record["keys"][key] = value
    permissions = settings.get("permissions")
    if not isinstance(permissions, dict):
        permissions = settings["permissions"] = {}
    deny = permissions.get("deny")
    if not isinstance(deny, list):
        deny = permissions["deny"] = []
    for rule in SECRET_READ_DENY:
        if rule not in deny:
            deny.append(rule)
            record["deny"].append(rule)
        elif rule in previous["deny"]:
            record["deny"].append(rule)
    return record


def is_kit_statusline(value):
    return isinstance(value, dict) and STATUSLINE_SCRIPT in str(value.get("command", ""))


def apply_statusline(settings, claude_dir, project_scope, previous):
    """Install the kit's status line; the user's own one keeps running through the chain file.

    Returns the manifest record {"command": ours, "previous": the user's statusLine in this settings file or None}.
    In project scope without a project status line, the user-level one (if any) is chained, never copied.
    """
    ours = hook_command(claude_dir, STATUSLINE_SCRIPT, project_scope)
    current = settings.get("statusLine")
    if is_kit_statusline(current):
        own = previous.get("previous") if isinstance(previous.get("previous"), dict) else None
    else:
        own = current if isinstance(current, dict) else None
    chained = own
    if chained is None and project_scope:
        user_settings = Path.home() / ".claude" / "settings.json"
        user_line = load_settings(user_settings, "installing").get("statusLine") if user_settings.exists() else None
        chained = user_line if isinstance(user_line, dict) and not is_kit_statusline(user_line) else None
    chain_path = claude_dir / "hooks" / STATUSLINE_CHAIN
    if chained and chained.get("type", "command") == "command" and chained.get("command"):
        write_json(chain_path, {"command": chained["command"]})
    elif chain_path.exists():
        chain_path.unlink()
    line = {"type": "command", "command": ours}
    if own and "padding" in own:
        line["padding"] = own["padding"]
    settings["statusLine"] = line
    return {"command": ours, "previous": own}


def remove_statusline(settings, claude_dir, record):
    """Restore the user's status line when the kit's one is still in place; drop the chain file."""
    if isinstance(record, dict) and is_kit_statusline(settings.get("statusLine")):
        if isinstance(record.get("previous"), dict):
            settings["statusLine"] = record["previous"]
        else:
            settings.pop("statusLine", None)
    chain_path = claude_dir / "hooks" / STATUSLINE_CHAIN
    if chain_path.exists():
        chain_path.unlink()


def remove_kit_settings(settings, record):
    for key, value in record["keys"].items():
        if settings.get(key) == value:
            del settings[key]
    permissions = settings.get("permissions")
    if isinstance(permissions, dict) and isinstance(permissions.get("deny"), list):
        permissions["deny"] = [r for r in permissions["deny"] if r not in record["deny"]]
        if not permissions["deny"]:
            del permissions["deny"]
        if not permissions:
            del settings["permissions"]


def frontmatter(skill_md):
    """Top-level `key: value` pairs of a SKILL.md frontmatter block."""
    try:
        lines = skill_md.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep and not line.startswith((" ", "\t")):
            fields[key.strip()] = value.strip()
    return fields


def remove_legacy_skill(claude_dir):
    """Remove the pre-rename kit copy of consolidate-memory; leave anything else with that name alone."""
    legacy = claude_dir / "skills" / LEGACY_SKILL
    if not os.path.lexists(legacy):
        return
    fields = frontmatter(legacy / "SKILL.md")
    is_old_kit_copy = (
        legacy.is_dir()
        and not legacy.is_symlink()
        and (legacy / "memory_tool.py").is_file()
        and fields.get("name") == LEGACY_SKILL
        and fields.get("description", "").startswith(LEGACY_SKILL_DESCRIPTION)
    )
    if is_old_kit_copy:
        shutil.rmtree(legacy)
        print(f"  removed legacy skill {LEGACY_SKILL} (renamed to {LEGACY_SKILL_NEW_NAME})")
    else:
        print(f"  {legacy} is not the old kit copy of {LEGACY_SKILL}; not touched")


def shipped_default_layers():
    layers = [read_json_object(SHIPPED_DEFAULTS, "installing")]
    if PREVIOUS_DEFAULTS.exists():
        history = read_json_object(PREVIOUS_DEFAULTS, "installing")
        layers.extend(v for k, v in history.items() if not k.startswith("_") and isinstance(v, dict))
    return layers


def normalize_user_config(user_cfg, current):
    """Keep only real customisations in the user config; it is an override layer over the shipped defaults."""
    if current is None:
        write_json(user_cfg, {})
        return
    layers = shipped_default_layers()
    removed = sorted(k for k, v in current.items() if any(k in layer and layer[k] == v for layer in layers))
    if not removed:
        return
    backup = user_cfg.with_name(user_cfg.name + ".bak")
    shutil.copy2(user_cfg, backup)
    write_json(user_cfg, {k: v for k, v in current.items() if k not in removed})
    print(f"  {user_cfg}: removed keys equal to shipped defaults ({', '.join(removed)}); backup: {backup}")


def install_files(claude_dir, manifest):
    """Copy the kit's skills, agents and hooks; returns the backups made of foreign same-named entries."""
    owned = manifest or {}
    backup_root = claude_dir / BACKUPS / time.strftime("%Y%m%d-%H%M%S")
    backups = []
    for sub in SUBDIRS:
        target_dir = claude_dir / sub
        target_dir.mkdir(parents=True, exist_ok=True)
        current = kit_names(sub)
        for stale in owned.get(sub, []):
            dst = target_dir / stale
            if sub == "skills" and stale == LEGACY_SKILL:
                continue
            if stale not in current and os.path.lexists(dst):
                remove(dst)
        for name in current:
            src, dst = KIT / sub / name, target_dir / name
            if os.path.lexists(dst):
                if name not in owned.get(sub, []) and not same_content(src, dst):
                    backup = backup_root / sub / name
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(backup))
                    backups.append(backup)
                else:
                    remove(dst)
            if src.is_dir():
                shutil.copytree(src, dst, ignore=IGNORE)
            else:
                shutil.copy2(src, dst)
    return backups


def install(project, statusline=True):
    claude_dir, claude_md, project_scope = targets(project)
    existing_md = read_claude_md(claude_md)
    settings_path = claude_dir / "settings.json"
    settings = load_settings(settings_path, "installing")
    user_cfg = Path.home() / ".claude" / "harness" / "config.json"
    user_cfg_data = read_json_object(user_cfg, "installing") if user_cfg.exists() else None
    shipped_default_layers()

    claude_dir.mkdir(parents=True, exist_ok=True)
    previous_settings = load_settings_record(claude_dir)
    backups = install_files(claude_dir, load_manifest(claude_dir))

    print(f"Installed into {claude_dir}")
    remove_legacy_skill(claude_dir)
    normalize_user_config(user_cfg, user_cfg_data)

    block = f"{BEGIN}\n{(KIT / 'CLAUDE.md').read_text(encoding='utf-8').strip()}\n{END}\n"
    base = strip_block(existing_md).strip()
    claude_md.write_text((base + "\n\n" if base else "") + block, encoding="utf-8")

    hooks = settings.setdefault("hooks", {})
    for event in list(hooks):
        hooks[event] = [e for e in hooks[event] if not is_kit_hook(e)]
    for event, matcher, script, timeout in HOOKS:
        entry = {
            "hooks": [
                {"type": "command", "command": hook_command(claude_dir, script, project_scope), "timeout": timeout}
            ]
        }
        if matcher:
            entry = {"matcher": matcher, **entry}
        hooks.setdefault(event, []).append(entry)
    settings_record = apply_kit_settings(settings, previous_settings)
    if statusline:
        settings_record["statusline"] = apply_statusline(settings, claude_dir, project_scope, previous_settings["statusline"])
    else:
        remove_statusline(settings, claude_dir, previous_settings["statusline"])
    write_settings(settings_path, settings)
    manifest = {sub: kit_names(sub) for sub in SUBDIRS}
    manifest["settings"] = settings_record
    write_json(claude_dir / MANIFEST, manifest)

    print(f"  CLAUDE.md block: {claude_md}")
    print(f"  skills: {', '.join(kit_names('skills'))}")
    print(f"  agents: {', '.join(n[:-3] for n in kit_names('agents'))}")
    print(f"  rules: {', '.join(kit_names('rules'))}")
    print(f"  hooks registered in {settings_path}")
    added = [f"{k}={v}" for k, v in settings_record["keys"].items()] + settings_record["deny"]
    print(f"  settings added: {', '.join(added) or 'none (yours kept)'}")
    if statusline:
        chained = (claude_dir / "hooks" / STATUSLINE_CHAIN).exists()
        print(
            "  status line: records 5-hour and weekly usage for the usage guard"
            + ("; your own status line runs after it" if chained else "")
        )
    print(f"  harness config (your overrides only): {user_cfg}")
    if backups:
        print(
            "  Moved existing entries with kit names that differ from this version "
            "(your own files or copies from an older kit version) to:"
        )
        for backup in backups:
            print(f"    {backup}")


def uninstall(project):
    claude_dir, claude_md, _ = targets(project)
    existing_md = read_claude_md(claude_md)
    settings_path = claude_dir / "settings.json"
    settings = load_settings(settings_path, "uninstalling") if settings_path.exists() else None
    manifest = load_manifest(claude_dir)
    settings_record = load_settings_record(claude_dir)

    remove_legacy_skill(claude_dir)
    chain = claude_dir / "hooks" / STATUSLINE_CHAIN
    if chain.exists():
        chain.unlink()
    kept = []
    for sub in SUBDIRS:
        if manifest is not None:
            for name in manifest[sub]:
                if sub == "skills" and name == LEGACY_SKILL:
                    continue
                dst = claude_dir / sub / name
                if os.path.lexists(dst):
                    remove(dst)
            continue
        for name in kit_names(sub):
            dst = claude_dir / sub / name
            if not os.path.lexists(dst):
                continue
            if same_content(KIT / sub / name, dst):
                remove(dst)
            else:
                kept.append(dst)
    manifest_path = claude_dir / MANIFEST
    if manifest_path.exists():
        manifest_path.unlink()

    cache = claude_dir / "hooks" / "__pycache__"
    if cache.is_dir():
        for pyc in cache.glob("harness_*.pyc"):
            pyc.unlink()
        if not any(cache.iterdir()):
            cache.rmdir()
    for sub in SUBDIRS:
        folder = claude_dir / sub
        if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
            folder.rmdir()
    if claude_md.exists():
        remaining = strip_block(existing_md)
        if remaining.strip():
            claude_md.write_text(remaining, encoding="utf-8")
        else:
            claude_md.unlink()
    if settings is not None:
        hooks = settings.get("hooks", {})
        for event in list(hooks):
            hooks[event] = [e for e in hooks[event] if not is_kit_hook(e)]
            if not hooks[event]:
                del hooks[event]
        if not hooks:
            settings.pop("hooks", None)
        remove_kit_settings(settings, settings_record)
        remove_statusline(settings, claude_dir, settings_record["statusline"])
        write_settings(settings_path, settings)
    print(f"Removed ai-harness-kit from {claude_dir} (harness config in ~/.claude/harness kept).")
    if kept:
        print("No install manifest was found, so these entries with kit names were left in place because they")
        print("differ from this kit's copy (yours, or files from an older kit version). Delete them if they are kit files:")
        for path in kept:
            print(f"  {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", help="install into this project instead of ~/.claude")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument(
        "--no-statusline",
        action="store_true",
        help="do not install the status line that feeds the usage guard (the guard then reads only graph runs)",
    )
    args = parser.parse_args()
    if args.uninstall:
        uninstall(args.project)
    else:
        install(args.project, statusline=not args.no_statusline)


if __name__ == "__main__":
    main()
