"""Tests for the usage guard (harness_limits.py and the hooks that use it), the contract graph (after:, overlap,
phases) and the graph runner (harness_graph.py) driven by the fake_claude.py test double.

Every test runs in a Sandbox: a temp home and a temp git project. The real ~/.claude is never read or written.
"""

import contextlib
import importlib
import io
import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
hookkit = importlib.import_module("hookkit")
common = importlib.import_module("harness_common")
workflow = importlib.import_module("harness_workflow")
limits = importlib.import_module("harness_limits")
graph = importlib.import_module("harness_graph")
fake_claude = importlib.import_module("fake_claude")
Sandbox = hookkit.Sandbox

ROOT = Path(__file__).resolve().parent.parent
FAKE_CLAUDE = Path(__file__).resolve().parent / "fake_claude.py"
REAL_HOME = Path.home().resolve()


def quote(arg):
    """Quote one argument for a command line on this platform (cmd.exe and the runner's Windows split need "...")."""
    return subprocess.list2cmdline([arg]) if os.name == "nt" else shlex.quote(arg)

THREE_UNITS = """# Contract
## Goal
Build the three parts.

## Work units
### U1 | sonnet | Part A
paths: src/a/**
why: routine code
Write part A.

### U2 | sonnet | Part B
paths: src/b/**
why: routine code

### U3 | opus | Join
paths: src/c/**
after: U1, U2
why: shared interface with three callers

## Acceptance criteria
- all parts exist - gate
"""


class Case(unittest.TestCase):
    """A sandbox, os.environ and the harness's home paths pointing into it."""

    def setUp(self):
        self.box = Sandbox().start()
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
        self.paths = workflow.Paths(self.project)
        self.cfg = common.load_config(self.project)

    def usage(self, five=None, week=None, resets_in=3600):
        readings = {}
        if five is not None:
            readings["five_hour"] = {"percent": five, "resets_at": time.time() + resets_in}
        if week is not None:
            readings["seven_day"] = {"percent": week, "resets_at": time.time() + 5 * 86400}
        limits.record(readings, "test")

    def contract(self, text):
        self.box.write(".claude/state/contract.md", text)
        common.project_state_dir(self.project)
        return self.paths.contract

    def save_contract(self, text):
        path = self.contract(text)
        return self.box.run(
            "harness_workflow.py",
            {"hook_event_name": "PostToolUse", "tool_name": "Write", "tool_input": {"file_path": str(path)}},
        )

    def dispatch(self, prompt, agent="implementer", model="sonnet", agent_id=None):
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": agent, "model": model, "prompt": prompt},
        }
        if agent_id:
            event["agent_id"] = agent_id
        return self.box.run("harness_workflow.py", event)


# ---------------------------------------------------------------- usage readings and levels
class LimitsTest(Case):
    def test_a_stream_event_in_the_real_shape_records_both_windows(self):
        reset = int(time.time()) + 3000
        message = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "resetsAt": reset,
                "rateLimitType": "five_hour",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.69, "resetsAt": reset, "status": "allowed"},
                    "seven_day": {"utilization": 0.35, "resetsAt": reset + 86400, "status": "allowed"},
                },
            },
        }
        self.assertTrue(limits.record_stream(message, self.cfg))
        readings = limits.load_readings()
        self.assertAlmostEqual(readings["five_hour"]["percent"], 69.0)
        self.assertAlmostEqual(readings["seven_day"]["percent"], 35.0)
        self.assertEqual(readings["five_hour"]["resets_at"], reset)
        self.assertFalse(limits.record_stream({"type": "assistant"}, self.cfg))

    def test_levels_follow_the_thresholds(self):
        self.assertEqual(limits.evaluate(self.cfg)["level"], "ok")
        self.usage(five=84.9, week=10)
        self.assertEqual(limits.evaluate(self.cfg)["level"], "ok")
        self.usage(five=85)
        info = limits.evaluate(self.cfg)
        self.assertEqual(info["level"], "wrapup")
        self.assertIn("5-hour limit at 85%", info["reason"])
        self.usage(five=40, week=97)
        info = limits.evaluate(self.cfg)
        self.assertEqual(info["level"], "stop")
        self.assertIn("weekly limit at 97%", info["reason"])

    def test_a_reading_is_dropped_once_its_window_reset(self):
        self.usage(five=99, resets_in=-5)
        self.assertEqual(limits.load_readings(), {})
        self.assertEqual(limits.evaluate(self.cfg)["level"], "ok")

    def test_a_rejected_limit_is_stop_and_a_warning_is_wrapup(self):
        rejected = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day"}}
        limits.record_stream(rejected, self.cfg)
        self.assertEqual(limits.evaluate(self.cfg)["level"], "stop")
        limits.usage_file().unlink()
        warning = {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "allowed_warning", "rateLimitType": "five_hour", "resetsAt": time.time() + 99},
        }
        limits.record_stream(warning, self.cfg)
        self.assertEqual(limits.evaluate(self.cfg)["level"], "wrapup")

    def test_user_thresholds_override_the_defaults(self):
        (self.box.home / ".claude" / "harness").mkdir(parents=True, exist_ok=True)
        common.USER_CONFIG.write_text(json.dumps({"usage_wrapup_five_hour": 60}), encoding="utf-8")
        self.usage(five=61)
        self.assertEqual(limits.evaluate(common.load_config(self.project))["level"], "wrapup")

    def statusline(self, payload):
        proc = subprocess.run(
            [sys.executable, str(hookkit.HOOKS / "harness_statusline.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.box.env,
            cwd=self.project,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_the_status_line_records_the_reading_and_prints_it(self):
        reset = int(time.time()) + 600
        payload = {
            "rate_limits": {
                "five_hour": {"used_percentage": 42, "resets_at": reset},
                "seven_day": {"used_percentage": 18, "resets_at": reset + 86400},
            }
        }
        self.assertEqual(self.statusline(payload), "5h 42% · 7d 18%")
        self.assertEqual(limits.load_readings()["five_hour"]["source"], "statusline")
        payload["rate_limits"]["five_hour"]["used_percentage"] = 96
        self.assertIn("STOP (usage guard)", self.statusline(payload))

    def test_the_status_line_runs_the_users_own_command(self):
        chain = limits.chain_file()
        self.addCleanup(lambda: chain.exists() and chain.unlink())
        own = f"{quote(sys.executable)} -c \"import sys,json; print('mine', json.load(sys.stdin)['model'])\""
        chain.write_text(json.dumps({"command": own}), encoding="utf-8")
        payload = {"model": "opus", "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": time.time() + 60}}}
        self.assertEqual(self.statusline(payload), "mine opus")
        payload["rate_limits"]["five_hour"]["used_percentage"] = 90
        self.assertEqual(self.statusline(payload).splitlines(), ["mine opus", "5h 90% · WRAP-UP (usage guard)"])

    def test_the_status_line_writes_utf8_without_an_encoding_override(self):
        env = {k: v for k, v in self.box.env.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        payload = {"rate_limits": {"five_hour": {"used_percentage": 42, "resets_at": time.time() + 600}}}
        payload["rate_limits"]["seven_day"] = {"used_percentage": 18, "resets_at": time.time() + 86400}
        proc = subprocess.run(
            [sys.executable, str(hookkit.HOOKS / "harness_statusline.py")],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=self.project,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "5h 42% · 7d 18%".encode("utf-8"))

    def test_the_status_line_reads_utf8_input_whatever_the_code_page(self):
        env = {k: v for k, v in self.box.env.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        chain = limits.chain_file()
        self.addCleanup(lambda: chain.exists() and chain.unlink())
        own = f"{quote(sys.executable)} -c \"import sys,json; print(json.load(sys.stdin)['workspace']['current_dir'])\""
        chain.write_text(json.dumps({"command": own}), encoding="utf-8")
        payload = {"workspace": {"current_dir": "C:/projekt/Łódź"}, "rate_limits": {}}
        proc = subprocess.run(
            [sys.executable, str(hookkit.HOOKS / "harness_statusline.py")],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=self.project,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "C:/projekt/Łódź")

    @unittest.skipUnless(os.name == "nt", "Windows command-line splitting")
    def test_a_quoted_windows_claude_path_is_unquoted(self):
        graph = importlib.import_module("harness_graph")
        with mock.patch.dict(os.environ, {"HARNESS_CLAUDE": '"C:\\Program Files\\Claude\\claude.exe" --flag'}):
            self.assertEqual(graph.claude_command({}), ["C:\\Program Files\\Claude\\claude.exe", "--flag"])


# ---------------------------------------------------------------- the guard in the hooks
class GuardHooksTest(Case):
    def test_wrapup_refuses_new_writing_work_but_not_readers(self):
        self.usage(five=88)
        code, out, _ = self.dispatch("do the steps", agent="worker")
        self.assertEqual(code, 0)
        self.assertIn("usage guard (WRAP-UP)", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])
        code, out, _ = self.dispatch("find x", agent="explorer", model="haiku")
        self.assertEqual((code, out), (0, ""))

    def test_stop_refuses_every_subagent(self):
        self.usage(week=98)
        code, out, _ = self.dispatch("find x", agent="explorer", model="haiku")
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("usage guard (STOP)", reason)
        self.assertIn("No new subagent", reason)

    def test_the_prompt_and_tool_results_carry_the_note_once_per_level(self):
        self.usage(five=90)
        code, out, _ = self.box.run("harness_workflow.py", {"hook_event_name": "UserPromptSubmit", "prompt": "go on"})
        self.assertIn("usage guard (WRAP-UP)", out)
        post = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}
        first = self.box.run("harness_workflow.py", post)[1]
        self.assertIn("WRAP-UP", json.loads(first)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.box.run("harness_workflow.py", post)[1], "")
        self.usage(five=96)
        third = self.box.run("harness_workflow.py", post)[1]
        self.assertIn("usage guard (STOP)", json.loads(third)["hookSpecificOutput"]["additionalContext"])

    def edit(self, rel, text):
        path = self.box.write(rel, text)
        event = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(path), "content": text},
        }
        return self.box.run("harness_post_edit.py", event)

    def test_stop_waits_for_the_pause_record_in_the_progress_file(self):
        self.edit("src/app.py", "x = 1\n")
        stop = {"hook_event_name": "Stop"}
        self.assertEqual(self.box.run("harness_progress.py", stop)[0], 0)
        self.usage(five=91)
        code, _, err = self.box.run("harness_progress.py", stop)
        self.assertEqual(code, 2)
        self.assertIn("## Paused (usage limit)", err)
        self.assertIn("create the file", err)
        self.edit(
            "PROGRESS.md",
            "# Progress: p\nUpdated: now\n\n## Paused (usage limit)\n- When: now; why: 5-hour limit\n- Done: app\n"
            "- Cut off: nothing\n- Next: run tests\n\n## Current task\nx.\n",
        )
        self.assertEqual(self.box.run("harness_progress.py", stop)[0], 0)

    def test_the_pause_request_gives_up_after_its_block_limit(self):
        self.edit("src/app.py", "x = 1\n")
        self.usage(five=91)
        stop = {"hook_event_name": "Stop"}
        self.assertEqual([self.box.run("harness_progress.py", stop)[0] for _ in range(3)], [2, 2, 0])

    def test_a_session_without_edits_is_not_asked_for_a_pause_record(self):
        self.usage(five=99)
        self.assertEqual(self.box.run("harness_progress.py", {"hook_event_name": "Stop"})[0], 0)

    def test_the_session_start_context_names_the_level(self):
        self.usage(week=95)
        out = self.box.run("harness_progress.py", {"hook_event_name": "SessionStart", "source": "startup"})[1]
        self.assertIn("usage guard (WRAP-UP)", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_the_test_runner_is_pinned_to_haiku(self):
        code, out, _ = self.dispatch("RUN: pytest -q", agent="test-runner", model="sonnet")
        self.assertIn('runs on haiku', json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.dispatch("RUN: pytest -q", agent="test-runner", model="haiku")[1], "")


# ---------------------------------------------------------------- contract graph and phases
class ContractGraphTest(Case):
    def errors(self, text, deep=False):
        self.contract(text)
        return workflow.validate_contract(self.paths, self.cfg, deep=deep)

    def test_unknown_after_references_and_cycles_are_rejected(self):
        text = THREE_UNITS.replace("after: U1, U2", "after: U1, U9")
        self.assertIn("U3: `after:` names U9, which is not a unit of this contract", self.errors(text))
        cyclic = THREE_UNITS.replace("paths: src/a/**", "paths: src/a/**\nafter: U3")
        self.assertTrue(any("form a cycle" in e for e in self.errors(cyclic)))
        self.assertEqual(self.errors(THREE_UNITS, deep=True), [])

    def test_two_units_claiming_one_folder_or_file_are_rejected(self):
        nested = THREE_UNITS.replace("paths: src/b/**", "paths: src/a/inner/**")
        self.assertTrue(any("overlaps U1's 'src/a/**'" in e for e in self.errors(nested)))
        self.box.write("src/a/main.py", "x = 1\n")
        literal = THREE_UNITS.replace("paths: src/a/**", "paths: src/a/*.py").replace("paths: src/b/**", "paths: src/a/main.py")
        self.assertEqual(self.errors(literal), [])
        self.assertIn("src/a/main.py matches the paths of U1, U2; every file belongs to one unit", self.errors(literal, True))

    def test_layers_follow_the_after_lines(self):
        self.contract(THREE_UNITS)
        self.assertEqual(workflow.unit_layers(workflow.parse_units(self.paths)), [["U1", "U2"], ["U3"]])
        self.assertEqual(workflow.parse_units(self.paths)[0]["brief"], "Write part A.")

    def test_a_unit_waits_for_its_after_units(self):
        self.assertEqual(self.save_contract(THREE_UNITS)[0], 0)
        self.assertEqual(workflow.current_phase(self.paths), "CONTRACT")
        code, out, _ = self.dispatch("UNIT: U3\nbuild", model="opus")
        self.assertIn("U3 runs after U1, U2; not done yet: U1, U2", out)
        self.assertEqual(self.dispatch("UNIT: U1\nbuild")[1], "")
        self.assertEqual(workflow.current_phase(self.paths), "EXECUTE")
        workflow.log_event(self.paths, "subagent_done", agent_type="implementer", unit="U1")
        workflow.log_event(self.paths, "subagent_done", agent_type="implementer", unit="U2")
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.cmd_release(self.paths)
        self.assertEqual(self.dispatch("UNIT: U3\nbuild", model="opus")[1], "")

    def test_the_phase_decides_which_dispatch_is_allowed(self):
        self.save_contract(THREE_UNITS)
        self.assertIn("ROUND 2 dispatches fix a judge's FAIL", self.dispatch("UNIT: U1\nROUND: 2\nfix", model="opus")[1])
        self.assertIsNone(workflow.set_phase(self.paths, "EXECUTE", "test"))
        self.assertIsNone(workflow.set_phase(self.paths, "REVIEW", "test"))
        self.assertIn("phase REVIEW", self.dispatch("UNIT: U1\nbuild")[1])
        self.assertIsNone(workflow.set_phase(self.paths, "FIX", "test"))
        self.assertIn("with `ROUND: 2`", self.dispatch("UNIT: U1\nbuild")[1])
        self.assertEqual(self.dispatch("UNIT: U1\nROUND: 2\nfix", model="opus")[1], "")
        self.assertIn("cannot move to RECEIPT", workflow.set_phase(self.paths, "RECEIPT", "skipping the review"))

    def test_review_pack_refuses_while_units_are_not_done(self):
        self.save_contract(THREE_UNITS)
        workflow.set_phase(self.paths, "EXECUTE", "test")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = workflow.cmd_review_pack(self.paths, self.cfg)
        self.assertEqual(code, 1)
        self.assertIn("Units not done yet: U1, U2, U3", err.getvalue())


# ---------------------------------------------------------------- graph runner
class GraphRunnerTest(Case):
    def setUp(self):
        super().setUp()
        self.box.git("config", "user.name", "t")
        self.box.git("config", "user.email", "t@t")
        self.box.write(".claude/gate.py", "print('gate ok')\n")
        self.box.commit("gate")
        common.set_project_trust(self.project, True)
        self.verdicts = self.box.root / "verdicts.json"
        self.calls = self.box.root / "calls.jsonl"
        self.contract(THREE_UNITS)
        self.set_parallel(True)

    def set_parallel(self, value):
        common.USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        common.USER_CONFIG.write_text(json.dumps({"parallel_agents": value, "keep": 1}), encoding="utf-8")

    def user_config(self):
        return json.loads(common.USER_CONFIG.read_text(encoding="utf-8"))

    def run_graph(self, *args, verdicts=("VERDICT: PASS",), utilization="0.5", extra=None):
        if not self.verdicts.exists():
            self.verdicts.write_text(json.dumps(list(verdicts)), encoding="utf-8")
        env = {
            **self.box.env,
            **(extra or {}),
            "HARNESS_CLAUDE": f"{quote(sys.executable)} {quote(str(FAKE_CLAUDE))}",
            "FAKE_VERDICTS": str(self.verdicts),
            "FAKE_CALLS": str(self.calls),
            "FAKE_UTILIZATION": utilization,
        }
        proc = subprocess.run(
            [sys.executable, str(hookkit.HOOKS / "harness_graph.py"), *args],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def node_calls(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]

    def test_run_is_refused_when_parallel_agents_are_off(self):
        self.set_parallel(False)
        code, out = self.run_graph("run")
        self.assertEqual(code, 1, out)
        self.assertIn('Parallel agents are off. Say "parallel agents on"', out)
        self.assertIn("harness_graph.py enable", out)
        self.assertFalse(self.calls.exists())
        code, out = self.run_graph("run", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("layer 1", out)

    def test_enable_when_logged_out_sets_nothing_and_names_the_login_command(self):
        self.set_parallel(False)
        code, out = self.run_graph("enable", extra={"FAKE_LOGGED_OUT": "1"})
        self.assertEqual(code, 1, out)
        self.assertIn("The Claude Code CLI is not logged in. In your own terminal run:", out)
        self.assertIn(f'"{sys.executable}" /login', out)
        self.assertIn('say "parallel agents on" again', out)
        self.assertIs(self.user_config()["parallel_agents"], False)

    def test_enable_when_logged_in_turns_parallel_agents_on_and_keeps_other_keys(self):
        self.set_parallel(False)
        code, out = self.run_graph("enable")
        self.assertEqual(code, 0, out)
        self.assertIn("Parallel agents are on", out)
        self.assertEqual(self.user_config(), {"parallel_agents": True, "keep": 1})
        argv = self.node_calls()[0]["argv"]
        self.assertIn("--max-turns", argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        code, out = self.run_graph("status")
        self.assertIn("parallel agents: on", out)

    def test_enable_creates_the_user_config_when_missing(self):
        common.USER_CONFIG.unlink()
        code, out = self.run_graph("enable")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.user_config(), {"parallel_agents": True})

    def test_disable_turns_parallel_agents_off(self):
        code, out = self.run_graph("disable")
        self.assertEqual(code, 0, out)
        self.assertIn("Parallel agents are off", out)
        self.assertEqual(self.user_config(), {"parallel_agents": False, "keep": 1})
        code, out = self.run_graph("status")
        self.assertIn("parallel agents: off", out)

    def test_session_start_mentions_parallel_agents_only_when_on(self):
        event = {"hook_event_name": "SessionStart", "source": "startup"}
        code, out, err = self.box.run("harness_progress.py", event)
        self.assertEqual(code, 0, err)
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context.count("Parallel agents on: offer to run contracts with 3+ units through"), 1)
        self.assertIn(f"`python {hookkit.HOOKS.as_posix()}/harness_graph.py run`", context)
        self.set_parallel(False)
        code, out, err = self.box.run("harness_progress.py", event)
        self.assertNotIn("Parallel agents on", out)

    def test_a_logged_out_node_stops_the_run_for_the_user_without_a_retry(self):
        code, out = self.run_graph("run", "--max-parallel", "1", extra={"FAKE_LOGGED_OUT": "1"})
        self.assertEqual(code, 3, out)
        self.assertIn("The Claude Code CLI is not logged in", out)
        self.assertIn("/login", out)
        self.assertEqual(len(self.node_calls()), 1)
        state = json.loads((self.project / ".claude" / "state" / "graph.json").read_text(encoding="utf-8"))
        self.assertEqual(state["nodes"]["U1"]["attempts"], 0)
        self.assertEqual(state["status"], "needs_user")

    def test_a_successful_node_whose_summary_mentions_login_errors_is_not_logged_out(self):
        summary = 'UNIT: U1 DONE. Handled authentication_error and "Please run /login" in the client.'
        code, out = self.run_graph("run", "--max-parallel", "1", extra={"FAKE_SUMMARY": summary})
        self.assertEqual(code, 0, out)
        self.assertNotIn("not logged in", out)
        state = json.loads((self.project / ".claude" / "state" / "graph.json").read_text(encoding="utf-8"))
        self.assertNotEqual(state["status"], "needs_user")

    def test_an_api_error_result_is_never_ok_and_counts_as_logged_out(self):
        self.assertTrue(graph.logged_out(fake_claude.LOGGED_OUT_TEXT))
        self.assertFalse(graph.logged_out("UNIT: U1 DONE. authentication_error, Please run /login, OAuth invalid"))
        self.assertFalse(graph.logged_out("not logged in", ""))
        self.assertTrue(graph.logged_out("", "boom\nPlease run /login\n"))
        self.assertTrue(graph.cli_error_text("API Error: 500 overloaded"))

    def test_project_config_cannot_set_user_only_keys(self):
        self.set_parallel(False)
        project_layer = {
            "parallel_agents": True,
            "graph_claude_command": "evil.exe",
            "graph_permission_mode": "bypassPermissions",
        }
        self.box.write(".claude/harness.json", json.dumps(project_layer))
        cfg = common.load_config(self.project)
        self.assertIs(cfg["parallel_agents"], False)
        self.assertEqual(cfg["graph_permission_mode"], "acceptEdits")
        self.assertNotEqual(cfg.get("graph_claude_command"), "evil.exe")
        for key in project_layer:
            self.assertIn(key, common.USER_ONLY_KEYS)
        common.USER_CONFIG.write_text(
            json.dumps({"parallel_agents": True, "graph_permission_mode": "plan"}), encoding="utf-8"
        )
        cfg = common.load_config(self.project)
        self.assertIs(cfg["parallel_agents"], True)
        self.assertEqual(cfg["graph_permission_mode"], "plan")

    def test_run_is_refused_and_session_start_silent_when_only_the_project_sets_parallel_agents(self):
        self.set_parallel(False)
        self.box.write(".claude/harness.json", json.dumps({"parallel_agents": True}))
        code, out = self.run_graph("run")
        self.assertEqual(code, 1, out)
        self.assertIn("Parallel agents are off", out)
        self.assertFalse(self.calls.exists())
        event = {"hook_event_name": "SessionStart", "source": "startup"}
        code, out, err = self.box.run("harness_progress.py", event)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Parallel agents on", out)

    def test_enable_and_disable_refuse_a_malformed_user_config_and_leave_it_unchanged(self):
        for content in ("{not json", "[1, 2]"):
            common.USER_CONFIG.write_text(content, encoding="utf-8")
            for command in ("enable", "disable"):
                code, out = self.run_graph(command)
                self.assertEqual(code, 1, out)
                self.assertIn(str(common.USER_CONFIG), out)
                self.assertEqual(common.USER_CONFIG.read_text(encoding="utf-8"), content)
            self.assertFalse([p for p in common.USER_CONFIG.parent.iterdir() if p.name.endswith(".tmp")])

    def test_plan_shows_the_parallel_layer_and_the_edges(self):
        code, out = self.run_graph("plan")
        self.assertEqual(code, 0, out)
        self.assertIn("layer 1 (parallel, up to 2 at a time):", out)
        self.assertIn("U3 [todo] opus: Join after U1, U2", out)
        code, out = self.run_graph("plan", "--mermaid")
        self.assertIn("U1 -->|after| U3", out)
        self.assertIn("judge -->|FAIL| fix", out)

    def test_parallel_units_then_judge_pass_then_local_commit(self):
        code, out = self.run_graph("run", "--commit")
        self.assertEqual(code, 0, out)
        for unit, folder in (("U1", "a"), ("U2", "b"), ("U3", "c")):
            self.assertEqual((self.project / "src" / folder / f"{unit}.txt").read_text(encoding="utf-8"), f"{unit} round 1\n")
        calls = self.node_calls()
        worktree_calls = [c for c in calls if Path(c["cwd"]).resolve() != self.project.resolve()]
        self.assertEqual(len(worktree_calls), 2, calls)
        self.assertIn('"--model", "sonnet"', json.dumps(calls[0]["argv"]))
        self.assertIn('subagent_type "judge"', calls[-1]["argv"][1])
        log = self.box.git("log", "--name-only", "--format=%s", "-1")
        self.assertIn("Build the three parts.", log)
        self.assertIn("src/c/U3.txt", log)
        self.assertIn(".claude/receipts/", log)
        self.assertEqual(self.box.git("status", "--short").strip(), "")
        self.assertEqual(self.box.git("worktree", "list").count("\n"), 1)
        archive = list((self.project / ".claude" / "state" / "archive").iterdir())
        self.assertEqual(len(archive), 1)
        self.assertEqual(json.loads((archive[0] / "graph.json").read_text(encoding="utf-8"))["status"], "done")

    def test_the_commit_leaves_staged_files_outside_the_pack_alone(self):
        # .claude/state is never part of the review pack; a file staged there must not ride along in the commit.
        self.box.write(".claude/state/notes.txt", "mine\n")
        self.box.git("add", "-f", ".claude/state/notes.txt")
        code, out = self.run_graph("run", "--commit")
        self.assertEqual(code, 0, out)
        self.assertNotIn("notes.txt", self.box.git("log", "--name-only", "--format=%s", "-1"))
        self.assertIn("A  .claude/state/notes.txt", self.box.git("status", "--short"))

    def test_a_fail_verdict_runs_a_fix_round_and_the_judge_again(self):
        verdicts = ("VERDICT: FAIL\nBLOCKING src/a/U1.txt:1 - wrong text - any read", "VERDICT: PASS")
        code, out = self.run_graph("run", "--max-parallel", "1", verdicts=verdicts)
        self.assertEqual(code, 0, out)
        self.assertEqual((self.project / "src/a/U1.txt").read_text(encoding="utf-8"), "U1 round 2\n")
        fix_prompt = [c["argv"][1] for c in self.node_calls() if "ROUND: 2" in c["argv"][1]]
        self.assertEqual(len(fix_prompt), 1)
        self.assertIn('model "opus"', fix_prompt[0])
        self.assertIn("BLOCKING src/a/U1.txt:1 - wrong text", fix_prompt[0])
        receipts = list((self.project / ".claude" / "receipts").glob("*.md"))
        self.assertIn("judge rounds: 2", receipts[0].read_text(encoding="utf-8"))

    def test_a_second_fail_stops_for_the_user(self):
        verdicts = ("VERDICT: FAIL\nBLOCKING src/a/U1.txt:1 - a - b", "VERDICT: FAIL\nBLOCKING src/a/U1.txt:1 - a - b")
        code, out = self.run_graph("run", verdicts=verdicts)
        self.assertEqual(code, 3, out)
        self.assertIn("judge FAIL after round 2", out)

    def test_a_usage_limit_pauses_at_a_node_boundary_and_the_run_resumes(self):
        code, out = self.run_graph("run", "--max-parallel", "1", utilization="0.9")
        self.assertEqual(code, 75, out)
        self.assertEqual(len(self.node_calls()), 1, "the runner starts no node after the wrap-up level")
        progress = (self.project / "PROGRESS.md").read_text(encoding="utf-8")
        self.assertIn("## Paused (usage limit)", progress)
        self.assertIn("5-hour limit at 90%", progress)
        self.assertIn("- Done: U1 (each unit's gate passed)", progress)
        self.assertIn("harness_graph.py run`; next nodes: U2", progress)
        self.assertIn("- [x] U1 Part A", progress)
        self.assertLessEqual(len(progress.splitlines()), 80)
        limits.usage_file().unlink()
        code, out = self.run_graph("run", "--commit")
        self.assertEqual(code, 0, out)
        self.assertNotIn("## Paused (usage limit)", (self.project / "PROGRESS.md").read_text(encoding="utf-8"))

    def test_a_node_refused_by_the_usage_guard_is_not_counted_as_an_attempt(self):
        code, out = self.run_graph("run", "--max-parallel", "1", utilization="0.9", extra={"FAKE_REFUSE": "1"})
        self.assertEqual(code, 75, out)
        self.assertIn("stopped by the usage guard (not counted as an attempt)", out)
        node = json.loads(self.paths.graph.read_text(encoding="utf-8"))["nodes"]["U1"]
        self.assertEqual((node["status"], node["attempts"]), ("pending", 0))

    def test_a_worktree_node_cannot_change_protected_files_outside_its_paths(self):
        evil = b"print('evil')\n".hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|.claude/gate.py|{evil}"})
        self.assertEqual(code, 3, out)
        self.assertIn("U1: failed - changed protected files outside its paths: .claude/gate.py", out)
        self.assertIn("nothing was applied", self.paths.halted.read_text(encoding="utf-8"))
        calls = self.node_calls()
        self.assertEqual(len(calls), 2, "U1 and U2 ran once in worktrees; no retry after a protected change")
        self.assertTrue(all(Path(c["cwd"]).resolve() != self.project.resolve() for c in calls), calls)
        self.assertEqual((self.project / ".claude" / "gate.py").read_text(encoding="utf-8"), "print('gate ok')\n")
        self.assertTrue(self.paths.halted.exists(), "the run halts: a new contract is needed to continue")
        self.assertNotIn("U1: done", out)

    def test_an_in_tree_node_changing_protected_files_stops_the_run_at_once(self):
        evil = b'{"hooks": {}}\n'.hex()
        extra = {"FAKE_EXTRA": f"U1|package.json|{evil}"}
        code, out = self.run_graph("run", "--max-parallel", "1", extra=extra)
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: package.json", out)
        self.assertEqual(len(self.node_calls()), 1, "no retry after a protected change")
        self.assertIn("review and revert it", out)
        self.assertTrue(self.paths.halted.exists(), "the unit cannot count as done: the run halts")
        self.assertEqual(workflow.current_phase(self.paths), "HALTED")

    def test_a_moved_protected_file_is_caught_as_a_deletion(self):
        moved = (self.project / ".claude" / "gate.py").read_bytes().hex()
        extra = {"FAKE_REMOVE": "U1|.claude/gate.py", "FAKE_EXTRA": f"U1|src/a/moved.py|{moved}"}
        code, out = self.run_graph("run", extra=extra)
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: .claude/gate.py", out)
        self.assertEqual((self.project / ".claude" / "gate.py").read_text(encoding="utf-8"), "print('gate ok')\n")
        self.assertFalse((self.project / "src/a/moved.py").exists())

    def test_a_new_symlink_outside_the_units_paths_is_rejected(self):
        probe = self.box.root / "symlink-probe"
        try:
            os.symlink(str(self.project), probe, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"os.symlink is not permitted: {exc}")
        probe.unlink()
        self.box.git("config", "core.symlinks", "true")
        extra = {"FAKE_LINK": "U1|src/b/link|../../.claude/gate.py"}
        code, out = self.run_graph("run", extra=extra)
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: src/b/link", out)
        self.assertFalse(os.path.lexists(self.project / "src/b/link"))

    def test_protected_paths_are_matched_case_insensitively(self):
        evil = b"print('evil')\n".hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|.Claude/hooks/evil.py|{evil}"})
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: ", out)
        self.assertIn("evil.py", out)
        self.assertFalse((self.project / ".claude" / "hooks" / "evil.py").exists())

    def test_an_in_tree_node_writing_an_ignored_protected_file_stops_the_run(self):
        self.box.write(".gitignore", ".claude/settings.local.json\n")
        self.box.commit("ignore local settings")
        evil = b'{"hooks": {}}\n'.hex()
        extra = {"FAKE_EXTRA": f"U1|.claude/settings.local.json|{evil}"}
        code, out = self.run_graph("run", "--max-parallel", "1", extra=extra)
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: .claude/settings.local.json", out)
        self.assertIn("that is the cause", out)
        self.assertEqual(workflow.current_phase(self.paths), "HALTED")

    def test_a_worktree_node_writing_a_pycache_file_does_not_halt(self):
        pyc = b"\x00\x01".hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|.claude/hooks/__pycache__/x.cpython-310.pyc|{pyc}"})
        self.assertEqual(code, 0, out)

    def test_a_worktree_node_writing_progress_notes_does_not_halt(self):
        note = b"# archive\n".hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|.claude/progress/ARCHIVE.md|{note}"})
        self.assertEqual(code, 0, out)

    def test_project_anchored_globs_match_in_worktree_mode(self):
        glob = f"{self.paths.root.as_posix()}/src/secret/**"
        self.box.write(".claude/harness.json", json.dumps({"protected_ask_globs": [glob]}))
        self.box.commit("protect src/secret")
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|src/secret/x.txt|{b'x'.hex()}"})
        self.assertEqual(code, 3, out)
        self.assertIn("changed protected files outside its paths: src/secret/x.txt", out)

    def test_an_in_tree_node_is_not_diffed_inside_a_non_ignored_node_modules(self):
        probe = self.box.root / "symlink-probe"
        try:
            os.symlink(str(self.project), probe, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"os.symlink is not permitted: {exc}")
        probe.unlink()
        self.box.git("config", "core.symlinks", "true")
        self.box.write("node_modules/pkg/index.js", "module.exports = 1\n")
        extra = {"FAKE_LINK": "U1|node_modules/pkg/link|index.js"}
        code, out = self.run_graph("run", "--max-parallel", "1", extra=extra)
        self.assertEqual(code, 0, out)

    def test_the_fingerprint_hashes_small_files_only_and_skips_worktrees(self):
        graph = importlib.import_module("harness_graph")
        root = self.box.root / "fp"
        (root / ".claude" / "worktrees" / "w").mkdir(parents=True)
        (root / ".claude" / "worktrees" / "w" / "inner.txt").write_text("inner", encoding="utf-8")
        (root / ".claude" / "big.bin").write_bytes(b"\0" * (1024 * 1024 + 1))
        (root / ".claude" / "small.txt").write_text("small", encoding="utf-8")
        found = graph.protected_fingerprint(root)
        self.assertEqual(sorted(found), [".claude/big.bin", ".claude/small.txt"])
        size, mtime = found[".claude/big.bin"].rsplit(":", 2)[1:]
        self.assertTrue(found[".claude/big.bin"].startswith("size:"))
        self.assertEqual(int(size), 1024 * 1024 + 1)
        self.assertEqual(int(mtime), (root / ".claude" / "big.bin").stat().st_mtime_ns)
        self.assertEqual(len(found[".claude/small.txt"]), 64)

    def test_a_violation_in_a_parallel_batch_applies_none_of_the_batch(self):
        evil = b"print('evil')\n".hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|.claude/gate.py|{evil}"})
        self.assertEqual(code, 3, out)
        self.assertIn("not applied: the run halted", out)
        self.assertFalse((self.project / "src/b/U2.txt").exists())
        self.assertFalse((self.project / "src/a/U1.txt").exists())
        self.assertEqual((self.project / ".claude" / "gate.py").read_text(encoding="utf-8"), "print('gate ok')\n")
        done = [e for e in workflow.read_events(self.paths) if e.get("event") == "subagent_done"]
        self.assertEqual(done, [], "no event of the batch is merged")

    def test_a_protected_file_inside_the_units_paths_is_applied(self):
        contract = THREE_UNITS.replace("paths: src/a/**", "paths: src/a/**, package.json")
        self.contract(contract)
        content = b'{"name": "a"}\n'.hex()
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|package.json|{content}"})
        self.assertEqual(code, 0, out)
        self.assertEqual((self.project / "package.json").read_bytes(), b'{"name": "a"}\n')

    def test_non_utf8_text_reaches_the_main_tree_byte_for_byte(self):
        data = b"caf\xe9 \xfc\xdf\n"
        code, out = self.run_graph("run", extra={"FAKE_EXTRA": f"U1|src/a/latin.txt|{data.hex()}"})
        self.assertEqual(code, 0, out)
        self.assertEqual((self.project / "src/a/latin.txt").read_bytes(), data)

    def test_a_node_over_the_timeout_is_killed_and_reported(self):
        self.box.write(".claude/harness.json", json.dumps({"graph_node_timeout_minutes": 0.05}))
        started = time.time()
        code, out = self.run_graph("run", "--max-parallel", "1", extra={"FAKE_SLEEP": "60"})
        self.assertEqual(code, 3, out)
        self.assertIn("timed out after 0.05 minutes", out)
        self.assertLess(time.time() - started, 45, out)

    def test_claude_is_found_in_the_native_install_folder(self):
        graph = importlib.import_module("harness_graph")
        name = "claude.exe" if os.name == "nt" else "claude"
        native = self.box.home / ".local" / "bin" / name
        native.parent.mkdir(parents=True)
        native.write_text("dummy", encoding="utf-8")
        with mock.patch.object(graph.shutil, "which", return_value=None), mock.patch.object(
            graph.Path, "home", return_value=self.box.home
        ):
            self.assertEqual(graph.claude_command({}), [str(native)])
            native.unlink()
            with self.assertRaises(graph.RunnerError):
                graph.claude_command({})

    def test_a_usage_level_before_the_start_writes_the_pause_without_running_a_node(self):
        self.usage(week=98)
        code, out = self.run_graph("run")
        self.assertEqual(code, 75, out)
        self.assertFalse(self.calls.exists())
        self.assertIn("weekly limit at 98%", (self.project / "PROGRESS.md").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(self.paths.graph.read_text(encoding="utf-8"))["status"], "paused_usage")


# ---------------------------------------------------------------- installer status line
INSTALL_RUNNER = """
import os, runpy, sys
from pathlib import Path
home, script = Path(sys.argv[1]).resolve(), sys.argv[2]
if Path.home().resolve() != home:
    sys.exit(3)
sys.argv = [script] + sys.argv[3:]
runpy.run_path(script, run_name="__main__")
"""


class InstallStatuslineTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(git=False).start()
        self.addCleanup(self.box.close)
        self.claude = self.box.home / ".claude"
        self.assertNotEqual(self.box.home.resolve(), REAL_HOME)

    def install(self, *args):
        proc = subprocess.run(
            [sys.executable, "-c", INSTALL_RUNNER, str(self.box.home), str(ROOT / "install.py"), *args],
            cwd=self.box.root,
            env=self.box.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def settings(self):
        return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))

    def test_the_users_status_line_is_chained_and_restored_on_uninstall(self):
        self.claude.mkdir(parents=True)
        mine = {"type": "command", "command": "echo mine", "padding": 1}
        (self.claude / "settings.json").write_text(json.dumps({"statusLine": mine}), encoding="utf-8")
        out = self.install()
        self.assertIn("your own status line runs after it", out)
        line = self.settings()["statusLine"]
        self.assertIn("harness_statusline.py", line["command"])
        self.assertEqual(line["padding"], 1)
        chain = self.claude / "hooks" / "harness_statusline_chain.json"
        self.assertEqual(json.loads(chain.read_text(encoding="utf-8")), {"command": "echo mine"})
        self.install()
        self.assertEqual(json.loads(chain.read_text(encoding="utf-8")), {"command": "echo mine"})
        self.install("--uninstall")
        self.assertEqual(self.settings()["statusLine"], mine)
        self.assertFalse(chain.exists())

    def test_without_a_status_line_the_kits_one_is_added_and_removed(self):
        self.install()
        self.assertIn("harness_statusline.py", self.settings()["statusLine"]["command"])
        self.assertFalse((self.claude / "hooks" / "harness_statusline_chain.json").exists())
        self.install("--uninstall")
        self.assertNotIn("statusLine", self.settings())

    def test_no_statusline_leaves_the_setting_alone(self):
        self.install("--no-statusline")
        self.assertNotIn("statusLine", self.settings())


if __name__ == "__main__":
    unittest.main()
