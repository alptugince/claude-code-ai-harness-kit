"""Tests for harness_usage (transcript parsing, per-turn stats, session report) and the hookkit helpers."""

import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

# Works under `unittest discover -s tests`, `python -m unittest tests.test_usage` and `python tests/test_usage.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent))
hookkit = importlib.import_module("hookkit")  # also puts claude/hooks on sys.path
usage = importlib.import_module("harness_usage")
HOOKS, Sandbox, Transcript = hookkit.HOOKS, hookkit.Sandbox, hookkit.Transcript

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
EMPTY_SUMMARY = {
    "title": None,
    "started": None,
    "models": {},
    "first_ctx": 0,
    "median_ctx": 0,
    "max_ctx": 0,
    "calls": 0,
    "single_tool_calls": 0,
    "subagents": [],
}


def user_entry(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def assistant_entry(msg_id, model, **usage_fields):
    message = {"id": msg_id, "model": model, "usage": usage_fields, "content": [{"type": "text", "text": "x"}]}
    return {"type": "assistant", "message": message}


class TmpCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def save(self, transcript, name="t.jsonl"):
        return transcript.save(self.tmp / name)

    def jsonl(self, *lines, name="t.jsonl"):
        path = self.tmp / name
        path.write_bytes(b"".join(line + b"\n" for line in lines))
        return path


class ReadEntriesTest(TmpCase):
    def test_skips_lines_that_are_not_json_objects(self):
        path = self.jsonl(b'{"a": 1}', b"", b"not json", b"[1, 2]", b'"text"', b'{"bad": "\xff"}', b'{"b": 2}')
        self.assertEqual(list(usage.read_entries(path)), [{"a": 1}, {"b": 2}])

    def test_last_line_without_newline_is_read(self):
        path = self.tmp / "t.jsonl"
        path.write_bytes(b'{"a": 1}\n{"b": 2}')
        self.assertEqual(list(usage.read_entries(path)), [{"a": 1}, {"b": 2}])

    def test_unreadable_input_yields_nothing(self):
        self.assertEqual(list(usage.read_entries(self.tmp / "missing.jsonl")), [])
        self.assertEqual(list(usage.read_entries(None)), [])
        self.assertEqual(list(usage.read_entries("")), [])
        self.assertEqual(list(usage.read_entries("bad\x00path")), [])
        self.assertEqual(list(usage.read_entries(self.tmp)), [])

    def numbered(self):
        lines = [json.dumps({"n": n, "pad": "x" * 40}).encode() for n in range(4)]
        return lines, self.jsonl(*lines)

    def window_numbers(self, path, window):
        return [entry["n"] for entry in usage.read_entries(path, tail_bytes=window)]

    def test_tail_drops_the_partial_first_line(self):
        lines, path = self.numbered()
        last_two = len(lines[3]) + 1 + len(lines[2]) + 1
        self.assertEqual(self.window_numbers(path, last_two + 10), [2, 3])
        self.assertEqual(self.window_numbers(path, last_two + 1), [2, 3])
        self.assertEqual(self.window_numbers(path, last_two - 1), [3])

    def test_tail_starting_on_a_line_boundary_keeps_that_line(self):
        lines, path = self.numbered()
        last_two = len(lines[3]) + 1 + len(lines[2]) + 1
        self.assertEqual(self.window_numbers(path, last_two), [2, 3])

    def test_file_that_fits_the_tail_is_read_whole(self):
        _, path = self.numbered()
        size = path.stat().st_size
        self.assertEqual(self.window_numbers(path, size), [0, 1, 2, 3])
        self.assertEqual(self.window_numbers(path, size + 1000), [0, 1, 2, 3])
        self.assertEqual(self.window_numbers(path, size - 1), [1, 2, 3])

    def test_tail_inside_a_single_long_line_yields_nothing(self):
        path = self.jsonl(json.dumps({"pad": "x" * 100}).encode())
        self.assertEqual(list(usage.read_entries(path, tail_bytes=50)), [])
        self.assertEqual(list(usage.read_entries(path, tail_bytes=0)), [])


class LastCallTest(TmpCase):
    def test_returns_model_context_and_output_of_the_last_call(self):
        transcript = Transcript().prompt("go")
        transcript.call(ctx=50000, output=100).tool_result()
        transcript.call(model=SONNET, ctx=64000, output=900, tools=3)
        self.assertEqual(
            usage.last_call(self.save(transcript)), {"model": SONNET, "ctx": 64000, "output": 900}
        )

    def test_context_is_input_plus_cache_creation_plus_cache_read(self):
        entry = assistant_entry(
            "m1",
            OPUS,
            input_tokens=7,
            cache_creation_input_tokens=11,
            cache_read_input_tokens=13,
            output_tokens=17,
        )
        path = self.jsonl(json.dumps(entry).encode())
        self.assertEqual(usage.last_call(path), {"model": OPUS, "ctx": 31, "output": 17})

    def test_missing_or_non_numeric_usage_fields_count_as_zero(self):
        entry = assistant_entry("m1", OPUS, input_tokens="5", cache_read_input_tokens=40, output_tokens=None)
        path = self.jsonl(json.dumps(entry).encode())
        self.assertEqual(usage.last_call(path), {"model": OPUS, "ctx": 40, "output": 0})

    def test_entries_without_a_usable_message_id_each_count_as_a_call(self):
        transcript = Transcript()
        transcript.entries.append(assistant_entry(["not", "a", "string"], OPUS, input_tokens=5))
        transcript.entries.append(assistant_entry(None, OPUS, input_tokens=6))
        path = self.save(transcript)
        self.assertEqual(usage.last_call(path), {"model": OPUS, "ctx": 6, "output": 0})
        self.assertEqual(usage.summarize(path)["calls"], 2)

    def test_nothing_to_report_returns_none(self):
        self.assertIsNone(usage.last_call(self.tmp / "missing.jsonl"))
        self.assertIsNone(usage.last_call(None))
        self.assertIsNone(usage.last_call(self.save(Transcript().prompt("only a prompt"))))
        self.assertIsNone(usage.last_call(self.jsonl()))

    def test_synthetic_messages_are_not_api_calls(self):
        transcript = Transcript().prompt("go").call(ctx=70000, output=300)
        transcript.entries.append(assistant_entry("synthetic-1", "<synthetic>"))
        self.assertEqual(usage.last_call(self.save(transcript)), {"model": OPUS, "ctx": 70000, "output": 300})

    def test_only_the_tail_is_read(self):
        transcript = Transcript().prompt("go")
        transcript.call(ctx=50000, output=100).tool_result().call(ctx=60000, output=200)
        path = self.save(transcript)
        last_line = path.read_bytes().splitlines()[-1]
        self.assertEqual(usage.last_call(path, tail_bytes=len(last_line) + 5)["ctx"], 60000)
        self.assertIsNone(usage.last_call(path, tail_bytes=len(last_line) - 1))


class TurnStatsTest(TmpCase):
    ZERO = {"calls": 0, "ctx_sum": 0, "last_ctx": 0, "model": None}

    def test_counts_only_the_calls_after_the_last_prompt(self):
        transcript = Transcript().prompt("first")
        transcript.call(ctx=50000).tool_result().call(ctx=60000).tool_result()
        transcript.prompt("second")
        transcript.call(model=SONNET, ctx=70000).tool_result().call(ctx=80000, tools=3).tool_result()
        transcript.call(ctx=90000, tools=0)
        stats = usage.turn_stats(self.save(transcript))
        self.assertEqual(stats, {"calls": 3, "ctx_sum": 240000, "last_ctx": 90000, "model": OPUS})

    def test_tool_results_do_not_start_a_turn(self):
        transcript = Transcript().prompt("go")
        for ctx in (10000, 20000, 30000):
            transcript.call(ctx=ctx).tool_result()
        stats = usage.turn_stats(self.save(transcript))
        self.assertEqual(stats["calls"], 3)
        self.assertEqual(stats["ctx_sum"], 60000)

    def test_a_tool_result_with_extra_text_is_still_a_tool_result(self):
        transcript = Transcript().prompt("go").call(ctx=10000)
        blocks = [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}, {"type": "text", "text": "note"}]
        transcript.entries.append(user_entry(blocks))
        transcript.call(ctx=20000)
        self.assertEqual(usage.turn_stats(self.save(transcript))["calls"], 2)

    def test_without_a_prompt_the_whole_tail_counts(self):
        transcript = Transcript().call(ctx=10000).tool_result().call(model=SONNET, ctx=20000)
        stats = usage.turn_stats(self.save(transcript))
        self.assertEqual(stats, {"calls": 2, "ctx_sum": 30000, "last_ctx": 20000, "model": SONNET})

    def test_a_prompt_before_the_tail_leaves_the_calls_in_the_tail(self):
        transcript = Transcript().prompt("go")
        for number in range(1, 7):
            transcript.call(ctx=number * 10000).tool_result()
        path = self.save(transcript)
        last_six_lines = path.read_bytes().splitlines()[-6:]
        window = sum(len(line) + 1 for line in last_six_lines) + 5
        stats = usage.turn_stats(path, tail_bytes=window)
        self.assertEqual(stats, {"calls": 3, "ctx_sum": 150000, "last_ctx": 60000, "model": OPUS})
        self.assertEqual(usage.turn_stats(path)["calls"], 6)

    def test_a_call_spanning_several_entries_counts_once(self):
        transcript = Transcript().prompt("go").call(ctx=40000, tools=4)
        self.assertEqual(usage.turn_stats(self.save(transcript))["calls"], 1)

    def test_hook_feedback_and_task_notifications_do_not_start_a_turn(self):
        transcript = Transcript().prompt("go")
        transcript.call(ctx=50000).tool_result().call(ctx=60000)
        transcript.meta().call(ctx=70000)
        transcript.notification().call(ctx=80000)
        path = self.save(transcript)
        self.assertEqual(usage.turn_stats(path)["calls"], 4)
        transcript.prompt("again").call(ctx=90000)
        self.assertEqual(usage.turn_stats(self.save(transcript))["calls"], 1)

    def test_a_prompt_with_an_image_starts_a_turn(self):
        transcript = Transcript().prompt("go").call(ctx=10000).tool_result().call(ctx=20000)
        blocks = [{"type": "image", "source": {"type": "base64", "data": "AAAA"}}, {"type": "text", "text": "look"}]
        transcript.entries.append(user_entry(blocks, origin={"kind": "human"}))
        transcript.call(ctx=30000)
        stats = usage.turn_stats(self.save(transcript))
        self.assertEqual(stats, {"calls": 1, "ctx_sum": 30000, "last_ctx": 30000, "model": OPUS})

    def test_a_prompt_without_calls_after_it(self):
        transcript = Transcript().prompt("go").call(ctx=10000).prompt("again")
        self.assertEqual(usage.turn_stats(self.save(transcript)), self.ZERO)

    def test_nothing_parses(self):
        self.assertEqual(usage.turn_stats(self.tmp / "missing.jsonl"), self.ZERO)
        self.assertEqual(usage.turn_stats(None), self.ZERO)
        self.assertEqual(usage.turn_stats(self.jsonl(b"garbage", b"[]")), self.ZERO)


class SummarizeTest(TmpCase):
    def main_transcript(self):
        transcript = Transcript().title("Draft").prompt("build it")
        transcript.call(ctx=50000, output=1000, tools=1).tool_result()
        transcript.call(ctx=100000, output=2000, tools=3).tool_result().tool_result().tool_result()
        transcript.call(model=SONNET, ctx=110000, output=3000, tools=1).tool_result()
        transcript.call(ctx=150000, output=4000, tools=0)
        return transcript.title("Final title")

    def test_totals_per_model_and_context_statistics(self):
        summary = usage.summarize(self.save(self.main_transcript()))
        self.assertEqual(summary["title"], "Final title")
        self.assertEqual(summary["started"], "2026-01-01")
        self.assertEqual(summary["calls"], 4)
        self.assertEqual(summary["first_ctx"], 50000)
        self.assertEqual(summary["median_ctx"], 105000)
        self.assertEqual(summary["max_ctx"], 150000)
        self.assertEqual(summary["single_tool_calls"], 2)
        self.assertEqual(
            summary["models"],
            {
                OPUS: {"calls": 3, "input": 6, "cache_write": 3000, "cache_read": 296994, "output": 7000},
                SONNET: {"calls": 1, "input": 2, "cache_write": 1000, "cache_read": 108998, "output": 3000},
            },
        )
        self.assertEqual(summary["subagents"], [])

    def test_median_of_an_odd_number_of_calls_is_the_middle_one(self):
        transcript = Transcript()
        for ctx in (90000, 10000, 40000):
            transcript.call(ctx=ctx, tools=0)
        summary = usage.summarize(self.save(transcript))
        self.assertEqual((summary["first_ctx"], summary["median_ctx"], summary["max_ctx"]), (90000, 40000, 90000))

    def test_usage_counts_once_per_message_id_even_when_entries_are_interleaved(self):
        transcript = Transcript().prompt("go").call(ctx=80000, output=700, tools=2, msg_id="m1")
        transcript.tool_result().tool_result()
        prompt, first, second, result_a, result_b = transcript.entries
        transcript.entries[:] = [prompt, first, result_a, second, result_b]
        path = self.save(transcript)
        summary = usage.summarize(path)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["single_tool_calls"], 0)
        self.assertEqual(summary["models"][OPUS]["output"], 700)
        self.assertEqual(usage.turn_stats(path)["calls"], 1)

    def test_unknown_model_and_synthetic_messages(self):
        transcript = Transcript().call(ctx=10000, tools=0)
        transcript.entries.append(assistant_entry("m-x", None, input_tokens=5, output_tokens=6))
        transcript.entries.append(assistant_entry("m-synthetic", "<synthetic>", input_tokens=9))
        models = usage.summarize(self.save(transcript))["models"]
        self.assertEqual(set(models), {OPUS, "unknown"})
        self.assertEqual(models["unknown"], {"calls": 1, "input": 5, "cache_write": 0, "cache_read": 0, "output": 6})

    def test_subagents_are_summarized_one_level_deep(self):
        main = self.save(self.main_transcript(), "project/s1.jsonl")
        folder = self.tmp / "project" / "s1" / "subagents"
        older = Transcript().prompt("review").call(model=SONNET, ctx=20000, output=500).tool_result()
        older.call(model=SONNET, ctx=30000, output=500, tools=0)
        newer = Transcript().prompt("explore").call(model="claude-haiku-5-5", ctx=9000, output=50, tools=2)
        older_path = older.save(folder / "agent-a.jsonl")
        newer_path = newer.save(folder / "agent-b.jsonl")
        os.utime(older_path, (1_800_000_000, 1_800_000_000))
        os.utime(newer_path, (1_800_000_100, 1_800_000_100))
        (folder / "agent-a.meta.json").write_text('{"agentType": "reviewer"}', encoding="utf-8")
        Transcript().call(ctx=1000).save(folder / "agent-a" / "subagents" / "deeper.jsonl")
        summary = usage.summarize(main)
        self.assertEqual([sub["calls"] for sub in summary["subagents"]], [2, 1])
        first, second = summary["subagents"]
        self.assertEqual(first["models"][SONNET]["cache_read"], 47996)
        self.assertEqual(first["max_ctx"], 30000)
        haiku = {"calls": 1, "input": 2, "cache_write": 1000, "cache_read": 7998, "output": 50}
        self.assertEqual(second["models"], {"claude-haiku-5-5": haiku})
        self.assertEqual(second["single_tool_calls"], 0)
        self.assertEqual(first["subagents"], [])
        self.assertEqual(second["subagents"], [])
        self.assertEqual(summary["calls"], 4)

    def test_main_transcript_without_a_subagent_folder(self):
        self.assertEqual(usage.summarize(self.save(self.main_transcript()))["subagents"], [])

    def test_missing_or_empty_transcript(self):
        self.assertEqual(usage.summarize(self.tmp / "missing.jsonl"), EMPTY_SUMMARY)
        self.assertEqual(usage.summarize(None), EMPTY_SUMMARY)
        self.assertEqual(usage.summarize(self.jsonl()), EMPTY_SUMMARY)

    def test_title_and_start_come_from_whatever_entries_exist(self):
        transcript = Transcript(day="2026-02-03").prompt("go")
        transcript.entries.insert(0, {"type": "custom-title", "customTitle": "  "})
        summary = usage.summarize(self.save(transcript))
        self.assertIsNone(summary["title"])
        self.assertEqual(summary["started"], "2026-02-03")


class ProjectSlugTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_windows_path(self):
        self.assertEqual(
            usage.project_slug(r"C:\Users\user\Projects\ai-harness-kit"), "C--Users-user-Projects-ai-harness-kit"
        )
        self.assertEqual(
            usage.project_slug("C:/Users/user/Code/demo-game"),
            "C--Users-user-Code-demo-game",
        )
        self.assertEqual(
            usage.project_slug("C:\\Users\\user\\My Projects\\a_b.c\\"), "C--Users-user-My-Projects-a-b-c"
        )

    @unittest.skipIf(os.name == "nt", "POSIX paths")
    def test_posix_path(self):
        self.assertEqual(usage.project_slug("/home/user/my project/a_b.c/"), "-home-user-my-project-a-b-c")

    def test_relative_path_is_made_absolute(self):
        self.assertEqual(usage.project_slug("."), usage.project_slug(os.getcwd()))
        self.assertEqual(usage.project_slug(Path("sub")), usage.project_slug(os.path.join(os.getcwd(), "sub")))
        self.assertRegex(usage.project_slug("."), r"^[A-Za-z0-9-]+$")


class SessionFilesTest(TmpCase):
    def test_main_transcripts_newest_first(self):
        project = self.tmp / "work" / "app"
        root = self.tmp / "projects"
        folder = root / usage.project_slug(project)
        for name, stamp in (("a", 1_800_000_000), ("b", 1_800_000_300), ("c", 1_800_000_200)):
            path = Transcript().call().save(folder / f"{name}.jsonl")
            os.utime(path, (stamp, stamp))
        (folder / "notes.txt").write_text("x", encoding="utf-8")
        (folder / "dir.jsonl").mkdir()
        Transcript().call().save(folder / "a" / "subagents" / "agent-1.jsonl")
        Transcript().call().save(root / "other-project" / "z.jsonl")
        names = [path.name for path in usage.session_files(project, root)]
        self.assertEqual(names, ["b.jsonl", "c.jsonl", "a.jsonl"])

    def test_unknown_project_has_no_sessions(self):
        self.assertEqual(usage.session_files(self.tmp / "nothing", self.tmp / "projects"), [])

    def test_default_root_is_dot_claude_projects_in_the_home_folder(self):
        project = self.tmp / "app"
        path = Transcript().call().save(self.tmp / ".claude" / "projects" / usage.project_slug(project) / "s.jsonl")
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp), "USERPROFILE": str(self.tmp)}):
            self.assertEqual(usage.session_files(project), [Path(path)])


class FormatTest(unittest.TestCase):
    def test_compact_counts(self):
        cases = {
            0: "0",
            999: "999",
            1000: "1.0k",
            8838: "8.8k",
            52388: "52.4k",
            112034: "112.0k",
            999949: "999.9k",
            999950: "1.00M",
            5987371: "5.99M",
            16640000: "16.64M",
        }
        for value, text in cases.items():
            self.assertEqual(usage.fmt(value), text, value)
        self.assertEqual(usage.fmt(105000.0), "105.0k")
        self.assertEqual(usage.fmt(0.5), "0")


class ImportTest(unittest.TestCase):
    def test_importing_the_module_prints_and_writes_nothing(self):
        code = "import harness_usage"
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=HOOKS,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))


class CliTest(unittest.TestCase):
    FIRST = "aaaaaaaa-1111-4111-8111-111111111111"
    SECOND = "bbbbbbbb-2222-4222-8222-222222222222"
    EXPECTED_BOTH = "\n".join(
        [
            "bbbbbbbb  2026-01-02  Second task",
            "  claude-opus-5-5  calls 1  cache_read 59.0k  cache_write 1.0k  output 800",
            "  claude-sonnet-5-5  calls 1  cache_read 63.0k  cache_write 1.0k  output 200",
            "  all  calls 2  ctx first 60.0k median 62.0k max 64.0k  single-tool 2/2",
            "aaaaaaaa  2026-01-01  First task",
            "  claude-opus-5-5  calls 4  ctx first 50.0k median 105.0k max 150.0k"
            "  cache_read 406.0k  cache_write 4.0k  output 10.0k  single-tool 2/4",
            "  sub claude-sonnet-5-5  calls 2  cache_read 48.0k  cache_write 2.0k  output 1.0k",
            "",
            "total  claude-opus-5-5  calls 5  cache_read 465.0k  cache_write 5.0k  output 10.8k",
            "total  claude-sonnet-5-5  calls 3  cache_read 111.0k  cache_write 3.0k  output 1.2k",
            "",
        ]
    )

    def setUp(self):
        self.box = Sandbox(git=False).start()
        self.addCleanup(self.box.close)
        self.root = self.box.home / ".claude" / "projects"
        self.folder = self.root / usage.project_slug(self.box.project)

    def session(self, session_id, transcript, age):
        """Save a main transcript; the larger the age, the older its modification time."""
        path = transcript.save(self.folder / f"{session_id}.jsonl")
        stamp = 1_800_000_000 - age
        os.utime(path, (stamp, stamp))
        return path

    def two_sessions(self):
        first = Transcript(day="2026-01-01").title("First task").prompt("build it")
        first.call(ctx=50000, output=1000, tools=1).tool_result()
        first.call(ctx=100000, output=2000, tools=3).tool_result().tool_result().tool_result()
        first.call(ctx=110000, output=3000, tools=1).tool_result()
        first.call(ctx=150000, output=4000, tools=0)
        self.session(self.FIRST, first, age=100)
        sub = Transcript(day="2026-01-01").prompt("review").call(model=SONNET, ctx=20000, output=500).tool_result()
        sub.call(model=SONNET, ctx=30000, output=500, tools=0)
        sub.save(self.folder / self.FIRST / "subagents" / "agent-a1.jsonl")
        second = Transcript(day="2026-01-02").title("Second task").prompt("next")
        second.call(ctx=60000, output=800, tools=1).tool_result()
        second.call(model=SONNET, ctx=64000, output=200, tools=1)
        self.session(self.SECOND, second, age=50)

    def cli(self, *args):
        proc = subprocess.run(
            [sys.executable, str(HOOKS / "harness_usage.py"), *args],
            cwd=self.box.project,
            env=self.box.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def test_reports_each_session_newest_first_with_subagents_and_totals(self):
        self.two_sessions()
        code, out, err = self.cli("--project", str(self.box.project), "--projects-root", str(self.root))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, self.EXPECTED_BOTH)

    def test_defaults_are_the_current_directory_and_the_home_projects_folder(self):
        self.two_sessions()
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, self.EXPECTED_BOTH)

    def test_last_limits_the_sessions_and_the_totals(self):
        self.two_sessions()
        code, out, _ = self.cli("--last", "1")
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "\n".join(
                [
                    "bbbbbbbb  2026-01-02  Second task",
                    "  claude-opus-5-5  calls 1  cache_read 59.0k  cache_write 1.0k  output 800",
                    "  claude-sonnet-5-5  calls 1  cache_read 63.0k  cache_write 1.0k  output 200",
                    "  all  calls 2  ctx first 60.0k median 62.0k max 64.0k  single-tool 2/2",
                    "",
                    "total  claude-opus-5-5  calls 1  cache_read 59.0k  cache_write 1.0k  output 800",
                    "total  claude-sonnet-5-5  calls 1  cache_read 63.0k  cache_write 1.0k  output 200",
                    "",
                ]
            ),
        )

    def test_five_sessions_are_shown_by_default(self):
        for number in range(7):
            transcript = Transcript().title(f"Task {number}").prompt("go").call(ctx=10000, tools=0)
            self.session(f"{number:08d}-0000-4000-8000-000000000000", transcript, age=100 - number)
        code, out, _ = self.cli()
        self.assertEqual(code, 0)
        headers = re.findall(r"^(\d{8})  ", out, flags=re.MULTILINE)
        self.assertEqual(headers, ["00000006", "00000005", "00000004", "00000003", "00000002"])
        self.assertEqual(re.findall(r"^total  .*calls (\d+)", out, flags=re.MULTILINE), ["5"])

    def test_session_selects_by_id_prefix_before_last_applies(self):
        self.two_sessions()
        code, out, _ = self.cli("--session", "aaaa", "--last", "1")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "aaaaaaaa  2026-01-01  First task")
        self.assertNotIn("bbbbbbbb", out)

    def test_unknown_session_exits_with_one_line(self):
        self.two_sessions()
        code, out, err = self.cli("--session", "zzzz")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("zzzz", err)

    def test_no_transcript_exits_with_one_line(self):
        code, out, err = self.cli()
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertTrue(err.startswith("harness_usage: no transcript"))
        self.assertIn(usage.project_slug(self.box.project), err)

    def test_last_must_be_positive(self):
        self.two_sessions()
        code, _, err = self.cli("--last", "0")
        self.assertEqual(code, 2)
        self.assertIn("--last must be at least 1", err)

    def test_session_with_a_title_but_no_calls_or_dates(self):
        transcript = Transcript().title("Başlık\nüç satır")
        transcript.entries.insert(0, {"type": "queue-operation", "operation": "enqueue"})
        self.session("cccccccc-3333-4333-8333-333333333333", transcript, age=0)
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "cccccccc  -  Başlık üç satır\n  no API calls\n")

    def test_session_without_a_title(self):
        transcript = Transcript(day="2026-05-06").call(ctx=1500, tools=0)
        self.session("dddddddd-4444-4444-8444-444444444444", transcript, age=0)
        _, out, _ = self.cli()
        self.assertEqual(out.splitlines()[0], "dddddddd  2026-05-06  (no title)")
        self.assertIn("ctx first 1.5k median 1.5k max 1.5k", out)

    def test_hook_runner_of_the_sandbox_runs_the_report(self):
        code, out, err = self.box.run("harness_usage.py", {})
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("harness_usage: no transcript"))
        self.two_sessions()
        code, out, err = self.box.run("harness_usage.py", {})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, self.EXPECTED_BOTH)


class SandboxTest(unittest.TestCase):
    def test_environment_points_at_the_temp_home_and_project(self):
        with Sandbox(git=False) as box:
            root = box.root
            self.assertTrue(box.home.is_dir() and box.project.is_dir())
            self.assertEqual(box.env["HOME"], str(box.home))
            self.assertEqual(box.env["USERPROFILE"], str(box.home))
            self.assertEqual(box.env["CLAUDE_PROJECT_DIR"], str(box.project))
            self.assertEqual(box.home.parent, box.project.parent)
        self.assertFalse(root.exists())

    def test_git_and_harness_variables_of_the_caller_are_dropped(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nowhere", "HARNESS_EXECUTOR": "opus", "KEEP_ME": "1"}):
            with Sandbox(git=False) as box:
                self.assertNotIn("GIT_DIR", box.env)
                self.assertNotIn("HARNESS_EXECUTOR", box.env)
                self.assertEqual(box.env["KEEP_ME"], "1")

    def test_git_sandbox_has_a_head_commit_and_the_readme(self):
        with Sandbox() as box:
            self.assertEqual(box.git("ls-files").split(), ["README.md"])
            self.assertEqual(box.git("log", "--format=%s").split(), ["init"])
            self.assertRegex(box.git("rev-parse", "--verify", "HEAD").strip(), r"^[0-9a-f]{40}$")
            self.assertEqual(box.git("status", "--porcelain"), "")

    def test_commit_moves_head_even_without_changes(self):
        with Sandbox() as box:
            before = box.git("rev-parse", "HEAD").strip()
            box.write("src/a.txt", "one\ntwo\n")
            added = box.commit("add a")
            self.assertEqual(added, box.git("rev-parse", "HEAD").strip())
            self.assertNotEqual(added, before)
            self.assertEqual(box.git("show", "--format=", "--name-only", "HEAD").split(), ["src/a.txt"])
            self.assertNotEqual(box.commit(), added)
            self.assertEqual(box.git("log", "--format=%s").splitlines(), ["c", "add a", "init"])

    def test_sandbox_without_git_is_not_inside_a_repository(self):
        with Sandbox(git=False) as box:
            self.assertFalse((box.project / ".git").exists())
            with self.assertRaises(RuntimeError):
                box.git("rev-parse", "--git-dir")

    def test_git_does_not_look_for_a_repository_above_the_sandbox(self):
        with Sandbox() as outer:
            with mock.patch.object(tempfile, "tempdir", str(outer.project)):
                with Sandbox(git=False) as box:
                    self.assertEqual(box.root.parent, outer.project)
                    self.assertEqual(outer.git("rev-parse", "--is-inside-work-tree").strip(), "true")
                    with self.assertRaises(RuntimeError):
                        box.git("rev-parse", "--git-dir")

    def test_write_keeps_bytes_and_line_ends(self):
        with Sandbox(git=False) as box:
            self.assertEqual(box.write("a/b.txt", "x\ny\n").read_bytes(), b"x\ny\n")
            self.assertEqual(box.write("bin.dat", b"\x00\x01\xff").read_bytes(), b"\x00\x01\xff")
            self.assertEqual(box.write("u.txt", "ş").read_bytes(), "ş".encode("utf-8"))

    def test_run_sends_the_event_with_defaults_and_returns_code_and_streams(self):
        with Sandbox(git=False) as box:
            script = box.write(
                "echo.py",
                "import json, os, sys\n"
                "print(json.dumps({'event': json.load(sys.stdin), 'cwd': os.getcwd(), 'home': os.environ['HOME'],\n"
                "                  'project': os.environ['CLAUDE_PROJECT_DIR'], 'extra': os.environ.get('EXTRA')}))\n"
                "sys.stderr.write('warned')\n"
                "sys.exit(3)\n",
            )
            event = {"hook_event_name": "Stop", "session_id": "other"}
            code, out, err = box.run(str(script), event, env={"EXTRA": "x"})
            self.assertEqual((code, err), (3, "warned"))
            seen = json.loads(out)
            self.assertEqual(seen["event"], {**event, "cwd": str(box.project)})
            self.assertTrue(os.path.samefile(seen["cwd"], box.project))
            self.assertEqual((seen["home"], seen["project"], seen["extra"]), (str(box.home), str(box.project), "x"))
            _, out, _ = box.run(str(script), {})
            self.assertEqual(json.loads(out)["event"], {"cwd": str(box.project), "session_id": "s1"})
            self.assertIsNone(json.loads(out)["extra"])


class TranscriptBuilderTest(TmpCase):
    def test_call_usage_adds_up_to_ctx(self):
        for ctx in (100000, 1002, 1001, 500, 1):
            fields = Transcript().call(ctx=ctx, output=42, tools=0).entries[0]["message"]["usage"]
            parts = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            self.assertEqual(sum(fields[part] for part in parts), ctx)
            self.assertEqual(fields["output_tokens"], 42)
        fields = Transcript().call(ctx=100000).entries[0]["message"]["usage"]
        self.assertEqual(
            (fields["input_tokens"], fields["cache_creation_input_tokens"], fields["cache_read_input_tokens"]),
            (2, 1000, 98998),
        )

    def test_call_with_several_tools_writes_one_entry_per_tool_use(self):
        entries = Transcript().call(tools=3, msg_id="m1").entries
        self.assertEqual(len(entries), 3)
        self.assertEqual({entry["message"]["id"] for entry in entries}, {"m1"})
        self.assertEqual(len({json.dumps(entry["message"]["usage"]) for entry in entries}), 1)
        blocks = [entry["message"]["content"] for entry in entries]
        self.assertTrue(all(len(content) == 1 and content[0]["type"] == "tool_use" for content in blocks))
        self.assertEqual(len({content[0]["id"] for content in blocks}), 3)

    def test_call_without_tools_ends_in_text_and_ids_differ_per_call(self):
        transcript = Transcript().call(tools=0).call(tools=0)
        first, second = transcript.entries
        self.assertEqual(first["message"]["content"][0]["type"], "text")
        self.assertNotEqual(first["message"]["id"], second["message"]["id"])
        self.assertTrue(first["message"]["id"].startswith("msg_"))

    def test_tool_results_answer_the_oldest_open_tool_use(self):
        transcript = Transcript().call(tools=2).tool_result("first").tool_result("second")
        uses = [entry["message"]["content"][0]["id"] for entry in transcript.entries[:2]]
        answers = [entry["message"]["content"][0] for entry in transcript.entries[2:]]
        self.assertEqual([a["tool_use_id"] for a in answers], uses)
        self.assertEqual([a["content"] for a in answers], ["first", "second"])
        self.assertTrue(all(a["type"] == "tool_result" for a in answers))

    def test_entry_shapes_and_clock(self):
        transcript = Transcript(day="2026-04-05").title("T").prompt("hello").meta().notification()
        title, prompt, meta, notice = transcript.entries
        self.assertEqual(title, {"type": "custom-title", "customTitle": "T"})
        self.assertEqual(prompt["message"], {"role": "user", "content": "hello"})
        self.assertEqual(prompt["origin"], {"kind": "human"})
        self.assertTrue(meta["isMeta"])
        self.assertEqual(notice["origin"]["kind"], "task-notification")
        stamps = [entry["timestamp"] for entry in transcript.entries[1:]]
        self.assertEqual(stamps, sorted(set(stamps)))
        self.assertTrue(stamps[0].startswith("2026-04-05T"))
        for stamp in stamps:
            datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ")

    def test_save_writes_jsonl_and_returns_the_given_path(self):
        transcript = Transcript().title("Ünï").prompt("go").call(tools=2)
        as_text = str(self.tmp / "deep" / "dir" / "t.jsonl")
        self.assertEqual(transcript.save(as_text), as_text)
        data = Path(as_text).read_bytes()
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual([json.loads(line) for line in data.decode("utf-8").splitlines()], transcript.entries)
        as_path = self.tmp / "other.jsonl"
        self.assertIs(transcript.save(as_path), as_path)


if __name__ == "__main__":
    unittest.main()
