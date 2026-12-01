"""Test double for `claude -p` used by the graph runner tests (lives in tests/ only).

It does what a node session plus the harness hooks would leave behind, without a model:
  unit prompt   writes <unit's first folder>/<unit>.txt (round number inside), records the dispatch and
                the unit's subagent_done event, and moves the phase to EXECUTE like the dispatch hook
  judge prompt  takes the next verdict from FAKE_VERDICTS (a JSON list file) and stores it the way the
                judge's SubagentStop hook does (harness_workflow.capture_judge)
  FAKE_EXTRA    "UNIT|relative/path|hexbytes;..." extra files (raw bytes) written by that unit's node
  FAKE_REMOVE   "UNIT|relative/path;..." files deleted by that unit's node
  FAKE_LINK     "UNIT|relative/path|target;..." symlinks created by that unit's node
  FAKE_SLEEP   seconds a unit node sleeps (with a sleeping child process) before it finishes
  FAKE_REFUSE   any non-judge prompt does nothing, as when the usage guard refuses the dispatch
  FAKE_SUMMARY  result text of a unit node (default "UNIT: <id> DONE")
  FAKE_LOGGED_OUT  every call answers with the logged-out result (401, "Please run /login")
The prompt "Reply with OK" (the login check of `enable`) answers with a single OK result.
It prints a stream-json session: init, one rate_limit_event (FAKE_UTILIZATION, default 0.5 of the 5-hour
window) and a result. Every call is appended to FAKE_CALLS as {"cwd", "argv"}.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent / "claude" / "hooks"
sys.path.insert(0, str(HOOKS))
import harness_workflow as workflow  # noqa: E402


LOGGED_OUT_TEXT = (
    'API Error: 401 {"type":"error","error":{"type":"authentication_error",'
    '"message":"OAuth access token is invalid."},"request_id":"req_x"} · Please run /login'
)


def emit(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def unit_folder(unit):
    glob = unit["paths"][0]
    return glob.split("*", 1)[0].rstrip("/") or "."


def main(argv):
    prompt = argv[argv.index("-p") + 1]
    cwd = Path.cwd()
    calls = os.environ.get("FAKE_CALLS")
    if calls:
        with open(calls, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"cwd": str(cwd), "argv": argv}) + "\n")
    if os.environ.get("FAKE_LOGGED_OUT"):
        emit({"type": "system", "subtype": "init"})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": LOGGED_OUT_TEXT})
        return 1 if "--output-format" in argv and argv[argv.index("--output-format") + 1] == "json" else 0
    if prompt == "Reply with OK":
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "OK"})
        return 0
    paths = workflow.Paths(cwd)
    emit({"type": "system", "subtype": "init"})
    utilization = float(os.environ.get("FAKE_UTILIZATION", "0.5"))
    emit(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "rateLimitType": "five_hour",
                "resetsAt": int(time.time()) + 3600,
                "unifiedWindows": {
                    "five_hour": {"utilization": utilization, "resetsAt": int(time.time()) + 3600, "status": "allowed"},
                    "seven_day": {"utilization": 0.2, "resetsAt": int(time.time()) + 86400, "status": "allowed"},
                },
            },
        }
    )
    if 'subagent_type "judge"' in prompt:
        queue_file = Path(os.environ["FAKE_VERDICTS"])
        queue = json.loads(queue_file.read_text(encoding="utf-8"))
        verdict = queue.pop(0)
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        workflow.capture_judge(paths, verdict, "review")
        text = verdict
    elif os.environ.get("FAKE_REFUSE"):
        text = "The Agent call was refused: Harness usage guard (WRAP-UP)."
    else:
        unit_id = re.search(r"UNIT: (\w+)", prompt).group(1)
        round_match = re.search(r"ROUND: (\d+)", prompt)
        round_no = int(round_match.group(1)) if round_match else 1
        unit = {u["id"]: u for u in workflow.parse_units(paths)}[unit_id]
        target = cwd / unit_folder(unit) / f"{unit_id}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{unit_id} round {round_no}\n", encoding="utf-8")
        for spec in filter(None, os.environ.get("FAKE_EXTRA", "").split(";")):
            owner, rel, content = spec.split("|", 2)
            if owner == unit_id:
                extra = cwd / rel
                extra.parent.mkdir(parents=True, exist_ok=True)
                extra.write_bytes(bytes.fromhex(content))
        for spec in filter(None, os.environ.get("FAKE_REMOVE", "").split(";")):
            owner, rel = spec.split("|", 1)
            if owner == unit_id:
                (cwd / rel).unlink()
        for spec in filter(None, os.environ.get("FAKE_LINK", "").split(";")):
            owner, rel, link_target = spec.split("|", 2)
            if owner == unit_id:
                (cwd / rel).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(link_target, cwd / rel)
        sleep = float(os.environ.get("FAKE_SLEEP", "0"))
        if sleep:
            subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({sleep})"])
            time.sleep(sleep)
        if workflow.current_phase(paths) in (None, "CONTRACT"):
            workflow.set_phase(paths, "EXECUTE", f"{unit_id} dispatched")
        workflow.log_event(paths, "dispatch", agent_type="implementer", unit=unit_id, model=unit["model"], round=round_no)
        workflow.log_event(paths, "subagent_done", agent_type="implementer", unit=unit_id, model=unit["model"])
        text = os.environ.get("FAKE_SUMMARY") or f"UNIT: {unit_id} DONE"
    emit(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": text,
            "total_cost_usd": 0.01,
            "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 100}},
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
