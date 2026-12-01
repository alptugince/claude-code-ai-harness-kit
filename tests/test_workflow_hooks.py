"""Tests for the workflow hooks: context, turn and plan notes, agent pins, the review flow and the installer.

Every test runs in a Sandbox. The hooks run as subprocesses with the sandbox's home and project; the in-process
calls see the same environment and state folder, so the real ~/.claude is never read or written. install.py runs
only in a process that first checks that its home folder is the sandbox's.
"""

import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

# Works under `unittest discover -s tests`, `python -m unittest tests.test_workflow_hooks` and the file itself.
sys.path.insert(0, str(Path(__file__).resolve().parent))
hookkit = importlib.import_module("hookkit")  # also puts claude/hooks on sys.path
common = importlib.import_module("harness_common")
workflow = importlib.import_module("harness_workflow")
Sandbox = hookkit.Sandbox
Transcript = hookkit.Transcript

ROOT = Path(__file__).resolve().parent.parent
REAL_HOME = Path.home().resolve()
SESSION = "s1"
WORKFLOW = "harness_workflow.py"
MATCHER = "Edit|Write|MultiEdit|Agent|Task|Bash|PowerShell|Read|Grep|Glob|ExitPlanMode"

CONTEXT_NOTE = (
    "Harness: this conversation's context is ~{k}k tokens and every model call re-reads all of it. "
    "If this prompt starts a new, unrelated task, offer to continue it in a fresh session (update PROGRESS.md "
    "first when it exists); if it continues the current task, carry on."
)
TURN_NOTE = (
    "Harness: this turn has re-read ~{k}k tokens of context over {calls} model calls (every call re-reads the "
    "whole context). If implementation steps remain (code edits, run/test/fix or screenshot loops, bulk reading), "
    "hand them to a `worker` subagent (Sonnet, starts near 8k context) with a precise brief and check its report; "
    "keep design decisions and critical code here."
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
WORKER_MODEL_DENY = (
    "Harness: the worker runs on sonnet (haiku for read-only summaries). "
    "Work that needs Opus stays in the main session."
)
WORKER_CONTRACT_DENY = (
    "Harness: during a contract, code is written by implementer units and documents by doc-writer units "
    "(contract skill)."
)
REVIEWER_DENY = 'Harness: the reviewer agent runs on sonnet. Dispatch again with model: "sonnet" or no model.'
NO_GATE_NOTE = "This project has no .claude/gate.py, so units are not gated; run /bootstrap-harness first."
VALID_CONTRACT = (
    "# Contract\n## Goal\nShip the feature.\n\n## Work units\n### U1 | sonnet | Feature code\n"
    "paths: src/**\nwhy: routine code\n\n## Acceptance criteria\n- the tests pass - tests/\n"
)

# Runs install.py only when this process's home folder is the sandbox home given as the first argument.
INSTALL_RUNNER = """
import os, runpy, sys
from pathlib import Path
home, script = Path(sys.argv[1]).resolve(), sys.argv[2]
if Path.home().resolve() != home or Path(os.path.expanduser("~")).resolve() != home:
    sys.stderr.write(f"refusing to install: home is {Path.home()}, not the sandbox {home}\\n")
    sys.exit(3)
sys.argv = [script]
runpy.run_path(script, run_name="__main__")
"""


def lines(count, word="line"):
    """count numbered, non-blank lines; lines(n) starts with lines(m) for m < n, so rewrites only append."""
    return "".join(f"{word} {n}\n" for n in range(count))


def script_of(command):
    """The kit script a registered hook command runs: the harness_*.py word after the launcher."""
    return next(word for word in command.split() if re.fullmatch(r"harness_\w+\.py", word))


def load_installer():
    """install.py as a module; importing it only defines its tables and functions."""
    spec = importlib.util.spec_from_file_location("harness_kit_install", ROOT / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HookCase(unittest.TestCase):
    """A Sandbox per test, os.environ and the harness's home paths pointing into it, and a session transcript."""

    GIT = True

    def setUp(self):
        self.box = Sandbox(git=self.GIT).start()
        self.addCleanup(self.box.close)
        harness = self.box.home / ".claude" / "harness"
        for patcher in (
            mock.patch.dict(os.environ, self.box.env, clear=True),
            mock.patch.object(common, "STATE_DIR", harness / "state"),
            mock.patch.object(common, "USER_CONFIG", harness / "config.json"),
            mock.patch.object(common, "TRUST_FILE", harness / "trusted.json"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.project = self.box.project
        self.transcript = Transcript()
        self.transcript_path = self.box.root / "session.jsonl"
        self.transcript.save(self.transcript_path)

    # ---------------------------------------------------------------- events
    def hook(self, event, script=WORKFLOW):
        """Run a hook with the session transcript: (exit code, stdout, stderr)."""
        return self.box.run(script, {"transcript_path": str(self.transcript_path), **event})

    def prompt(self, text="next task", **event):
        """The person types a prompt: it goes into the transcript, then UserPromptSubmit runs."""
        self.transcript.prompt(text).save(self.transcript_path)
        return self.hook({"hook_event_name": "UserPromptSubmit", "prompt": text, **event})

    def calls(self, count, ctx, model="claude-opus-5-5"):
        """count model calls with one answered tool each, every one at ctx tokens of context."""
        for _ in range(count):
            self.transcript.call(model=model, ctx=ctx).tool_result()
        self.transcript.save(self.transcript_path)

    def post(self, tool="Bash", tool_input=None, **event):
        """PostToolUse of a main-session tool unless event says otherwise (agent_id for a subagent)."""
        event = {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": tool_input or {}, **event}
        return self.hook(event)

    def dispatch(self, subagent_type, model=None, **event):
        """PreToolUse of an Agent call for subagent_type, with model only when given."""
        tool_input = {"subagent_type": subagent_type, "description": "task", "prompt": "Goal: check the change."}
        if model:
            tool_input["model"] = model
        return self.hook({"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": tool_input, **event})

    def subagent_stop(self, agent_type, agent_id="a1"):
        event = {
            "hook_event_name": "SubagentStop",
            "agent_type": agent_type,
            "agent_id": agent_id,
            "last_assistant_message": "No blocking findings.",
        }
        return self.hook(event)

    def stop(self):
        return self.hook({"hook_event_name": "Stop", "permission_mode": "default"}, script="harness_stop_gate.py")

    def start_contract(self, text="# Contract\n"):
        return self.box.write(".claude/state/contract.md", text)

    def review_state(self):
        return common.review_state_load(SESSION)

    # ---------------------------------------------------------------- assertions
    def assert_quiet(self, result):
        self.assertEqual(result, (0, "", ""))

    def assert_note(self, result, text):
        """stdout is exactly one JSON object that adds text as context after the tool."""
        code, out, err = result
        self.assertEqual((code, err), (0, ""))
        self.assertNotEqual(out, "", "the hook printed no note")
        expected = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        self.assertEqual(json.loads(out), expected)

    def assert_denied(self, result, reason):
        code, out, err = result
        self.assertEqual((code, err), (0, ""))
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        self.assertEqual(json.loads(out), {"hookSpecificOutput": decision})


class ContextNoteTest(HookCase):
    def test_note_once_per_band(self):
        self.assert_quiet(self.prompt("start"))
        self.calls(1, 160000)
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=160) + "\n", ""))
        self.calls(1, 170000)
        self.assert_quiet(self.prompt())
        self.calls(1, 310000)
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=310) + "\n", ""))
        self.calls(1, 100000)
        self.assert_quiet(self.prompt())

    def test_after_the_context_drops_the_next_climb_notes_again(self):
        self.calls(1, 160000)
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=160) + "\n", ""))
        self.calls(1, 30000)
        self.assert_quiet(self.prompt())
        self.calls(1, 155000)
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=155) + "\n", ""))

    def test_a_subagent_prompt_gets_no_note_and_sets_no_review_base(self):
        self.calls(1, 160000)
        self.assert_quiet(self.prompt(agent_id="a1"))
        self.assertIsNone(self.review_state()["base"])
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=160) + "\n", ""))

    def test_band_size_comes_from_the_config_and_zero_turns_the_note_off(self):
        self.box.write(".claude/harness.json", json.dumps({"context_nudge_tokens": 50000}))
        self.calls(1, 60000)
        self.assertEqual(self.prompt(), (0, CONTEXT_NOTE.format(k=60) + "\n", ""))
        self.box.write(".claude/harness.json", json.dumps({"context_nudge_tokens": 0}))
        self.calls(1, 400000)
        self.assert_quiet(self.prompt())

    def test_the_prompt_flag_still_prints_after_the_note(self):
        self.calls(1, 160000)
        code, out, err = self.prompt("--sonnet build the feature")
        self.assertEqual((code, err), (0, ""))
        note, flag = out.splitlines()
        self.assertEqual(note, CONTEXT_NOTE.format(k=160))
        self.assertTrue(flag.startswith("Harness: the user forced every code unit of this task onto sonnet"), flag)

    def test_the_note_state_has_its_own_file_and_the_session_state_is_not_written(self):
        self.calls(1, 160000)
        self.prompt()
        self.assertEqual(common.load_state(f"{SESSION}-nudge")["ctx_band"], 2)
        self.assertFalse((common.STATE_DIR / f"{SESSION}.json").exists())


class UnreadableTranscriptTest(HookCase):
    def test_a_missing_garbled_or_unreadable_transcript_means_no_note_and_no_error(self):
        garbled = self.box.root / "garbled.jsonl"
        garbled.write_text('not json\n{"type": "assistant", "message": [1]}\n[1, 2]\n', encoding="utf-8")
        for path in (None, self.box.root / "missing.jsonl", garbled, self.box.root):
            with self.subTest(path=path):
                events = [
                    {"hook_event_name": "UserPromptSubmit", "prompt": "next"},
                    {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {}},
                    {"hook_event_name": "PostToolUse", "tool_name": "ExitPlanMode", "tool_input": {}},
                ]
                for event in events:
                    self.assert_quiet(self.box.run(WORKFLOW, {**event, "transcript_path": path and str(path)}))


class TurnNoteTest(HookCase):
    def setUp(self):
        super().setUp()
        self.box.write(".claude/harness.json", json.dumps({"context_nudge_tokens": 0}))
        self.assert_quiet(self.prompt("start"))

    def test_note_once_per_turn_and_again_in_the_next_turn(self):
        self.calls(4, 70000)
        self.assert_note(self.post("Bash"), TURN_NOTE.format(calls=4, k=280))
        self.calls(1, 71000)
        self.assert_quiet(self.post("Read"))
        self.assert_quiet(self.prompt())
        self.calls(1, 72000)
        self.assert_quiet(self.post("Grep"))
        self.calls(3, 72000)
        self.assert_note(self.post("Glob"), TURN_NOTE.format(calls=4, k=288))

    def test_a_cheap_turn_is_not_long_however_many_calls(self):
        self.calls(40, 6000)
        self.assert_quiet(self.post("Edit", {"file_path": str(self.project / "src" / "app.py")}))
        self.calls(3, 80000)
        self.assert_note(self.post("PowerShell"), TURN_NOTE.format(calls=43, k=480))

    def test_the_note_comes_at_exactly_the_token_limit(self):
        self.calls(20, 12499)
        self.assert_quiet(self.post())
        self.calls(1, 20)
        self.assert_note(self.post("Task", {"subagent_type": "worker"}), TURN_NOTE.format(calls=21, k=250))

    def test_a_subagent_gets_no_note_and_leaves_the_turn_note_to_the_main_session(self):
        self.calls(4, 70000)
        self.assert_quiet(self.post(agent_id="a1", agent_type="worker"))
        written = {"file_path": str(self.project / "a.py"), "content": "x = 1\n"}
        self.assert_note(self.post("Write", written), TURN_NOTE.format(calls=4, k=280))

    def test_no_note_during_a_contract(self):
        self.calls(4, 70000)
        contract = self.start_contract()
        self.assert_quiet(self.post())
        os.remove(contract)
        self.assert_note(self.post("Agent", {"subagent_type": "explorer"}), TURN_NOTE.format(calls=4, k=280))

    def test_tools_outside_the_list_get_no_note(self):
        self.calls(4, 70000)
        self.assert_quiet(self.post("WebFetch"))
        self.assert_note(self.post("MultiEdit"), TURN_NOTE.format(calls=4, k=280))

    def test_the_limit_comes_from_the_config_and_zero_turns_the_note_off(self):
        self.box.write(".claude/harness.json", json.dumps({"turn_nudge_tokens": 5000, "context_nudge_tokens": 0}))
        self.calls(3, 2000)
        self.assert_note(self.post(), TURN_NOTE.format(calls=3, k=6))
        self.assert_quiet(self.prompt())
        self.box.write(".claude/harness.json", json.dumps({"turn_nudge_tokens": 0, "context_nudge_tokens": 0}))
        self.calls(40, 90000)
        self.assert_quiet(self.post())

    def test_parallel_tool_hooks_give_the_note_exactly_once(self):
        self.calls(4, 70000)
        results = self.run_parallel([{"hook_event_name": "PostToolUse", "tool_name": "Read"}] * 4)
        self.assertEqual([(code, err) for code, _, err in results], [(0, "")] * 4)
        notes = [out for _, out, _ in results if out]
        self.assertEqual(len(notes), 1, results)
        self.assert_note((0, notes[0], ""), TURN_NOTE.format(calls=4, k=280))

    def run_parallel(self, events):
        """Start one hook process per event, hand every one its event, then collect (code, stdout, stderr)."""
        procs = []
        for event in events:
            payload = {
                "cwd": str(self.project),
                "session_id": SESSION,
                "transcript_path": str(self.transcript_path),
                "tool_input": {"file_path": str(self.project / "README.md")},
                **event,
            }
            proc = subprocess.Popen(
                [sys.executable, str(hookkit.HOOKS / WORKFLOW)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.project,
                env=self.box.env,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            procs.append((proc, json.dumps(payload)))
        for proc, payload in procs:
            proc.stdin.write(payload)
            proc.stdin.close()
        results = []
        for proc, _ in procs:
            out = proc.stdout.read()
            err = proc.stderr.read()
            proc.stdout.close()
            proc.stderr.close()
            results.append((proc.wait(timeout=120), out, err))
        return results


class PlanNoteTest(HookCase):
    def exit_plan(self, **event):
        return self.post("ExitPlanMode", {"plan": "1. Write the feature.\n2. Test it."}, **event)

    def test_note_when_the_session_runs_on_opus(self):
        self.prompt("plan the feature")
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_note(self.exit_plan(), PLAN_NOTE)

    def test_no_note_when_the_session_runs_on_sonnet(self):
        self.prompt("plan the feature")
        self.calls(1, 20000, model="claude-sonnet-5-5")
        self.assert_quiet(self.exit_plan())

    def test_a_long_turn_still_gets_only_the_plan_note(self):
        self.prompt("plan the feature")
        self.calls(20, 90000, model="claude-opus-5-5")
        self.assert_note(self.exit_plan(), PLAN_NOTE)

    def test_no_note_without_calls_in_a_subagent_or_during_a_contract(self):
        self.assert_quiet(self.exit_plan())
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.exit_plan(agent_id="a1"))
        self.start_contract()
        self.assert_quiet(self.exit_plan())


class EditNoteTest(HookCase):
    """An Opus main session's third project edit in a turn gets a note to hand the rest to a worker."""

    def setUp(self):
        super().setUp()
        self.assert_quiet(self.prompt("start"))

    run_parallel = TurnNoteTest.run_parallel

    def edit(self, rel="src/app.py", tool="Edit", **event):
        return self.post(tool, {"file_path": str(self.project / rel)}, **event)

    def test_third_edit_on_opus_notes_once_per_turn(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.edit("src/a.py"))
        self.assert_quiet(self.edit("src/b.py", "Write"))
        self.assert_note(self.edit("src/c.py", "MultiEdit"), EDIT_NOTE.format(n=3))
        self.assert_quiet(self.edit("src/d.py"))
        self.assert_quiet(self.prompt())
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.edit())
        self.assert_quiet(self.edit())
        self.assert_note(self.edit(), EDIT_NOTE.format(n=3))

    def test_no_note_on_sonnet(self):
        self.calls(1, 20000, model="claude-sonnet-5-5")
        for _ in range(4):
            self.assert_quiet(self.edit())

    def test_bookkeeping_and_outside_files_do_not_count(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.edit("PROGRESS.md"))
        self.assert_quiet(self.edit(".claude/notes.md"))
        self.assert_quiet(self.post("Edit", {"file_path": str(self.box.root / "elsewhere.py")}))
        self.assert_quiet(self.edit())
        self.assert_quiet(self.edit())
        self.assert_note(self.edit(), EDIT_NOTE.format(n=3))

    def test_no_note_in_a_subagent_or_during_a_contract(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        for _ in range(3):
            self.assert_quiet(self.edit(agent_id="a1", agent_type="worker"))
        self.start_contract()
        for _ in range(3):
            self.assert_quiet(self.edit())

    def test_the_limit_comes_from_the_config_and_zero_turns_it_off(self):
        self.box.write(".claude/harness.json", json.dumps({"opus_edit_nudge": 1}))
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_note(self.edit(), EDIT_NOTE.format(n=1))
        self.assert_quiet(self.prompt())
        self.box.write(".claude/harness.json", json.dumps({"opus_edit_nudge": 0}))
        for _ in range(4):
            self.assert_quiet(self.edit())

    def test_a_long_turn_gets_both_notes_in_one_object(self):
        self.calls(1, 20000)
        self.assert_quiet(self.edit())
        self.assert_quiet(self.edit())
        self.calls(8, 50000)
        expected = EDIT_NOTE.format(n=3) + " " + TURN_NOTE.format(calls=9, k=420)
        self.assert_note(self.edit(), expected)

    def test_parallel_edits_give_the_note_exactly_once(self):
        self.box.write(".claude/harness.json", json.dumps({"opus_edit_nudge": 1}))
        self.calls(1, 20000, model="claude-opus-5-5")
        events = [{"hook_event_name": "PostToolUse", "tool_name": "Edit"}] * 4
        results = self.run_parallel(events)
        self.assertEqual([(code, err) for code, _, err in results], [(0, "")] * 4)
        self.assertEqual(len([out for _, out, _ in results if out]), 1, results)

    def test_parallel_edits_after_prior_ones_count_all_and_note_once(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.edit())
        self.assert_quiet(self.edit())
        results = self.run_parallel([{"hook_event_name": "PostToolUse", "tool_name": "Edit"}] * 4)
        notes = [out for _, out, _ in results if out]
        self.assertEqual(len(notes), 1, results)
        self.assertEqual(len(common._state_path(SESSION, "-edits").read_text(encoding="utf-8").splitlines()), 6)
        self.assert_quiet(self.prompt())
        self.assertFalse(common._state_path(SESSION, "-edits").exists())
        self.assertFalse(common._state_path(SESSION, "-edit-note").exists())

    def test_a_backup_of_the_progress_file_counts(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        self.assert_quiet(self.edit("PROGRESS.md.bak"))
        self.assert_quiet(self.edit("PROGRESS.md.bak"))
        self.assert_note(self.edit("PROGRESS.md.bak"), EDIT_NOTE.format(n=3))

    def test_the_progress_file_is_exempt_in_any_letter_case_and_from_the_config(self):
        self.calls(1, 20000, model="claude-opus-5-5")
        for rel in ("progress.md", "Progress.MD", ".CLAUDE/x.md"):
            self.assert_quiet(self.edit(rel))
        self.box.write(".claude/harness.json", json.dumps({"progress_file": "NOTES.md", "opus_edit_nudge": 1}))
        self.assert_quiet(self.edit("notes.md"))
        self.assert_note(self.edit("PROGRESS.md"), EDIT_NOTE.format(n=1))


class SelfLearningTest(HookCase):
    """SessionStart offers the weekly /memory-dream review when it is due and self_learning is on."""

    LINE = "Self-learning is on: the weekly usage review is due. Offer the user to run /memory-dream now"

    def start(self, source="startup"):
        code, out, err = self.box.run("harness_progress.py", {"hook_event_name": "SessionStart", "source": source})
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_only_a_fresh_startup_gets_the_line(self):
        self.box.write("PROGRESS.md", "# Progress\nNext step: build it\n")
        for source in ("clear", "compact", "resume"):
            with self.subTest(source=source):
                self.assertNotIn(self.LINE, self.start(source))
        self.assertIn(self.LINE, self.start("startup"))

    def record(self, text):
        path = common.STATE_DIR / "self-learning.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_due_when_the_file_is_missing(self):
        context = self.start()
        self.assertEqual(context.count(self.LINE), 1)
        skills = (hookkit.HOOKS.parent / "skills").as_posix()
        self.assertIn(f"python {skills}/memory-dream/memory_tool.py learning off", context)

    def test_due_when_the_file_is_garbled_or_has_no_last_run(self):
        for text in ("{not json", "[1]", "{}", '{"last_run": "soon"}'):
            with self.subTest(text=text):
                self.record(text)
                self.assertIn(self.LINE, self.start())

    def test_not_due_within_the_days_and_due_after_them(self):
        self.record(json.dumps({"last_run": time.time() - 3 * 86400}))
        self.assertNotIn(self.LINE, self.start())
        self.record(json.dumps({"last_run": time.time() - 8 * 86400}))
        self.assertIn(self.LINE, self.start())
        self.box.write(".claude/harness.json", json.dumps({"self_learning_days": 20}))
        self.assertNotIn(self.LINE, self.start())

    def test_off_in_the_user_config_gives_no_line(self):
        common.USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        common.USER_CONFIG.write_text(json.dumps({"self_learning": False}), encoding="utf-8")
        self.assertNotIn(self.LINE, self.start())

    def test_the_line_comes_after_the_progress_file(self):
        self.box.write("PROGRESS.md", "# Progress\nNext step: build it\n")
        context = self.start()
        self.assertIn("Next step: build it", context)
        self.assertGreater(context.index(self.LINE), context.index("</progress>"))

    def test_a_project_config_cannot_set_self_learning(self):
        self.record(json.dumps({"last_run": time.time()}))
        self.box.write(".claude/harness.json", json.dumps({"self_learning": True, "self_learning_days": 0}))
        self.assertIn("self_learning", common.USER_ONLY_KEYS)
        self.assertIs(common.load_config(self.project)["self_learning"], True)
        common.USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        common.USER_CONFIG.write_text(json.dumps({"self_learning": False}), encoding="utf-8")
        self.box.write(".claude/harness.json", json.dumps({"self_learning": True}))
        self.assertIs(common.load_config(self.project)["self_learning"], False)
        self.assertNotIn(self.LINE, self.start())


class AgentPinTest(HookCase):
    def test_reviewer_runs_only_on_sonnet(self):
        self.assert_denied(self.dispatch("reviewer", "opus"), REVIEWER_DENY)
        self.assert_denied(self.dispatch("reviewer", "haiku"), REVIEWER_DENY)
        self.assertIsNone(self.review_state()["dispatch"])
        self.assert_quiet(self.dispatch("reviewer"))
        self.assert_quiet(self.dispatch("reviewer", "sonnet"))

    def test_worker_defaults_to_sonnet_and_allows_haiku(self):
        for model in (None, "sonnet", "haiku", "claude-haiku-5-0"):
            with self.subTest(model=model):
                self.assert_quiet(self.dispatch("worker", model))

    def test_worker_is_denied_opus(self):
        self.assert_denied(self.dispatch("worker", "opus"), WORKER_MODEL_DENY)

    def test_worker_is_denied_during_a_contract(self):
        self.start_contract(VALID_CONTRACT)
        for model in (None, "sonnet", "haiku", "opus"):
            with self.subTest(model=model):
                self.assert_denied(self.dispatch("worker", model), WORKER_CONTRACT_DENY)

    def test_defaults_and_pins_in_the_tables(self):
        self.assertEqual(workflow.FIXED_MODELS["reviewer"], "sonnet")
        self.assertEqual(workflow.DEFAULT_AGENT_MODELS["reviewer"], "sonnet")
        self.assertEqual(workflow.DEFAULT_AGENT_MODELS["worker"], "sonnet")
        self.assertNotIn("worker", workflow.FIXED_MODELS)


class SoloModelTest(HookCase):
    """Sonnet and Haiku sessions (solo_models) work alone; Opus sessions and sessions with no call yet delegate."""

    OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"

    def on(self, model):
        self.calls(1, 20000, model=model)

    def pre(self, tool, tool_input, **event):
        return self.hook({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, **event})

    def read_big_doc(self, **event):
        path = self.box.write("docs/spec.md", "word " * 5000)
        return self.pre("Read", {"file_path": str(path)}, **event)

    def write_big_doc(self, **event):
        return self.pre("Write", {"file_path": str(self.project / "docs/guide.md"), "content": lines(40)}, **event)

    def write_contract(self):
        tool_input = {"file_path": str(self.project / ".claude/state/contract.md"), "content": VALID_CONTRACT}
        return self.pre("Write", tool_input)

    def assert_denied_with(self, result, start):
        code, out, err = result
        self.assertEqual((code, err), (0, ""))
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.startswith(start), reason)

    def test_solo_model_matches_ids_and_families_from_the_config(self):
        cfg = {"solo_models": ["sonnet", "haiku"]}
        for model in (self.SONNET, self.HAIKU, "sonnet", "Haiku"):
            self.assertTrue(workflow.solo_model(model, cfg), model)
        for model in (self.OPUS, "claude-fable-5-1", None, ""):
            self.assertFalse(workflow.solo_model(model, cfg), model)
        self.assertFalse(workflow.solo_model(self.SONNET, {"solo_models": []}))
        self.assertEqual(common.load_config(self.project)["solo_models"], ["sonnet", "haiku"])

    def test_documents_are_read_and_written_directly_on_sonnet_and_haiku(self):
        for model in (self.SONNET, self.HAIKU):
            with self.subTest(model=model):
                self.on(model)
                self.assert_quiet(self.read_big_doc())
                self.assert_quiet(self.write_big_doc())

    def test_documents_go_to_subagents_on_opus_and_before_the_first_call(self):
        self.assert_denied_with(self.read_big_doc(), "Documents are read by the doc-reader subagent")
        self.on(self.OPUS)
        self.assert_denied_with(self.read_big_doc(), "Documents are read by the doc-reader subagent")
        self.assert_denied_with(self.write_big_doc(), "Documents are written by the doc-writer subagent")

    def test_an_empty_solo_models_list_delegates_on_every_model(self):
        self.box.write(".claude/harness.json", json.dumps({"solo_models": []}))
        self.on(self.SONNET)
        self.assert_denied_with(self.read_big_doc(), "Documents are read by the doc-reader subagent")

    def test_no_new_contract_on_sonnet_but_an_active_one_stays_editable(self):
        self.on(self.SONNET)
        self.assert_denied(self.write_contract(), workflow.CONTRACT_SOLO_DENY)
        self.start_contract(VALID_CONTRACT)
        self.assert_quiet(self.write_contract())

    def test_a_new_contract_on_opus(self):
        self.on(self.OPUS)
        self.assert_quiet(self.write_contract())

    def test_no_turn_note_on_sonnet(self):
        self.prompt("start")
        self.calls(3, 90000, model=self.SONNET)
        self.assert_quiet(self.post("Bash"))
        self.calls(1, 90000, model=self.OPUS)
        self.assert_note(self.post("Bash"), TURN_NOTE.format(calls=4, k=360))

    def test_no_review_check_on_sonnet_and_a_block_on_opus(self):
        self.prompt("start")
        self.box.write("src/app.py", lines(150))
        self.on(self.SONNET)
        self.assertEqual(self.stop(), (0, "", ""))
        self.on(self.OPUS)
        code, out, err = self.stop()
        self.assertEqual((code, out), (2, ""))
        self.assertIn('Agent(subagent_type="reviewer"', err)

    def test_subagents_keep_their_own_rules(self):
        self.on(self.SONNET)
        self.assert_quiet(self.read_big_doc(agent_id="a1", agent_type="worker"))
        event = {"agent_id": "a1", "transcript_path": str(self.transcript_path)}
        self.assertFalse(workflow.solo_session(event, {"solo_models": ["sonnet"]}))


class ReviewFlowTest(HookCase):
    def test_a_reviewer_run_moves_the_base_to_the_tree_it_reviewed(self):
        self.assert_quiet(self.prompt("build the feature"))
        self.assertEqual(self.review_state()["base"], common.diff_snapshot(self.project))
        self.box.write("src/app.py", lines(120))
        self.assert_quiet(self.dispatch("reviewer"))
        dispatched = self.review_state()["dispatch"]
        self.assertEqual(dispatched, common.diff_snapshot(self.project))
        self.assertEqual(dispatched["files"], {"src/app.py": 120})
        self.box.write("src/other.py", lines(40))
        self.assert_quiet(self.subagent_stop("reviewer"))
        state = self.review_state()
        self.assertEqual((state["base"], state["dispatch"], state["blocks"]), (dispatched, None, 0))
        self.assert_quiet(self.stop())
        self.box.write("src/other.py", lines(120))
        code, out, err = self.stop()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("1 files changed since the last review (120 added lines): src/other.py. Before", err)

    def test_changes_after_the_first_prompt_count_and_later_prompts_keep_the_base(self):
        self.assert_quiet(self.prompt("first"))
        base = self.review_state()["base"]
        self.box.write("src/app.py", lines(120))
        self.assert_quiet(self.prompt("second"))
        self.assertEqual(self.review_state()["base"], base)
        code, out, err = self.stop()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("(120 added lines): src/app.py.", err)

    def test_a_reviewer_without_a_recorded_dispatch_takes_the_current_tree(self):
        self.prompt("first")
        self.box.write("src/app.py", lines(120))
        self.assert_quiet(self.dispatch("reviewer", agent_id="a0", agent_type="worker"))
        self.assertIsNone(self.review_state()["dispatch"])
        self.assert_quiet(self.subagent_stop("reviewer"))
        self.assertEqual(self.review_state()["base"], common.diff_snapshot(self.project))
        self.assert_quiet(self.stop())

    def test_a_reviewer_stop_resets_the_blocks(self):
        self.prompt("first")
        self.box.write("src/app.py", lines(120))
        self.assertEqual(self.stop()[0], 2)
        self.assertEqual(self.review_state()["blocks"], 1)
        self.assert_quiet(self.subagent_stop("reviewer"))
        self.assertEqual(self.review_state()["blocks"], 0)
        self.assert_quiet(self.stop())


class NoGitReviewTest(HookCase):
    GIT = False

    def test_outside_a_git_work_tree_a_prompt_stores_no_review_state(self):
        self.assert_quiet(self.prompt("first"))
        self.assertFalse((common.STATE_DIR / f"{SESSION}-review.json").exists())


class ContractSaveTest(HookCase):
    def test_a_valid_contract_save_reports_its_notes_in_one_object(self):
        path = self.start_contract(VALID_CONTRACT)
        self.calls(15, 70000)
        self.assert_note(self.post("Write", {"file_path": str(path), "content": VALID_CONTRACT}), NO_GATE_NOTE)

    def test_an_invalid_contract_save_exits_2(self):
        path = self.start_contract()
        code, out, err = self.post("Edit", {"file_path": str(path)})
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("Contract saved but invalid; fix it:\n"), err)

    def test_reading_the_contract_is_not_saving_it(self):
        path = self.start_contract(VALID_CONTRACT)
        halted = self.box.write(".claude/state/halted.md", "# Harness halted\n")
        self.assert_quiet(self.post("Read", {"file_path": str(path)}))
        self.assertTrue(halted.exists())
        self.assert_note(self.post("MultiEdit", {"file_path": str(path), "edits": []}), NO_GATE_NOTE)
        self.assertFalse(halted.exists())


class InstallTest(unittest.TestCase):
    """install.py in user scope, inside a sandbox home; the real ~/.claude is never touched."""

    def setUp(self):
        self.box = Sandbox(git=False).start()
        self.addCleanup(self.box.close)
        self.claude = self.box.home / ".claude"
        self.assertFalse(common.is_inside(self.box.home, REAL_HOME / ".claude"))
        self.assertNotEqual(self.box.home.resolve(), REAL_HOME)
        self.installer = load_installer()

    def install(self):
        proc = subprocess.run(
            [sys.executable, "-c", INSTALL_RUNNER, str(self.box.home), str(ROOT / "install.py")],
            cwd=self.box.root,
            env=self.box.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"Installed into {self.claude}", proc.stdout)

    def settings(self):
        return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))

    @staticmethod
    def workflow_entries(settings, event="PostToolUse"):
        return [
            entry
            for entry in settings.get("hooks", {}).get(event, [])
            if any(WORKFLOW in hook.get("command", "") for hook in entry.get("hooks", []))
        ]

    def test_the_hooks_table_registers_the_matcher_for_every_tool_the_hook_handles(self):
        rows = [row for row in self.installer.HOOKS if row[0] == "PostToolUse" and row[2] == WORKFLOW]
        self.assertEqual(rows, [("PostToolUse", MATCHER, WORKFLOW, 15)])
        self.assertEqual(set(MATCHER.split("|")), {*workflow.TURN_NOTE_TOOLS, *workflow.EDIT_TOOLS, "ExitPlanMode"})

    def test_two_installs_leave_one_entry_per_kit_hook(self):
        self.install()
        self.install()
        settings = self.settings()
        self.assertEqual([entry["matcher"] for entry in self.workflow_entries(settings)], [MATCHER])
        registered = sorted(
            (event, entry.get("matcher") or "", script_of(hook["command"]))
            for event, entries in settings["hooks"].items()
            for entry in entries
            for hook in entry["hooks"]
        )
        expected = sorted((event, matcher or "", script) for event, matcher, script, _ in self.installer.HOOKS)
        self.assertEqual(registered, expected)

    def test_an_older_install_entry_is_replaced_and_the_users_hooks_are_kept(self):
        launcher = (self.claude / "hooks" / "harness_run.sh").as_posix()
        old = {
            "matcher": "Edit|Write|MultiEdit|Agent|Task",
            "hooks": [{"type": "command", "command": f'sh "{launcher}" harness_workflow.py', "timeout": 15}],
        }
        own = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
        self.claude.mkdir(parents=True)
        older = {"hooks": {"PostToolUse": [old, own]}}
        (self.claude / "settings.json").write_text(json.dumps(older), encoding="utf-8")
        self.install()
        settings = self.settings()
        self.assertEqual([entry["matcher"] for entry in self.workflow_entries(settings)], [MATCHER])
        self.assertIn(own, settings["hooks"]["PostToolUse"])
        self.install()
        self.assertEqual(self.settings(), settings)


class JudgeHandbackTest(HookCase):
    """A background judge delivers its report through SubagentHandback; the harness reads it from its own transcript."""

    AGENT = "a707e48b8126e04e9"
    REPORT = "Review of the change.\n\nVERDICT: FAIL\nBLOCKING src/app.py:3 - stale link - click twice\n"

    def judge_transcript(self, report=REPORT, agent=AGENT, where=None, agent_field=None):
        """A judge transcript ending the way background judges end: thinking, then a SubagentHandback call."""
        path = where or (
            self.box.home / ".claude" / "projects" / "C--proj" / "sess-1" / "subagents" / f"agent-{agent}.jsonl"
        )
        entry_agent = agent_field or agent
        entries = [
            {"type": "assistant", "agentId": entry_agent, "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "done reviewing"}]}},
            {"type": "assistant", "agentId": entry_agent, "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_h1", "name": "SubagentHandback", "input": {"message": report}}]}},
            {"type": "user", "agentId": entry_agent, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_h1", "content": "Report delivered to your caller."}]}},
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        return path

    def dispatch_judge(self, prompt):
        tool_input = {"subagent_type": "judge", "model": "opus", "description": "judge", "prompt": prompt}
        return self.hook({"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": tool_input})

    def run_judge(self, transcript, final_message="", agent=AGENT):
        """Dispatch a REVIEW judge, start it as agent, stop it with final_message and transcript."""
        self.assert_quiet(self.dispatch_judge(workflow.JUDGE_REVIEW_PROMPT))
        self.assert_quiet(self.hook({"hook_event_name": "SubagentStart", "agent_type": "judge", "agent_id": agent}))
        return self.hook({
            "hook_event_name": "SubagentStop", "agent_type": "judge", "agent_id": agent,
            "last_assistant_message": final_message, "agent_transcript_path": str(transcript),
        })

    def verdict_file(self):
        return self.project / ".claude" / "state" / "review" / "verdict.md"

    def events(self, kind):
        log = self.project / ".claude" / "state" / "events.jsonl"
        if not log.exists():
            return []
        return [e for e in map(json.loads, log.read_text(encoding="utf-8").splitlines()) if e.get("event") == kind]

    def test_verdict_only_in_the_handback_is_captured(self):
        code, _, err = self.run_judge(self.judge_transcript())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.verdict_file().read_text(encoding="utf-8"), self.REPORT.strip() + "\n")
        self.assertEqual([e["verdict"] for e in self.events("verdict")], ["FAIL"])

    def test_final_message_with_a_verdict_wins_over_the_handback(self):
        self.run_judge(self.judge_transcript(), final_message="VERDICT: PASS")
        self.assertEqual(self.verdict_file().read_text(encoding="utf-8"), "VERDICT: PASS\n")

    def test_markdown_decorated_verdict_and_escalation_match(self):
        for text, want in (("**VERDICT: FAIL**", "FAIL"), ("## VERDICT: REPLAN", "REPLAN"),
                           ("  **VERDICT:** PASS", "PASS")):
            self.assertEqual(workflow.VERDICT_RE.search(f"intro\n{text}\n").group(1), want, text)
        self.assertIsNone(workflow.VERDICT_RE.search("the format is VERDICT: PASS"))
        self.assertIsNone(workflow.VERDICT_RE.search("> VERDICT: PASS (round 1)"))
        self.assertEqual(workflow.ESCALATE_RE.findall("**ESCALATE U4 opus** reason"), [("U4", "opus")])

    def test_transcript_outside_the_claude_projects_folder_is_ignored(self):
        forged = self.judge_transcript(where=self.project / "subagents" / f"agent-{self.AGENT}.jsonl")
        self.run_judge(forged)
        self.assertFalse(self.verdict_file().exists())
        self.assertEqual(self.events("verdict"), [])

    def test_another_agents_transcript_is_ignored(self):
        other = self.judge_transcript(agent="b000000000000000")
        self.run_judge(other)
        self.assertFalse(self.verdict_file().exists())

    def test_handback_entries_of_another_agent_are_ignored(self):
        self.run_judge(self.judge_transcript(agent_field="b000000000000000"))
        self.assertFalse(self.verdict_file().exists())

    def test_handback_entries_without_an_agent_id_are_ignored(self):
        path = self.judge_transcript()
        stripped = [{k: v for k, v in json.loads(line).items() if k != "agentId"} for line in path.read_text("utf-8").splitlines()]
        path.write_text("".join(json.dumps(e) + "\n" for e in stripped), encoding="utf-8")
        self.run_judge(path)
        self.assertFalse(self.verdict_file().exists())

    def test_symlinked_transcript_is_ignored(self):
        target = self.judge_transcript(agent="b000000000000000")
        link = target.parent / f"agent-{self.AGENT}.jsonl"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("this system cannot create symlinks")
        self.run_judge(link)
        self.assertFalse(self.verdict_file().exists())

    def test_doc_triage_reads_the_handback_too(self):
        report = "DOC-MODEL: docs/OPERATIONS.md | sonnet | runbook others follow\n"
        transcript = self.judge_transcript(report=report)
        self.assert_quiet(self.dispatch_judge("DOC-TRIAGE docs/OPERATIONS.md"))
        self.hook({"hook_event_name": "SubagentStart", "agent_type": "judge", "agent_id": self.AGENT})
        self.hook({"hook_event_name": "SubagentStop", "agent_type": "judge", "agent_id": self.AGENT,
                   "last_assistant_message": "", "agent_transcript_path": str(transcript)})
        stored = json.loads((self.project / ".claude" / "state" / "doc-models.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["docs/OPERATIONS.md"]["model"], "sonnet")


if __name__ == "__main__":
    unittest.main()
