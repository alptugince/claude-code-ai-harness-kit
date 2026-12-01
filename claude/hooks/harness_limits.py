#!/usr/bin/env python3
"""Plan usage limits: read them, keep the latest reading, and turn it into a level the hooks act on.

Claude.ai subscriptions have a 5-hour limit and weekly limits. Claude Code reports them in two
documented places, and nowhere else the hooks can read:
  - the status line: its JSON input has rate_limits.five_hour / seven_day with used_percentage
    (0-100) and resets_at (Unix seconds); `harness_limits.py statusline` is installed as the
    statusLine command (it runs the user's own status line command after recording the reading)
  - headless runs (`claude -p --output-format stream-json`): rate_limit_event messages carry
    rate_limit_info {status, rateLimitType, resetsAt, utilization} and, from current Claude Code
    versions, unifiedWindows {five_hour, seven_day: {utilization (fraction 0-1), resetsAt, status}};
    harness_graph.py records them while it runs graph nodes
Both write ~/.claude/harness/usage.json. A window whose reset time has passed is dropped.

Levels, per window, from the thresholds in the config (percent of the window used):
  ok      below usage_wrapup_*
  wrapup  at or above usage_wrapup_*: finish the step in progress to a working state, start nothing
          new, record the pause in the progress file, stop
  stop    at or above usage_stop_* (or the API reported the limit as reached): no new subagents,
          bring the tree to a building state, record the pause, stop now
A session or account without these readings (API key billing, a surface that runs no status line)
has no level and the guard stays idle; `harness_limits.py status` says so.

Command line:
  python harness_limits.py status        current readings, level and thresholds
  python harness_limits.py statusline    status line command (reads the status line JSON on stdin)
"""

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")

LEVELS = ("ok", "wrapup", "stop")
LEVEL_NAMES = {"ok": "OK", "wrapup": "WRAP-UP", "stop": "STOP"}
WINDOW_LABELS = {
    "five_hour": "5-hour limit",
    "seven_day": "weekly limit",
    "seven_day_opus": "weekly Opus limit",
    "seven_day_sonnet": "weekly Sonnet limit",
    "seven_day_overage_included": "weekly limit",
}
WINDOW_SECONDS = {"five_hour": 5 * 3600}
WEEK_SECONDS = 7 * 86400
CHAIN_TIMEOUT_SECONDS = 5
_RECORD_LOCK = threading.Lock()  # the graph runner records from one thread per parallel node


def usage_file():
    """~/.claude/harness/usage.json (follows harness_common.STATE_DIR, so tests can move it)."""
    return Path(_common.STATE_DIR).parent / "usage.json"


def chain_file():
    """The user's own status line command, recorded by the installer next to the hooks."""
    return Path(__file__).resolve().parent / "harness_statusline_chain.json"


def window_kind(name):
    return "five_hour" if name == "five_hour" else "seven_day"


def window_length(name):
    return WINDOW_SECONDS.get(name, WEEK_SECONDS)


# ---------------------------------------------------------------- readings
def load_readings(now=None):
    """{window: {"percent", "resets_at", "observed_at", "source", "status"}} still inside their window."""
    now = time.time() if now is None else now
    try:
        data = json.loads(usage_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    windows = data.get("windows") if isinstance(data, dict) else None
    if not isinstance(windows, dict):
        return {}
    live = {}
    for name, entry in windows.items():
        if not isinstance(entry, dict) or name not in WINDOW_LABELS:
            continue
        percent = entry.get("percent")
        observed = entry.get("observed_at")
        if not isinstance(percent, (int, float)) or not isinstance(observed, (int, float)):
            continue
        resets_at = entry.get("resets_at")
        if isinstance(resets_at, (int, float)):
            if resets_at <= now:
                continue
        elif observed + window_length(name) <= now:
            continue
        live[name] = entry
    return live


def record(windows, source, now=None):
    """Merge readings {window: {"percent", "resets_at"?, "status"?}} into usage.json; returns the merged readings.

    A reading replaces the stored one for its window. The file is written atomically, so the status line and
    the graph runner can both write it.
    """
    if not windows:
        return load_readings(now)
    now = time.time() if now is None else now
    with _RECORD_LOCK:
        current = load_readings(now)
        for name, entry in windows.items():
            if name not in WINDOW_LABELS or not isinstance(entry.get("percent"), (int, float)):
                continue
            stored = {"percent": round(float(entry["percent"]), 2), "observed_at": now, "source": source}
            if isinstance(entry.get("resets_at"), (int, float)):
                stored["resets_at"] = int(entry["resets_at"])
            if entry.get("status"):
                stored["status"] = str(entry["status"])
            current[name] = stored
        path = usage_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"windows": current}, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return current


def from_statusline(payload):
    """Readings from the status line JSON (rate_limits.five_hour / seven_day, used_percentage 0-100)."""
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        return {}
    out = {}
    for name in ("five_hour", "seven_day"):
        entry = limits.get(name)
        if isinstance(entry, dict) and isinstance(entry.get("used_percentage"), (int, float)):
            out[name] = {"percent": float(entry["used_percentage"]), "resets_at": entry.get("resets_at")}
    return out


def from_stream_event(message):
    """Readings from a stream-json rate_limit_event (rate_limit_info: utilization is a 0-1 fraction).

    status "rejected" means the limit is reached (100%); "allowed_warning" without a utilization value is the
    API's own warning and counts as the wrap-up threshold of that window.
    """
    if not isinstance(message, dict) or message.get("type") != "rate_limit_event":
        return {}
    info = message.get("rate_limit_info")
    if not isinstance(info, dict):
        return {}
    windows = info.get("unifiedWindows")
    if isinstance(windows, dict):
        out = {}
        for name, entry in windows.items():
            if name in WINDOW_LABELS and isinstance(entry, dict) and isinstance(entry.get("utilization"), (int, float)):
                status = entry.get("status")
                value = float(entry["utilization"])
                percent = 100.0 if status == "rejected" else value * 100 if value <= 1 else value
                out[name] = {"percent": percent, "resets_at": entry.get("resetsAt"), "status": status}
        if out:
            return out
    name = info.get("rateLimitType")
    if name not in WINDOW_LABELS:
        return {}
    status = info.get("status")
    utilization = info.get("utilization")
    if status == "rejected":
        percent = 100.0
    elif isinstance(utilization, (int, float)):
        percent = float(utilization) * 100 if utilization <= 1 else float(utilization)
    elif status == "allowed_warning":
        percent = None
    else:
        return {}
    entry = {"percent": percent, "resets_at": info.get("resetsAt"), "status": status}
    return {name: entry}


# ---------------------------------------------------------------- level
def thresholds(cfg, name):
    kind = window_kind(name)
    wrapup = float(cfg.get(f"usage_wrapup_{kind}", 85 if kind == "five_hour" else 90))
    stop = float(cfg.get(f"usage_stop_{kind}", 95 if kind == "five_hour" else 97))
    return wrapup, max(stop, wrapup)


def resolve_warning(windows, cfg):
    """An allowed_warning reading without a percentage takes its window's wrap-up threshold."""
    for name, entry in windows.items():
        if entry.get("percent") is None:
            entry["percent"] = thresholds(cfg, name)[0]
    return windows


def record_stream(message, cfg):
    """Record a stream-json message when it is a rate_limit_event; returns True when it was one."""
    readings = from_stream_event(message)
    if not readings:
        return False
    record(resolve_warning(readings, cfg), "stream")
    return True


def clock(resets_at):
    if not isinstance(resets_at, (int, float)):
        return "unknown"
    return time.strftime("%a %H:%M", time.localtime(resets_at))


def evaluate(cfg, now=None):
    """{"level", "reason", "windows": [{"name", "label", "percent", "resets_at", "level"}], "resets_at"}.

    level is the worst level of any window; reason names the windows at that level; resets_at is when the
    worst of them resets. Without readings, or with usage_guard off, level is "ok" and windows is empty or
    reported without effect.
    """
    readings = load_readings(now)
    rows = []
    for name, entry in sorted(readings.items()):
        wrapup, stop = thresholds(cfg, name)
        percent = float(entry["percent"])
        level = (
            "stop" if percent >= stop or entry.get("status") == "rejected" else "wrapup" if percent >= wrapup else "ok"
        )
        rows.append(
            {
                "name": name,
                "label": WINDOW_LABELS[name],
                "percent": percent,
                "resets_at": entry.get("resets_at"),
                "level": level,
            }
        )
    if not cfg.get("usage_guard", True):
        return {"level": "ok", "reason": "usage guard off (usage_guard: false)", "windows": rows, "resets_at": None}
    worst = max((LEVELS.index(r["level"]) for r in rows), default=0)
    hit = [r for r in rows if LEVELS.index(r["level"]) == worst] if worst else []
    reason = "; ".join(f"{r['label']} at {r['percent']:.0f}% (resets {clock(r['resets_at'])})" for r in hit)
    resets = [r["resets_at"] for r in hit if isinstance(r["resets_at"], (int, float))]
    return {"level": LEVELS[worst], "reason": reason, "windows": rows, "resets_at": max(resets) if resets else None}


# ---------------------------------------------------------------- what the hooks say
WRAPUP_NOTE = (
    "Harness usage guard (WRAP-UP): {reason}. Finish only the step in progress, to a working state (it builds and "
    "its tests pass), and start no new task, unit or subagent. Then record the pause in the progress file with "
    "the `progress` skill (its `## Paused (usage limit)` section: what was done with evidence, what was cut off and "
    "its state, the exact next action) and end the turn, telling the user when the limit resets."
)
STOP_NOTE = (
    "Harness usage guard (STOP): {reason}. Stop now at the nearest safe point: no new subagents or tasks; if an edit "
    "is half done, finish just that edit so the tree builds. Record the pause in the progress file (`## Paused (usage "
    "limit)` section of the `progress` skill: done, cut off and its state, exact next action) and end the turn, "
    "telling the user when the limit resets."
)
AGENT_DENY = (
    "Harness usage guard ({level}): {reason}. No new {what} is started now. Finish the step in progress yourself, "
    "record the pause in the progress file (`## Paused (usage limit)`), and stop; the work continues after the reset."
)


def note_for(info):
    if info["level"] == "wrapup":
        return WRAPUP_NOTE.format(reason=info["reason"])
    if info["level"] == "stop":
        return STOP_NOTE.format(reason=info["reason"])
    return None


def agent_block(cfg, agent_type, writers):
    """Deny reason for an Agent dispatch under the usage guard, or None.

    wrapup: no new writing subagent (implementer, doc-writer) and no worker: those start new work.
    stop: no subagent at all.
    """
    info = evaluate(cfg)
    if info["level"] == "ok":
        return None
    if info["level"] == "wrapup" and agent_type not in writers:
        return None
    what = "subagent" if info["level"] == "stop" else f"{agent_type or 'writing'} subagent"
    return AGENT_DENY.format(level=LEVEL_NAMES[info["level"]], reason=info["reason"], what=what)


def session_note(event, cfg):
    """The guard's note once per level for this session (and once per subagent), else None."""
    info = evaluate(cfg)
    if info["level"] == "ok":
        return None
    key = f"{event.get('session_id') or 'unknown'}-usage"
    state = _common.load_state(key)
    who = event.get("agent_id") or "main"
    noted = state.setdefault("noted", {})
    if noted.get(who) == info["level"]:
        return None
    noted[who] = info["level"]
    _common.save_state(key, state)
    return note_for(info)


# ---------------------------------------------------------------- status line
def status_segment(info):
    parts = []
    for row in info["windows"]:
        short = "5h" if row["name"] == "five_hour" else "7d" if row["name"] == "seven_day" else row["label"]
        parts.append(f"{short} {row['percent']:.0f}%")
    text = " · ".join(parts)
    if info["level"] != "ok":
        text += f" · {'WRAP-UP' if info['level'] == 'wrapup' else 'STOP'} (usage guard)"
    return text


def chained_command():
    try:
        data = json.loads(chain_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    command = data.get("command") if isinstance(data, dict) else None
    return command if isinstance(command, str) and command.strip() else None


def read_stdin():
    """The status line JSON as text: Claude Code sends UTF-8 whatever the console code page is."""
    return sys.stdin.buffer.read().decode("utf-8", "replace")


def statusline(raw):
    """Record the reading from the status line JSON, then print the user's own status line (if any) and ours."""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    readings = from_statusline(payload)
    if readings:
        record(readings, "statusline")
    cwd = (payload.get("workspace") or {}).get("project_dir") if isinstance(payload, dict) else None
    info = evaluate(_common.load_config(cwd))
    lines = []
    command = chained_command()
    if command:
        try:
            proc = subprocess.run(
                command,
                shell=True,
                input=raw,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CHAIN_TIMEOUT_SECONDS,
                check=False,
            )
            own = proc.stdout.rstrip("\n")
        except (OSError, subprocess.TimeoutExpired):
            own = ""
        if own:
            lines.append(own)
        if info["level"] != "ok":
            lines.append(status_segment(info))
    else:
        segment = status_segment(info)
        if segment:
            lines.append(segment)
    # UTF-8 whatever the console code page is (Windows pipes default to cp1252, which turns "·" into byte 0xB7).
    sys.stdout.buffer.write("\n".join(lines).encode("utf-8"))
    sys.stdout.flush()
    return 0


def cmd_status(project):
    cfg = _common.load_config(project)
    info = evaluate(cfg)
    if not info["windows"]:
        print(
            "No usage reading yet. Readings come from Claude Code's status line (subscription accounts, after the first "
            "response of an interactive session) and from graph runs; until one arrives the usage guard is idle."
        )
    for row in info["windows"]:
        wrapup, stop = thresholds(cfg, row["name"])
        print(
            f"{row['label']}: {row['percent']:.1f}% used, resets {clock(row['resets_at'])} "
            f"(wrap-up at {wrapup:.0f}%, stop at {stop:.0f}%) -> {row['level']}"
        )
    print(f"level: {info['level']}" + (f" ({info['reason']})" if info["reason"] else ""))
    return 0


def main(argv):
    if not argv or argv[0] not in ("status", "statusline"):
        print(__doc__, file=sys.stderr)
        return 1
    if argv[0] == "statusline":
        return statusline(read_stdin())
    return cmd_status(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
