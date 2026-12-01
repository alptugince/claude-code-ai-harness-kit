#!/usr/bin/env python3
"""Helpers for out-of-band memory consolidation.

memory_tool.py paths [--cwd DIR]                 project transcript dir and memory dir
memory_tool.py sessions [--cwd DIR] [--days 14]  recent session transcripts
memory_tool.py usage [--cwd DIR] [--days 14] [--min-calls 10] [--json]
                                                  usage profile and suggested harness config values
                                                  (records the run time unless --no-record)
memory_tool.py learning on|off|status            self-learning switch in the user harness config
memory_tool.py extract <transcript.jsonl> [-o out.md]
                                                  condensed, readable transcript (user turns,
                                                  assistant text, tool calls, tool errors)
memory_tool.py sha <file>                        sha256 of a memory file
memory_tool.py write <file> --expect SHA --from NEWFILE
                                                  write only if <file> still has hash SHA
                                                  (optimistic concurrency); exit 3 on conflict
"""

import argparse
import contextlib
import hashlib
import itertools
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"


def project_dir(cwd):
    cwd = str(Path(cwd).resolve())
    guess = PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", cwd)
    if guess.is_dir():
        return guess
    if PROJECTS.is_dir():
        for candidate in PROJECTS.iterdir():
            for transcript in sorted(candidate.glob("*.jsonl"))[:3]:
                try:
                    with open(transcript, encoding="utf-8") as fh:
                        for line in itertools.islice(fh, 20):
                            seen = json.loads(line).get("cwd")
                            if seen and os.path.normcase(seen) == os.path.normcase(cwd):
                                return candidate
                except (OSError, ValueError):
                    continue
    return None


def cmd_paths(args):
    pdir = project_dir(args.cwd)
    if pdir is None:
        print(f"no Claude Code project folder found for {args.cwd}")
        return 1
    print(f"transcripts: {pdir}")
    print(f"memory:      {pdir / 'memory'}{'' if (pdir / 'memory').is_dir() else ' (not created yet)'}")
    return 0


def cmd_sessions(args):
    pdir = project_dir(args.cwd)
    if pdir is None:
        print(f"no Claude Code project folder found for {args.cwd}")
        return 1
    cutoff = time.time() - args.days * 86400
    rows = sorted((p.stat().st_mtime, p) for p in pdir.glob("*.jsonl") if p.stat().st_mtime >= cutoff)
    for mtime, path in rows:
        print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime))}  {path.stat().st_size // 1024:>6} KB  {path}")
    print(f"{len(rows)} sessions in the last {args.days} days")
    return 0


NOTE_KINDS = {
    "Harness: this turn has": "turn",
    "Harness: this Opus session has made": "edit",
    "Harness: plan approved": "plan",
    "Harness: this conversation's context is": "context",
}
FAMILIES = ("opus", "sonnet", "haiku", "other")
TURN_NUDGE_FALLBACK = 250000
SHIPPED_DEFAULTS = Path(__file__).resolve().parent.parent.parent / "hooks" / "harness_defaults.json"


def _turn_nudge_default():
    """turn_nudge_tokens from the shipped harness defaults (hooks folder beside skills), else the fallback."""
    try:
        value = json.loads(SHIPPED_DEFAULTS.read_text(encoding="utf-8")).get("turn_nudge_tokens")
    except (OSError, ValueError, AttributeError):
        return TURN_NUDGE_FALLBACK
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else TURN_NUDGE_FALLBACK


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_prompt(entry):
    """True for a user entry the person typed (mirrors harness_usage._is_prompt)."""
    if entry.get("isMeta"):
        return False
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        blocks = [b for b in content if isinstance(b, dict)]
        return bool(blocks) and not any(b.get("type") == "tool_result" for b in blocks)
    return False


def _family(model):
    name = (model or "").lower()
    for fam in FAMILIES[:3]:
        if fam in name:
            return fam
    return "other"


def _add_call(calls, by_id, message, dispatches):
    """Record one assistant entry; usage counts once per message id (mirrors harness_usage._add_call)."""
    if not isinstance(message, dict):
        return None
    blocks = message.get("content")
    for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in ("Agent", "Task"):
            spec = block.get("input")
            kind = spec.get("subagent_type") if isinstance(spec, dict) else None
            kind = kind if isinstance(kind, str) and kind else "general-purpose"
            dispatches[kind] = dispatches.get(kind, 0) + 1
    key = message.get("id")
    key = key if isinstance(key, str) and key else None
    usage = message.get("usage")
    model = message.get("model")
    if (key and key in by_id) or not isinstance(usage, dict) or model == "<synthetic>":
        return None
    call = {
        "family": _family(model if isinstance(model, str) else None),
        "ctx": _int(usage.get("input_tokens"))
        + _int(usage.get("cache_creation_input_tokens"))
        + _int(usage.get("cache_read_input_tokens")),
        "output": _int(usage.get("output_tokens")),
    }
    calls.append(call)
    if key:
        by_id[key] = call
    return call


def session_usage(path):
    calls, by_id, dispatches = [], {}, {}
    notes = dict.fromkeys(NOTE_KINDS.values(), 0)
    turns, current = [], 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            for needle, kind in NOTE_KINDS.items():
                notes[kind] += raw.count(needle)
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "user" and _is_prompt(entry):
                if current:
                    turns.append(current)
                current = 0
            elif entry.get("type") == "assistant":
                call = _add_call(calls, by_id, entry.get("message"), dispatches)
                if call:
                    current += call["ctx"]
    if current:
        turns.append(current)
    reread = dict.fromkeys(FAMILIES, 0)
    for call in calls:
        reread[call["family"]] += call["ctx"]
    return {
        "session": Path(path).stem,
        "calls": len(calls),
        "final_context": calls[-1]["ctx"] if calls else 0,
        "peak_context": max((c["ctx"] for c in calls), default=0),
        "reread": reread,
        "output": sum(c["output"] for c in calls),
        "notes": notes,
        "dispatches": dispatches,
        "turn_reread": turns,
    }


def _percentile75(values):
    if len(values) < 2:
        return None
    return statistics.quantiles(values, n=4, method="inclusive")[2]


def usage_report(rows, min_calls):
    qualifying = [r for r in rows if r["calls"] >= min_calls]
    total_reread = dict.fromkeys(FAMILIES, 0)
    notes = dict.fromkeys(NOTE_KINDS.values(), 0)
    dispatches = {}
    for r in rows:
        for fam in FAMILIES:
            total_reread[fam] += r["reread"][fam]
        for kind, n in r["notes"].items():
            notes[kind] += n
        for kind, n in r["dispatches"].items():
            dispatches[kind] = dispatches.get(kind, 0) + n
    suggestions = []
    if len(qualifying) >= 3:
        median = int(statistics.median(r["final_context"] for r in qualifying))
        value = max(30000, median // 10000 * 10000)
        suggestions.append(
            {
                "key": "context_nudge_tokens",
                "value": value,
                "reason": f"median final context {median} over {len(qualifying)} sessions with >= {min_calls} calls",
            }
        )
        turns = [t for r in qualifying for t in r["turn_reread"]]
        p75 = _percentile75(turns)
        # The profile only tightens the turn budget: a value above the shipped default would mirror the habit
        # the note is there to change.
        if p75 and 10000 <= int(p75) < _turn_nudge_default():
            suggestions.append(
                {
                    "key": "turn_nudge_tokens",
                    "value": int(p75) // 10000 * 10000,
                    "reason": f"75th percentile of re-read tokens per turn over {len(turns)} turns",
                }
            )
        grand = sum(total_reread.values())
        helpers = dispatches.get("worker", 0) + dispatches.get("implementer", 0)
        if grand and total_reread["opus"] / grand > 0.5 and helpers < len(rows):
            suggestions.append(
                {
                    "key": "opus_edit_nudge",
                    "value": 2,
                    "reason": f"Opus is {total_reread['opus'] * 100 // grand}% of re-read tokens, "
                    f"{helpers} worker/implementer dispatches in {len(rows)} sessions",
                }
            )
    return {
        "sessions": rows,
        "qualifying": len(qualifying),
        "totals": {
            "calls": sum(r["calls"] for r in rows),
            "output": sum(r["output"] for r in rows),
            "reread": total_reread,
            "notes": notes,
            "dispatches": dispatches,
        },
        "enough_data": len(qualifying) >= 3,
        "suggestions": suggestions,
    }


def _harness_dir():
    return Path.home() / ".claude" / "harness"


def _read_json_object(path):
    """The JSON object in path ({} when absent); None when the file is not a valid JSON object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(target, data):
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


def cmd_learning(args):
    config = _harness_dir() / "config.json"
    data = _read_json_object(config)
    if data is None:
        print(f"{config} is not a valid JSON object; fix or remove it, then try again")
        return 1
    if args.state in ("on", "off"):
        data["self_learning"] = args.state == "on"
        _write_json_atomic(config, data)
    enabled = data.get("self_learning", True) is not False
    last = _read_json_object(_harness_dir() / "state" / "self-learning.json") or {}
    stamp = last.get("last_run")
    when = (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
        else "never"
    )
    print(f"self-learning: {'on' if enabled else 'off'}; last usage review: {when}")
    return 0


def _record_run():
    target = _harness_dir() / "state" / "self-learning.json"
    data = _read_json_object(target) or {}
    data["last_run"] = time.time()
    _write_json_atomic(target, data)


def _k(n):
    return f"{n / 1000:.0f}k"


def render_report(report, days, min_calls):
    rows, tot = report["sessions"], report["totals"]
    out = [f"# Usage profile (last {days} days, {len(rows)} sessions)", ""]
    out += ["| session | calls | final ctx | peak ctx | re-read | output |", "|---|---|---|---|---|---|"]
    for r in rows[-20:]:
        out.append(
            f"| {r['session'][:8]} | {r['calls']} | {_k(r['final_context'])} | {_k(r['peak_context'])} "
            f"| {_k(sum(r['reread'].values()))} | {_k(r['output'])} |"
        )
    if len(rows) > 20:
        out.append(f"(showing the latest 20 of {len(rows)})")
    out += ["", "## Totals", f"- calls {tot['calls']}, output {_k(tot['output'])}"]
    out.append("- re-read tokens: " + ", ".join(f"{f} {_k(tot['reread'][f])}" for f in FAMILIES))
    out.append("- harness notes: " + ", ".join(f"{k} {v}" for k, v in tot["notes"].items()))
    disp = ", ".join(f"{k} {v}" for k, v in sorted(tot["dispatches"].items())) or "none"
    out += [f"- subagent dispatches: {disp}", "", "## Suggested harness.json values"]
    if not report["enough_data"]:
        out.append(f"not enough data ({report['qualifying']} sessions with >= {min_calls} calls, need 3)")
    for s in report["suggestions"]:
        out.append(f"- {s['key']}: {s['value']} ({s['reason']})")
    if report["enough_data"] and not any(s["key"] == "opus_edit_nudge" for s in report["suggestions"]):
        out.append("- opus_edit_nudge: no change (Opus share or helper use does not call for it)")
    return "\n".join(out) + "\n"


def cmd_usage(args):
    pdir = project_dir(args.cwd)
    if pdir is None:
        print(f"no Claude Code project folder found for {args.cwd}")
        return 1
    cutoff = time.time() - args.days * 86400
    paths = sorted((p for p in pdir.glob("*.jsonl") if p.stat().st_mtime >= cutoff), key=lambda p: p.stat().st_mtime)
    rows = [session_usage(p) for p in paths]
    report = usage_report(rows, args.min_calls)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(render_report(report, args.days, args.min_calls))
    if not args.no_record:
        _record_run()
    return 0


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def _short(value, limit):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + " ..."


def cmd_extract(args):
    lines = []
    with open(args.transcript, encoding="utf-8") as fh:
        for raw in fh:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            message = entry.get("message") or {}
            role = message.get("role") or entry.get("type")
            if role not in ("user", "assistant"):
                continue
            for block in _blocks(message.get("content")):
                kind = block.get("type")
                if kind == "text" and block.get("text", "").strip():
                    lines.append(f"[{role}] {_short(block['text'], 1500)}")
                elif kind == "tool_use":
                    lines.append(f"[tool_call {block.get('name')}] {_short(block.get('input', {}), 400)}")
                elif kind == "tool_result":
                    result = block.get("content")
                    if isinstance(result, list):
                        result = " ".join(b.get("text", "") for b in result if isinstance(b, dict))
                    tag = "tool_error" if block.get("is_error") else "tool_result"
                    limit = 800 if block.get("is_error") else 200
                    lines.append(f"[{tag}] {_short(result or '', limit)}")
    text = "\n".join(lines) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"{len(lines)} events -> {args.output}")
    else:
        sys.stdout.write(text)
    return 0


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else "absent"


def cmd_sha(args):
    print(sha(args.file))
    return 0


def cmd_write(args):
    current = sha(args.file)
    if current != args.expect:
        print(
            f"conflict: {args.file} changed (expected {args.expect}, now {current}). Re-read it, redo the edit, retry."
        )
        return 3
    target = Path(args.file)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(Path(getattr(args, "from")).read_bytes())
    os.replace(tmp, target)
    print(f"written {target} ({sha(target)})")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("paths")
    p.add_argument("--cwd", default=os.getcwd())
    p.set_defaults(func=cmd_paths)
    p = sub.add_parser("sessions")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--days", type=int, default=14)
    p.set_defaults(func=cmd_sessions)
    p = sub.add_parser("usage")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--min-calls", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-record", action="store_true", help="do not record the run time")
    p.set_defaults(func=cmd_usage)
    p = sub.add_parser("learning")
    p.add_argument("state", choices=("on", "off", "status"))
    p.set_defaults(func=cmd_learning)
    p = sub.add_parser("extract")
    p.add_argument("transcript")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_extract)
    p = sub.add_parser("sha")
    p.add_argument("file")
    p.set_defaults(func=cmd_sha)
    p = sub.add_parser("write")
    p.add_argument("file")
    p.add_argument("--expect", required=True)
    p.add_argument("--from", required=True)
    p.set_defaults(func=cmd_write)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
