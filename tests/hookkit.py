"""Shared helpers for the hook tests: the hooks folder on sys.path, a sandbox and a transcript builder."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True

HOOKS = Path(__file__).resolve().parent.parent / "claude" / "hooks"
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))

GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def _make_writable(func, path, *_):
    """rmtree error handler: git leaves read-only object files, which Windows refuses to delete."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def remove_tree(path):
    """Delete a directory tree, read-only files included; failures are ignored."""
    handler = {"onexc": _make_writable} if sys.version_info >= (3, 12) else {"onerror": _make_writable}
    shutil.rmtree(path, **handler)


class Sandbox:
    """A temp home and a temp project for running hooks without touching the real ones.

    Use it as a context manager (or call start() and close()). `env` is a copy of os.environ with HOME and
    USERPROFILE set to the temp home and CLAUDE_PROJECT_DIR to the temp project; GIT_* and HARNESS_* variables of
    the caller are dropped and git never looks for a repository above the sandbox.
    """

    def __init__(self, git=True):
        self.with_git = git
        self.root = None
        self.home = None
        self.project = None
        self.env = {}

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()

    def start(self):
        self.root = Path(tempfile.mkdtemp(prefix="harness-kit-")).resolve()
        try:
            self.home = self.root / "home"
            self.project = self.root / "project"
            self.home.mkdir()
            self.project.mkdir()
            self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "HARNESS_"))}
            self.env.update(
                HOME=str(self.home),
                USERPROFILE=str(self.home),
                CLAUDE_PROJECT_DIR=str(self.project),
                GIT_CEILING_DIRECTORIES=str(self.root),
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONIOENCODING="utf-8",
            )
            if self.with_git:
                self.git("init", "-q")
                self.git("config", "core.autocrlf", "false")
                self.write("README.md", "readme\n")
                self.commit("init")
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if self.root is not None:
            remove_tree(self.root)
            self.root = None

    def run(self, script, event, env=None, timeout=120):
        """Run a hook script from the hooks folder with the event as JSON on stdin: (exit code, stdout, stderr).

        The event gets cwd (the project) and session_id ("s1") unless it sets them.
        """
        payload = {"cwd": str(self.project), "session_id": "s1", **event}
        proc = subprocess.run(
            [sys.executable, str(HOOKS / script)],
            input=json.dumps(payload),
            cwd=self.project,
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def write(self, rel, text):
        """Write a file under the project and return its path.

        Text is stored as UTF-8 with no line-end conversion; bytes are stored as they are (binary-file tests).
        """
        path = self.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        return path

    def git(self, *args):
        """Run git in the project and return its stdout; a failing command raises RuntimeError."""
        proc = subprocess.run(
            ["git", *GIT_ID, *args],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc.stdout

    def commit(self, msg="c"):
        """Commit everything in the project (an empty commit when nothing changed); returns the new HEAD."""
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD").strip()


class Transcript:
    """Builds a Claude Code transcript (JSONL) entry by entry, in the shape the real ones have.

    Every method returns the builder, so calls chain; save() writes the file. `entries` holds the dicts, so a
    test can reorder or edit them before saving.
    """

    def __init__(self, day="2026-01-01"):
        self.entries = []
        self._clock = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
        self._messages = 0
        self._tools = 0
        self._pending = []

    def _stamp(self):
        self._clock += timedelta(seconds=1)
        return self._clock.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def _user(self, content, **extra):
        self.entries.append(
            {"type": "user", "timestamp": self._stamp(), **extra, "message": {"role": "user", "content": content}}
        )
        return self

    def prompt(self, text):
        """A prompt typed by the person."""
        return self._user(text, origin={"kind": "human"})

    def meta(self, text="Stop hook feedback: update the progress file."):
        """A user entry the harness injected (hook feedback), flagged isMeta like the real ones."""
        return self._user(text, isMeta=True)

    def notification(self, text="<task-notification>a background task finished</task-notification>"):
        """A task notification: a user entry that does not come from the person."""
        return self._user(text, origin={"kind": "task-notification"})

    def tool_result(self, text="ok"):
        """The result of the oldest tool_use not answered yet."""
        tool_id = self._pending.pop(0) if self._pending else "toolu_unmatched"
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
        return self._user([block])

    def title(self, text):
        """A custom-title entry; the last one in the file is the session's title."""
        self.entries.append({"type": "custom-title", "customTitle": text})
        return self

    def call(self, model="claude-opus-5-5", ctx=100000, output=500, tools=1, msg_id=None):
        """One API call whose context is ctx tokens: input 2, cache_creation 1000, cache_read the rest.

        With tools > 1 there is one entry per tool_use block, all with the same message id and usage, as in
        the real transcripts. With tools == 0 the call ends in a text block.
        """
        self._messages += 1
        msg_id = msg_id or f"msg_{self._messages:06d}"
        fresh = min(2, ctx)
        written = min(1000, ctx - fresh)
        usage = {
            "input_tokens": fresh,
            "cache_creation_input_tokens": written,
            "cache_read_input_tokens": ctx - fresh - written,
            "output_tokens": output,
        }
        blocks = [self._tool_use() for _ in range(tools)] or [{"type": "text", "text": "done"}]
        for block in blocks:
            message = {"id": msg_id, "model": model, "role": "assistant", "usage": dict(usage), "content": [block]}
            self.entries.append({"type": "assistant", "timestamp": self._stamp(), "message": message})
        return self

    def _tool_use(self):
        self._tools += 1
        tool_id = f"toolu_{self._tools:06d}"
        self._pending.append(tool_id)
        return {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}}

    def save(self, path):
        """Write the transcript as JSONL (creating folders) and return `path`."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            for entry in self.entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return path
