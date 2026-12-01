# ai-harness-kit

A general-purpose harness for Claude Code: context, skills, subagents, hard guardrails and versioned memory.

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

ai-harness-kit installs working principles, skills, subagents, hooks and a project gate into Claude Code. It is for developers who want Claude to verify its own work, stay inside guardrails and resume large tasks without re-exploring. It works for apps, games, backends, data, research, writing and security reviews of your own code.

## Features
- **Context**: a `CLAUDE.md` block of working principles (verify before "done", scoped tasks, no placeholders).
- **Skills**: contracts, verification, debugging, handoffs, project setup and memory review.
- **Subagents**: ten agents, each pinned to a model and a single job (search, reading, implementation, review, judging).
- **Hooks**: guard risky shell commands, protect gate files, format and lint every edit, and run the Stop gate.
- **Project gate**: `/bootstrap-harness` installs `.claude/gate.py` with fast checks per stack and a ratchet baseline.
- **Contract workflow**: large tasks become a dependency graph of units, each run by a subagent, then judged and receipted.
- **Parallel agents (opt-in)**: a graph runner executes independent units in parallel git worktrees.
- **Usage guard**: stops new work before the 5-hour or weekly plan limit is reached.
- **Token economy**: delegation follows the session's model, with notes that keep the main context small.
- **Versioned memory**: the auto-memory folder is a git repository, so any memory change can be reverted.

## Requirements
- A current Claude Code (the contract workflow needs the SubagentStart/SubagentStop hooks and per-call `model` on the Agent tool)
- Python 3.8+ (`python`, `python3` or `py` on PATH; on Windows the `python3` name is often the Microsoft Store stub)
- `sh` on PATH for the hook launcher (Git for Windows provides it)
- git (for memory versioning)
- Optional, used when installed: `dart`/`flutter`, `ruff`, `prettier`/`eslint`, `rustfmt`/`cargo`, `gofmt`/`go`, `shellcheck`, `gdformat`/`gdlint`, `stylua`, `ktlint`, `swiftlint`, `clang-format`

## Quick start
```bash
python install.py                        # all projects (~/.claude)
python install.py --project ~/code/myapp # one project (.claude/, commit it to share with a team)
python install.py --uninstall            # remove (add --project PATH for project scope)
```

On macOS/Linux use `python3` if `python` is not found. Choose one scope per machine and project; installing in both runs every hook twice. Restart Claude Code after installing, then check `/hooks` and `/agents`. The installer keeps your existing CLAUDE.md text, settings and hooks; `--no-statusline` skips the status line that feeds the usage guard.

## What's included

| Component | Location | Purpose |
|---|---|---|
| CLAUDE.md | `claude/CLAUDE.md`, installed into `~/.claude/` or `.claude/` | Working principles and token-economy rules, in a marked block |
| Skills | `claude/skills/` | Reusable procedures such as `contract`, `ship`, `verify`, `root-cause`, `memory-dream` |
| Agents | `claude/agents/` | Ten subagents: `explorer`, `worker`, `reviewer`, `judge`, `implementer` and others |
| Rules | `claude/rules/` | Topic rules (ships `harness-flutter.md`); add your own here |
| Hooks | `claude/hooks/` | Deterministic guards, post-edit checks, the Stop gate and the contract workflow |
| Gate | `.claude/gate.py` (made by `/bootstrap-harness`) | Project checks run on Stop and in CI, with a committed baseline |

## How it works
Small work runs on the hooks alone: every edit is formatted and linted, and the Stop gate runs the project gate before Claude can finish. Each agent works in a bounded loop, so a failing check stops after a fixed number of tries. A large task uses the `contract` skill: the plan is written to `.claude/state/contract.md` as units, and one subagent runs each unit under the hooks. A cold `judge` reviews the result, and `/ship` writes a receipt and makes a local commit. Opus sessions delegate; Sonnet and Haiku sessions do the work themselves.

## Documentation
Full details are in [docs/REFERENCE.md](docs/REFERENCE.md): the usage guard, token economy, project trust, the rollout order, memory rollback and the contract workflow with its graph runner.

## Running the tests
```bash
python -m unittest discover -s tests -v
```

## License
Copyright 2026 [alptugince](https://github.com/alptugince). Licensed under the [Apache License 2.0](LICENSE).

You may use, modify and redistribute this project, including commercially. Redistributions and derivative works must keep the [NOTICE](NOTICE) file and its credit to the original author, include the license, and mark files you changed.
