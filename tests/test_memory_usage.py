"""Tests for memory_tool.py usage: synthetic transcripts in a temp home."""

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

from tests.hookkit import Sandbox, Transcript

TOOL = Path(__file__).resolve().parent.parent / "claude" / "skills" / "memory-dream" / "memory_tool.py"


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox(git=False).start()
        self.addCleanup(self.box.close)
        name = re.sub(r"[^A-Za-z0-9]", "-", str(self.box.project.resolve()))
        self.dir = self.box.home / ".claude" / "projects" / name

    def run_usage(self, *extra):
        proc = self.tool("usage", "--cwd", str(self.box.project), *extra)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def tool(self, *argv):
        return subprocess.run(
            [sys.executable, str(TOOL), *argv],
            env=self.box.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    @property
    def config(self):
        return self.box.home / ".claude" / "harness" / "config.json"

    @property
    def state(self):
        return self.box.home / ".claude" / "harness" / "state" / "self-learning.json"

    def session(self, name, finals, model="claude-opus-5-5"):
        t = Transcript()
        for ctx in finals:
            t.prompt("go").call(model=model, ctx=ctx, tools=0)
        t.save(self.dir / f"{name}.jsonl")
        return t

    def data(self, *extra):
        return json.loads(self.run_usage("--json", "--no-record", *extra))

    def test_learning_switch(self):
        self.assertIn("self-learning: on", self.tool("learning", "status").stdout)
        self.config.parent.mkdir(parents=True)
        self.config.write_text('{"keep": 1}', encoding="utf-8")
        self.assertIn("self-learning: off", self.tool("learning", "off").stdout)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), {"keep": 1, "self_learning": False})
        self.assertIn("self-learning: off", self.tool("learning", "status").stdout)
        self.assertIn("self-learning: on", self.tool("learning", "on").stdout)
        self.assertIs(json.loads(self.config.read_text(encoding="utf-8"))["self_learning"], True)

    def test_invalid_config_refused(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("{broken", encoding="utf-8")
        proc = self.tool("learning", "off")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.config.read_text(encoding="utf-8"), "{broken")

    def test_last_run_recorded(self):
        self.session("a", [50000])
        self.run_usage("--json", "--no-record")
        self.assertFalse(self.state.exists())
        self.run_usage("--json")
        self.assertIsInstance(json.loads(self.state.read_text(encoding="utf-8"))["last_run"], float)
        self.assertNotIn("never", self.tool("learning", "status").stdout)

    def test_context_formula_and_dedupe(self):
        t = Transcript()
        t.prompt("go").call(ctx=40000, tools=2, msg_id="m1").tool_result().tool_result()
        t.call(ctx=60000, output=7, tools=0)
        t.save(self.dir / "a.jsonl")
        row = self.data()["sessions"][0]
        self.assertEqual(row["calls"], 2)
        self.assertEqual(row["final_context"], 60000)
        self.assertEqual(row["peak_context"], 60000)
        self.assertEqual(row["reread"]["opus"], 100000)
        self.assertEqual(row["output"], 507)
        self.assertEqual(row["turn_reread"], [100000])

    def test_family_split(self):
        t = Transcript().prompt("go")
        t.call(model="claude-opus-5-5", ctx=10000, tools=0)
        t.call(model="claude-sonnet-5-5", ctx=20000, tools=0)
        t.call(model="claude-haiku-5", ctx=30000, tools=0)
        t.call(model="gpt-x", ctx=40000, tools=0)
        t.save(self.dir / "a.jsonl")
        reread = self.data()["sessions"][0]["reread"]
        self.assertEqual(reread, {"opus": 10000, "sonnet": 20000, "haiku": 30000, "other": 40000})

    def test_notes_and_dispatches(self):
        t = Transcript().prompt("go")
        t.meta("Harness: this turn has used a lot").meta("Harness: this Opus session has made 3 edits")
        t.meta("Harness: plan approved").meta("Harness: this conversation's context is large")
        t.call(tools=1)
        t.entries[-1]["message"]["content"] = [
            {"type": "tool_use", "id": "t1", "name": "Agent", "input": {"subagent_type": "worker"}},
            {"type": "tool_use", "id": "t2", "name": "Task", "input": {"subagent_type": "explorer"}},
        ]
        t.save(self.dir / "a.jsonl")
        totals = self.data()["totals"]
        self.assertEqual(totals["notes"], {"turn": 1, "edit": 1, "plan": 1, "context": 1})
        self.assertEqual(totals["dispatches"], {"worker": 1, "explorer": 1})

    def test_suggestions_round_and_minimum(self):
        for i, ctx in enumerate((157000, 163000, 171000)):
            self.session(f"s{i}", [ctx] * 2)
        out = self.data("--min-calls", "2")
        values = {s["key"]: s["value"] for s in out["suggestions"]}
        self.assertEqual(values["context_nudge_tokens"], 160000)
        self.assertEqual(values["opus_edit_nudge"], 2)
        text = self.run_usage("--min-calls", "2", "--no-record")
        self.assertIn("context_nudge_tokens: 160000", text)

    def suggested(self):
        return {s["key"]: s["value"] for s in self.data("--min-calls", "2")["suggestions"]}

    def test_turn_nudge_suggested_below_the_default_and_rounded_down(self):
        for i, ctx in enumerate((157000, 163000, 171000)):
            self.session(f"s{i}", [ctx] * 2)
        self.assertEqual(self.suggested()["turn_nudge_tokens"], 160000)

    def test_no_turn_nudge_at_or_above_the_default(self):
        for i in range(3):
            self.session(f"s{i}", [300000] * 2)
        self.assertNotIn("turn_nudge_tokens", self.suggested())

    def test_opus_edit_nudge_needs_opus_share_and_few_helpers(self):
        for i in range(3):
            self.session(f"o{i}", [50000] * 2)
        self.assertEqual(self.suggested()["opus_edit_nudge"], 2)

    def test_no_opus_edit_nudge_with_a_low_opus_share(self):
        for i in range(3):
            self.session(f"s{i}", [50000] * 2, model="claude-sonnet-5-5")
        self.assertNotIn("opus_edit_nudge", self.suggested())

    def test_no_opus_edit_nudge_when_helpers_are_used_enough(self):
        for i in range(3):
            t = Transcript().prompt("go").call(ctx=50000, tools=1)
            t.entries[-1]["message"]["content"] = [
                {"type": "tool_use", "id": f"t{i}", "name": "Agent", "input": {"subagent_type": "worker"}}
            ]
            t.prompt("again").call(ctx=50000, tools=0)
            t.save(self.dir / f"h{i}.jsonl")
        self.assertNotIn("opus_edit_nudge", self.suggested())

    def test_minimum_floor(self):
        for i in range(3):
            self.session(f"s{i}", [12000, 12000])
        values = {s["key"]: s["value"] for s in self.data("--min-calls", "2")["suggestions"]}
        self.assertEqual(values["context_nudge_tokens"], 30000)

    def test_not_enough_data(self):
        self.session("a", [50000] * 3)
        self.session("b", [50000] * 3)
        text = self.run_usage("--min-calls", "2", "--no-record")
        self.assertIn("not enough data", text)
        self.assertEqual(self.data("--min-calls", "2")["suggestions"], [])

    def test_json_flag(self):
        self.session("a", [50000])
        out = self.data()
        self.assertEqual(set(out), {"sessions", "qualifying", "totals", "enough_data", "suggestions"})


if __name__ == "__main__":
    unittest.main()
