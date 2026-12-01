#!/usr/bin/env python3
"""Token usage from Claude Code transcripts (JSONL).

Hooks import last_call and turn_stats to read the context size and the API calls of the running session.
Run as a script, it prints one block per session of a project: API calls, context size, cache traffic,
output and single-tool calls, with the session's subagent transcripts listed below it.
"""

import argparse
import json
import os
import re
import statistics
import sys
from pathlib import Path

TAIL_BYTES = 1_048_576
SYNTHETIC_MODEL = "<synthetic>"
TOTAL_FIELDS = ("calls", "input", "cache_write", "cache_read", "output")


# ---------------------------------------------------------------- reading
def _lines(handle, tail_bytes):
    """The lines of an open binary file; with tail_bytes only those of its last tail_bytes bytes."""
    if tail_bytes is None:
        return handle
    size = handle.seek(0, os.SEEK_END)
    start = max(size - max(tail_bytes, 0), 0)
    handle.seek(max(start - 1, 0))
    data = handle.read()
    if start > 0:
        # data[0] is the byte just before the window: unless it ends a line, the window starts inside one.
        before, data = data[:1], data[1:]
        if before != b"\n":
            data = data.partition(b"\n")[2]
    return data.split(b"\n")


def read_entries(path, tail_bytes=None):
    """Yield the JSON objects of a transcript, one per line; lines that are not JSON objects are skipped.

    With tail_bytes only the last tail_bytes bytes are read and the first line of that window is dropped when
    the window starts inside it. A missing or unreadable file yields nothing.
    """
    if not path:
        return
    try:
        with open(os.path.expanduser(str(path)), "rb") as handle:
            for line in _lines(handle, tail_bytes):
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict):
                    yield entry
    except (OSError, ValueError):
        return


# ---------------------------------------------------------------- parsing
def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_prompt(entry):
    """True for a user entry the person typed: not tool output, hook feedback or a task notification."""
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
        blocks = [block for block in content if isinstance(block, dict)]
        return bool(blocks) and not any(block.get("type") == "tool_result" for block in blocks)
    return False


def _add_call(calls, by_id, message):
    """Record one assistant entry. Usage counts once per message id (first entry); tool_use blocks count in all."""
    if not isinstance(message, dict):
        return
    blocks = message.get("content")
    blocks = blocks if isinstance(blocks, list) else []
    tools = sum(1 for block in blocks if isinstance(block, dict) and block.get("type") == "tool_use")
    key = message.get("id")
    key = key if isinstance(key, str) and key else None
    known = by_id.get(key) if key else None
    if known is not None:
        known["tools"] += tools
        return
    usage = message.get("usage")
    model = message.get("model")
    if not isinstance(usage, dict) or model == SYNTHETIC_MODEL:
        return
    call = {
        "model": model if isinstance(model, str) and model else None,
        "input": _int(usage.get("input_tokens")),
        "cache_write": _int(usage.get("cache_creation_input_tokens")),
        "cache_read": _int(usage.get("cache_read_input_tokens")),
        "output": _int(usage.get("output_tokens")),
        "tools": tools,
    }
    call["ctx"] = call["input"] + call["cache_write"] + call["cache_read"]
    calls.append(call)
    if key:
        by_id[key] = call


def _scan(entries):
    """One pass over transcript entries: (API calls, index of the first call after the last prompt, title, date)."""
    calls = []
    by_id = {}
    turn_start = 0
    title = None
    started = None
    for entry in entries:
        stamp = entry.get("timestamp")
        if started is None and isinstance(stamp, str) and stamp:
            started = stamp[:10]
        kind = entry.get("type")
        if kind == "custom-title":
            name = entry.get("customTitle")
            if isinstance(name, str) and name.strip():
                title = name.strip()
        elif kind == "user":
            if _is_prompt(entry):
                turn_start = len(calls)
        elif kind == "assistant":
            _add_call(calls, by_id, entry.get("message"))
    return calls, turn_start, title, started


def last_call(transcript_path, tail_bytes=TAIL_BYTES):
    """Model, context size and output tokens of the last API call in the tail of a transcript, or None."""
    calls = _scan(read_entries(transcript_path, tail_bytes))[0]
    if not calls:
        return None
    last = calls[-1]
    return {"model": last["model"], "ctx": last["ctx"], "output": last["output"]}


def turn_stats(transcript_path, tail_bytes=TAIL_BYTES):
    """The API calls since the last real user prompt in the tail (all of the tail when it has no prompt).

    Tool results, hook feedback and task notifications are not prompts. ctx_sum adds up the context of every
    call, last_ctx and model describe the last one.
    """
    calls, turn_start = _scan(read_entries(transcript_path, tail_bytes))[:2]
    turn = calls[turn_start:]
    if not turn:
        return {"calls": 0, "ctx_sum": 0, "last_ctx": 0, "model": None}
    return {
        "calls": len(turn),
        "ctx_sum": sum(call["ctx"] for call in turn),
        "last_ctx": turn[-1]["ctx"],
        "model": turn[-1]["model"],
    }


# ---------------------------------------------------------------- sessions
def project_slug(path):
    """The folder name Claude Code uses for a project under the projects root."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(os.path.expanduser(str(path))))


def _projects_root(projects_root):
    if projects_root:
        return Path(os.path.expanduser(str(projects_root)))
    return Path(os.path.expanduser("~")) / ".claude" / "projects"


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _jsonl_files(folder):
    try:
        return [path for path in folder.glob("*.jsonl") if path.is_file()]
    except OSError:
        return []


def session_files(project_dir, projects_root=None):
    """The main transcripts of a project, newest first."""
    folder = _projects_root(projects_root) / project_slug(project_dir)
    return sorted(_jsonl_files(folder), key=lambda path: (_mtime(path), path.name), reverse=True)


def _subagent_files(path):
    if not path:
        return []
    text = str(path)
    stem = text[: -len(".jsonl")] if text.endswith(".jsonl") else text
    return sorted(_jsonl_files(Path(stem) / "subagents"), key=lambda sub: (_mtime(sub), sub.name))


def _summary(path):
    calls, _, title, started = _scan(read_entries(path))
    models = {}
    for call in calls:
        total = models.setdefault(call["model"] or "unknown", dict.fromkeys(TOTAL_FIELDS, 0))
        total["calls"] += 1
        for field in TOTAL_FIELDS[1:]:
            total[field] += call[field]
    contexts = [call["ctx"] for call in calls]
    return {
        "title": title,
        "started": started,
        "models": models,
        "first_ctx": contexts[0] if contexts else 0,
        "median_ctx": statistics.median(contexts) if contexts else 0,
        "max_ctx": max(contexts, default=0),
        "calls": len(calls),
        "single_tool_calls": sum(1 for call in calls if call["tools"] == 1),
        "subagents": [],
    }


def summarize(path):
    """Totals of one transcript per model, context statistics and the summaries of its subagent transcripts.

    Each API call counts once however many entries it spans. Subagents are read one level deep, from
    <transcript without .jsonl>/subagents/*.jsonl.
    """
    result = _summary(path)
    result["subagents"] = [_summary(sub) for sub in _subagent_files(path)]
    return result


# ---------------------------------------------------------------- report
def fmt(value):
    """A token count for the report: 812, 12.3k, 5.99M."""
    if value < 1000:
        return str(int(value))
    if value < 999_950:
        return f"{value / 1000:.1f}k"
    return f"{value / 1_000_000:.2f}M"


def _by_calls(models):
    return sorted(models.items(), key=lambda item: (-item[1]["calls"], item[0]))


def _traffic(total):
    read, write, output = fmt(total["cache_read"]), fmt(total["cache_write"]), fmt(total["output"])
    return f"cache_read {read}  cache_write {write}  output {output}"


def _session_lines(session_id, summary):
    title = " ".join((summary["title"] or "(no title)").split())
    lines = [f"{session_id[:8]}  {summary['started'] or '-'}  {title}"]
    models = _by_calls(summary["models"])
    first, median, biggest = fmt(summary["first_ctx"]), fmt(summary["median_ctx"]), fmt(summary["max_ctx"])
    shape = f"ctx first {first} median {median} max {biggest}"
    single = f"single-tool {summary['single_tool_calls']}/{summary['calls']}"
    if not models:
        lines.append("  no API calls")
    elif len(models) == 1:
        name, total = models[0]
        lines.append(f"  {name}  calls {total['calls']}  {shape}  {_traffic(total)}  {single}")
    else:
        lines += [f"  {name}  calls {total['calls']}  {_traffic(total)}" for name, total in models]
        lines.append(f"  all  calls {summary['calls']}  {shape}  {single}")
    for sub in summary["subagents"]:
        for name, total in _by_calls(sub["models"]):
            lines.append(f"  sub {name}  calls {total['calls']}  {_traffic(total)}")
    return lines


def _total_lines(summaries):
    totals = {}
    for summary in summaries:
        for part in [summary, *summary["subagents"]]:
            for name, total in part["models"].items():
                bucket = totals.setdefault(name, dict.fromkeys(TOTAL_FIELDS, 0))
                for field in TOTAL_FIELDS:
                    bucket[field] += total[field]
    return [f"total  {name}  calls {total['calls']}  {_traffic(total)}" for name, total in _by_calls(totals)]


def _parser():
    parser = argparse.ArgumentParser(
        description="Report API calls, context size, cache traffic and output per session of a project."
    )
    parser.add_argument("--project", help="project directory (default: the current directory)")
    parser.add_argument("--last", type=int, default=5, help="how many of the newest sessions to show (default 5)")
    parser.add_argument("--session", help="show the sessions whose id starts with this")
    parser.add_argument(
        "--projects-root", help="folder with the per-project transcript folders (default ~/.claude/projects)"
    )
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.last < 1:
        parser.error("--last must be at least 1")
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="replace")
    project = args.project or os.getcwd()
    files = session_files(project, args.projects_root)
    if args.session:
        wanted = args.session[: -len(".jsonl")] if args.session.endswith(".jsonl") else args.session
        files = [path for path in files if path.stem.startswith(wanted)]
    files = files[: args.last]
    if not files:
        folder = _projects_root(args.projects_root) / project_slug(project)
        what = f"for session {args.session} " if args.session else ""
        print(f"harness_usage: no transcript {what}in {folder}", file=sys.stderr)
        return 1
    summaries = [(path.stem, summarize(path)) for path in files]
    lines = []
    for session_id, summary in summaries:
        lines += _session_lines(session_id, summary)
    totals = _total_lines([summary for _, summary in summaries])
    if totals:
        lines += ["", *totals]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
