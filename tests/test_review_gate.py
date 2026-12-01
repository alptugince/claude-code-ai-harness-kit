"""Tests for the review check of the Stop gate: git snapshots, growth, review state and the hook itself.

Every test runs in a Sandbox. The hook runs as a subprocess with the sandbox's home and project; the in-process
calls see the same environment and state folder, so the real ~/.claude is never read or written.
"""

import importlib
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

# Works under `unittest discover -s tests`, `python -m unittest tests.test_review_gate` and the file itself.
sys.path.insert(0, str(Path(__file__).resolve().parent))
hookkit = importlib.import_module("hookkit")  # also puts claude/hooks on sys.path
common = importlib.import_module("harness_common")
stop_gate = importlib.import_module("harness_stop_gate")
Sandbox = hookkit.Sandbox

SESSION = "s1"
RELEASED = "Harness review check: released without a review (block limit reached).\n"
EXPECTED_HELP = (
    "Harness review check: 1 files changed since the last review (120 added lines): src/app.py. Before reporting "
    'done, get a fresh-context review: Agent(subagent_type="reviewer", prompt="Goal: <what the change must do>. '
    "Unchanged: <what must not change>. Evidence: <tests and commands already run, with results>. Review "
    '`git diff` (and untracked files) for: <files>"). Fix blocking findings, then finish. If the user told you in '
    "this session to skip the review, say so in one line and finish; this check blocks once per change.\n"
)


def lines(count, word="line"):
    """count numbered, non-blank lines; lines(n) starts with lines(m) for m < n, so rewrites only append."""
    return "".join(f"{word} {n}\n" for n in range(count))


class SandboxCase(unittest.TestCase):
    """A Sandbox per test; os.environ and the harness's home paths point into it while the test runs."""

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

    def stop(self, **event):
        """Run the Stop hook: (exit code, stdout, stderr)."""
        return self.box.run("harness_stop_gate.py", {"hook_event_name": "Stop", "permission_mode": "default", **event})

    def review_state(self):
        return common.review_state_load(SESSION)

    def record_base(self):
        """The first Stop of the session records the review base and passes."""
        self.assertEqual(self.stop(), (0, "", ""))
        self.assertIsNotNone(self.review_state()["base"])

    def assert_passes(self, **event):
        self.assertEqual(self.stop(**event), (0, "", ""))

    def assert_blocks(self, *paths):
        code, out, err = self.stop()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn('Agent(subagent_type="reviewer"', err)
        for path in paths:
            self.assertIn(path, err)
        return err

    def commit_only(self, *paths):
        self.box.git("add", "--", *paths)
        self.box.git("commit", "-q", "-m", "partial")


class FirstStopTest(SandboxCase):
    def test_first_stop_records_the_base_and_passes_even_with_a_large_change(self):
        self.box.write("src/app.py", lines(200))
        self.record_base()
        state = self.review_state()
        self.assertEqual((state["base"]["files"], state["blocks"]), ({"src/app.py": 200}, 0))
        self.assert_passes()


class BlockAndReleaseTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.box.write("src/app.py", lines(5))
        self.box.commit("app")
        self.record_base()

    def test_large_tracked_change_blocks_once_then_releases(self):
        self.box.write("src/app.py", lines(125))
        self.assertIn("(120 added lines)", self.assert_blocks("src/app.py"))
        self.assertEqual(self.review_state()["blocks"], 1)
        self.assertEqual(self.stop(), (0, "", RELEASED))
        state = self.review_state()
        self.assertEqual((state["base"], state["blocks"]), (common.diff_snapshot(self.project), 0))
        self.assert_passes()

    def test_block_message_is_the_reviewer_request(self):
        self.box.write("src/app.py", lines(125))
        self.assertEqual(self.stop(), (2, "", EXPECTED_HELP))

    def test_listing_puts_the_largest_files_first_and_stops_at_fifteen(self):
        for number in range(16):
            self.box.write(f"src/m{number:02d}.py", lines(10))
        self.box.write("src/z.py", lines(50))
        listed = ", ".join(["src/z.py"] + [f"src/m{number:02d}.py" for number in range(14)]) + " and 2 more"
        err = self.assert_blocks()
        self.assertIn(f"17 files changed since the last review (210 added lines): {listed}. Before", err)

    def test_the_review_state_keeps_the_dispatch_snapshot(self):
        dispatch = {"head": None, "files": {"src/other.py": 3}}
        state = self.review_state()
        state["dispatch"] = dispatch
        common.review_state_save(SESSION, state)
        self.box.write("src/app.py", lines(125))
        self.assert_blocks("src/app.py")
        self.assertEqual(self.review_state()["dispatch"], dispatch)
        self.assertEqual(self.stop(), (0, "", RELEASED))
        self.assertEqual(self.review_state()["dispatch"], dispatch)

    def test_a_base_moved_to_the_current_snapshot_does_not_block(self):
        self.box.write("src/app.py", lines(200))
        state = self.review_state()
        state["base"] = common.diff_snapshot(self.project)
        common.review_state_save(SESSION, state)
        self.assert_passes()

    def test_blocks_reset_once_the_change_no_longer_needs_a_review(self):
        self.box.write("src/new.py", lines(120))
        self.assert_blocks("src/new.py")
        os.remove(self.project / "src" / "new.py")
        self.assert_passes()
        self.assertEqual(self.review_state()["blocks"], 0)
        self.box.write("src/new.py", lines(120))
        self.assert_blocks("src/new.py")

    def test_growth_adds_up_over_several_stops(self):
        self.box.write("src/app.py", lines(65))
        self.assert_passes()
        self.box.write("src/app.py", lines(105))
        self.assertIn("(100 added lines)", self.assert_blocks("src/app.py"))


class ThresholdTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.record_base()

    def write_files(self, count, size):
        for number in range(count):
            self.box.write(f"src/f{number}.py", lines(size))

    def test_three_files_with_ten_lines_each_block(self):
        self.write_files(3, 10)
        err = self.assert_blocks("src/f0.py", "src/f1.py", "src/f2.py")
        self.assertIn("3 files changed since the last review (30 added lines)", err)

    def test_three_files_with_five_lines_each_pass(self):
        self.write_files(3, 5)
        self.assert_passes()

    def test_two_files_with_forty_lines_each_pass(self):
        self.write_files(2, 40)
        self.assert_passes()

    def test_one_file_passes_at_99_lines_and_blocks_at_100(self):
        self.box.write("src/a.py", lines(99))
        self.assert_passes()
        self.box.write("src/a.py", lines(100))
        self.assert_blocks("src/a.py")

    def test_limits_come_from_the_config(self):
        self.box.write(".claude/harness.json", json.dumps({"review_min_lines": 10, "review_max_blocks": 2}))
        self.box.write("src/a.py", lines(10))
        self.assert_blocks("src/a.py")
        self.assert_blocks("src/a.py")
        self.assertEqual(self.stop(), (0, "", RELEASED))

    def test_review_gate_off_never_blocks(self):
        self.box.write(".claude/harness.json", json.dumps({"review_gate": False}))
        self.box.write("src/a.py", lines(300))
        self.assert_passes()


class UntrackedTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.record_base()

    def test_untracked_file_with_120_non_blank_lines_blocks(self):
        self.box.write("notes/new.py", lines(120) + "\n\n")
        self.assertIn("(120 added lines)", self.assert_blocks("notes/new.py"))

    def test_blank_lines_do_not_count(self):
        self.box.write("blank.txt", "\n" * 150)
        self.box.write("spaces.txt", "   \n\t\r\n" * 75)
        self.assert_passes()

    def test_file_with_nul_bytes_is_ignored(self):
        self.box.write("data.bin", b"\x00" + lines(300).encode())
        self.assert_passes()


class CommitTest(SandboxCase):
    def test_committed_lines_no_longer_count(self):
        self.record_base()
        self.box.write("src/app.py", lines(120))
        self.box.commit("work")
        self.assert_passes()
        self.box.write("src/app.py", lines(240))
        self.assertIn("(120 added lines)", self.assert_blocks("src/app.py"))

    def test_edits_after_a_commit_count_even_when_the_base_had_the_same_file_changed(self):
        self.box.write("src/app.py", lines(100))
        self.record_base()
        self.box.commit("work")
        self.assert_passes()
        self.box.write("src/app.py", lines(220))
        self.assertIn("(120 added lines)", self.assert_blocks("src/app.py"))

    def test_a_commit_of_other_files_keeps_the_base_of_the_rest(self):
        self.box.write("src/a.py", lines(80))
        self.box.write("src/b.py", lines(50))
        self.record_base()
        self.commit_only("src/b.py")
        self.assert_passes()
        self.box.write("src/a.py", lines(179))
        self.assert_passes()
        self.box.write("src/a.py", lines(180))
        self.assertIn("(100 added lines)", self.assert_blocks("src/a.py"))


class SkipTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.record_base()
        self.box.write("src/app.py", lines(300))

    def test_plan_mode_never_blocks_and_leaves_the_state_alone(self):
        before = self.review_state()
        self.assert_passes(permission_mode="plan")
        self.assertEqual(self.review_state(), before)
        self.assert_blocks("src/app.py")

    def test_an_active_contract_never_blocks(self):
        self.box.write(".claude/state/contract.md", "# Contract\n")
        self.assert_passes()
        self.assertEqual(self.review_state()["blocks"], 0)
        os.remove(self.project / ".claude" / "state" / "contract.md")
        self.assert_blocks("src/app.py")

    def test_changes_under_claude_and_to_the_progress_file_are_ignored(self):
        os.remove(self.project / "src" / "app.py")
        self.box.write(".claude/agents/new.md", lines(200))
        self.box.write("PROGRESS.md", lines(200))
        self.assert_passes()


class NoGitTest(SandboxCase):
    GIT = False

    def test_outside_a_git_work_tree_nothing_is_counted_or_blocked(self):
        self.box.write("src/app.py", lines(300))
        self.assertIsNone(common.diff_snapshot(self.project))
        self.assert_passes()
        self.box.write("src/more.py", lines(300))
        self.assert_passes()
        self.assertFalse((common.STATE_DIR / f"{SESSION}-review.json").exists())


class GateFirstTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.record_base()
        self.box.write("src/app.py", lines(120))

    def mark_edited(self):
        """Session state as the edit hooks leave it, so the gate part of the Stop hook does not skip."""
        common.save_state(SESSION, {"edited": [str(self.project / "src" / "app.py")], "blocks": 0})

    def test_without_a_project_gate_gate_check_passes_and_the_review_check_still_runs(self):
        self.mark_edited()
        cfg = common.load_config(self.project)
        self.assertEqual(stop_gate.gate_check({"session_id": SESSION}, SESSION, str(self.project), cfg), 0)
        self.mark_edited()
        self.assert_blocks("src/app.py")

    def test_a_failing_gate_blocks_first_and_leaves_the_review_state_alone(self):
        self.box.write(".claude/gate.py", "print('gate says no')\nraise SystemExit(1)\n")
        common.set_project_trust(self.project, approve=True)
        self.mark_edited()
        before = self.review_state()
        code, out, err = self.stop()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("gate says no", err)
        self.assertNotIn("Harness review check", err)
        self.assertEqual(self.review_state(), before)
        self.box.write(".claude/gate.py", "print('gate ok')\n")
        common.set_project_trust(self.project, approve=True)
        self.assertTrue(self.assert_blocks("src/app.py").startswith("Harness review check: 1 files changed"))


class SnapshotTest(SandboxCase):
    def snapshot(self, cfg=None):
        return common.diff_snapshot(self.project, cfg)

    def test_clean_tree_has_the_head_and_no_files(self):
        self.assertEqual(self.snapshot(), {"head": self.box.git("rev-parse", "HEAD").strip(), "files": {}})

    def test_tracked_staged_and_untracked_files_with_their_real_names(self):
        self.box.write("README.md", "readme\n" + lines(3))
        self.box.write("staged.py", lines(4))
        self.box.git("add", "staged.py")
        self.box.write("new dir/şeker [1].txt", lines(2) + "\n \n")
        expected = {"README.md": 3, "new dir/şeker [1].txt": 2, "staged.py": 4}
        self.assertEqual(self.snapshot()["files"], expected)

    def test_deleted_lines_and_binary_files_do_not_count(self):
        self.box.write("img.bin", b"\x00\x01" * 10)
        self.box.commit("binary")
        self.box.write("img.bin", b"\x00\x02" * 10 + b"\nmore\n")
        self.box.write("README.md", "")
        self.assertEqual(self.snapshot()["files"], {})

    def test_claude_folders_and_the_progress_file_do_not_count(self):
        self.box.write(".claude/settings.json", "{}\n")
        self.box.commit("settings")
        self.box.write(".claude/settings.json", "{\n" + lines(50) + "}\n")
        self.box.write(".claude/agents/x.md", lines(50))
        self.box.write("pkg/.claude/notes.md", lines(50))
        self.box.write("PROGRESS.md", lines(50))
        self.box.write("pkg/PROGRESS.md", lines(5))
        self.assertEqual(self.snapshot()["files"], {"pkg/PROGRESS.md": 5})

    def test_progress_file_in_any_letter_case_and_from_the_config(self):
        self.box.write("progress.md", lines(50))
        self.assertEqual(self.snapshot()["files"], {})
        self.box.write("NOTES.md", lines(5))
        self.assertEqual(self.snapshot({"progress_file": "NOTES.md"})["files"], {"progress.md": 50})

    def test_untracked_size_and_binary_limits(self):
        self.box.write("nul_at_8191.txt", b"a\n" * 4095 + b"a\x00")
        self.box.write("nul_at_8192.txt", b"b\n" * 4096 + b"\x00tail\n")
        self.box.write("exactly_1mb.txt", (b"c" * 1023 + b"\n") * 1024)
        self.box.write("over_1mb.txt", (b"d" * 1023 + b"\n") * 1024 + b"d")
        self.assertEqual(self.snapshot()["files"], {"exactly_1mb.txt": 1024, "nul_at_8192.txt": 4097})

    def test_at_most_500_untracked_files_in_path_order_after_the_exclusions(self):
        self.box.write(".claude/first.md", lines(1))
        self.box.write("PROGRESS.md", lines(1))
        for number in range(501):
            self.box.write(f"many/f{number:03d}.txt", lines(1))
        files = self.snapshot()["files"]
        self.assertEqual(sorted(files), [f"many/f{number:03d}.txt" for number in range(500)])

    def test_a_project_in_a_subfolder_counts_only_its_own_folder(self):
        self.box.write("packages/app/lib.py", lines(2))
        self.box.commit("lib")
        self.box.write("packages/app/lib.py", lines(6))
        self.box.write("packages/app/main.py", lines(10))
        self.box.write("packages/app/PROGRESS.md", lines(10))
        self.box.write("packages/app/.claude/x.md", lines(10))
        self.box.write("packages/other/main.py", lines(10))
        self.box.write("README.md", "readme\n" + lines(10))
        snapshot = common.diff_snapshot(self.project / "packages" / "app")
        self.assertEqual(snapshot["files"], {"packages/app/lib.py": 4, "packages/app/main.py": 10})

    def test_inside_the_git_folder_there_is_no_snapshot(self):
        self.assertIsNone(common.diff_snapshot(self.project / ".git"))


class UnbornHeadTest(SandboxCase):
    GIT = False

    def setUp(self):
        super().setUp()
        self.box.git("init", "-q")
        self.box.git("config", "core.autocrlf", "false")

    def test_before_the_first_commit_staged_and_unstaged_lines_add_up(self):
        self.box.write("a.txt", lines(10))
        self.box.git("add", "a.txt")
        self.box.write("a.txt", lines(15))
        self.box.write("b.txt", lines(3))
        self.assertEqual(common.diff_snapshot(self.project), {"head": None, "files": {"a.txt": 15, "b.txt": 3}})

    def test_lines_of_the_first_commit_no_longer_count(self):
        self.box.write("a.txt", lines(100))
        self.record_base()
        self.assertIsNone(self.review_state()["base"]["head"])
        self.box.commit("first")
        self.assert_passes()
        self.box.write("a.txt", lines(220))
        self.assertIn("(120 added lines)", self.assert_blocks("a.txt"))


class DiffGrowthTest(unittest.TestCase):
    def test_growth_per_file_is_never_negative_and_has_no_zeros(self):
        base = {"head": "a", "files": {"same.py": 5, "less.py": 9, "more.py": 2, "gone.py": 4}}
        current = {"head": "b", "files": {"same.py": 5, "less.py": 3, "more.py": 7, "new.py": 6}}
        self.assertEqual(common.diff_growth(base, current), {"more.py": 5, "new.py": 6})

    def test_a_missing_snapshot_is_no_growth(self):
        snapshot = {"head": None, "files": {"a.py": 1}}
        self.assertEqual(common.diff_growth(None, snapshot), {})
        self.assertEqual(common.diff_growth(snapshot, None), {})


class DiffRebaseTest(SandboxCase):
    def test_same_head_returns_the_base_itself(self):
        self.box.write("a.py", lines(3))
        base = common.diff_snapshot(self.project)
        self.assertIs(common.diff_rebase(self.project, base, common.diff_snapshot(self.project)), base)

    def test_lines_committed_since_the_base_are_taken_off(self):
        self.box.write("a.py", lines(30))
        self.box.write("b.py", lines(20))
        base = common.diff_snapshot(self.project)
        self.box.write("a.py", lines(50))
        self.commit_only("a.py")
        current = common.diff_snapshot(self.project)
        rebased = common.diff_rebase(self.project, base, current)
        self.assertEqual(rebased, {"head": current["head"], "files": {"b.py": 20}})

    def test_heads_git_cannot_compare_leave_the_base_unchanged(self):
        current = common.diff_snapshot(self.project)
        for head in ("0" * 40, "--output=x", 7):
            base = {"head": head, "files": {"a.py": 5}}
            self.assertIs(common.diff_rebase(self.project, base, current), base)
        self.assertFalse((self.project / "x").exists())


class ReviewStateTest(SandboxCase):
    GIT = False

    def test_missing_state_has_no_base_no_dispatch_and_no_blocks(self):
        self.assertEqual(common.review_state_load("fresh"), {"base": None, "dispatch": None, "blocks": 0})

    def test_state_round_trips_in_its_own_file_next_to_the_session_state(self):
        data = {"base": {"head": None, "files": {"a.py": 1}}, "dispatch": None, "blocks": 1}
        common.review_state_save("x/y:z", data)
        self.assertEqual(sorted(p.name for p in common.STATE_DIR.iterdir()), ["xyz-review.json"])
        common.save_state("x/y:z", {"edited": ["f"], "blocks": 2})
        self.assertEqual(common.review_state_load("x/y:z"), data)
        self.assertEqual(common.load_state("x/y:z"), {"edited": ["f"], "blocks": 2})
        self.assertEqual(sorted(p.name for p in common.STATE_DIR.iterdir()), ["xyz-review.json", "xyz.json"])

    def test_malformed_values_fall_back_to_the_defaults(self):
        path = common.STATE_DIR / "bad-review.json"
        common.STATE_DIR.mkdir(parents=True)
        path.write_text(json.dumps({"base": "x", "dispatch": [1], "blocks": True, "extra": 1}), encoding="utf-8")
        self.assertEqual(common.review_state_load("bad"), {"base": None, "dispatch": None, "blocks": 0, "extra": 1})
        path.write_text(json.dumps({"blocks": -1}), encoding="utf-8")
        self.assertEqual(common.review_state_load("bad")["blocks"], 0)
        path.write_text("not json", encoding="utf-8")
        self.assertEqual(common.review_state_load("bad"), {"base": None, "dispatch": None, "blocks": 0})

    def test_a_new_review_state_prunes_stale_state_files(self):
        common.STATE_DIR.mkdir(parents=True)
        stale = common.STATE_DIR / "old.json"
        stale.write_text("{}", encoding="utf-8")
        old = time.time() - common.STATE_MAX_AGE_SECONDS - 60
        os.utime(stale, (old, old))
        common.review_state_save("new", {"base": None, "dispatch": None, "blocks": 0})
        self.assertFalse(stale.exists())

    def test_pruning_keeps_the_self_learning_record(self):
        common.STATE_DIR.mkdir(parents=True)
        record = common.STATE_DIR / common.LEARNING_STATE_FILE
        record.write_text('{"last_run": 1}', encoding="utf-8")
        old = time.time() - common.STATE_MAX_AGE_SECONDS - 60
        os.utime(record, (old, old))
        common.review_state_save("new", {"base": None, "dispatch": None, "blocks": 0})
        self.assertTrue(record.exists())


if __name__ == "__main__":
    unittest.main()
