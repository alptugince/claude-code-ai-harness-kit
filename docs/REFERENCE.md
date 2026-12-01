# ai-harness-kit reference

Full reference. For an overview see the [README](../README.md).

A general-purpose harness for Claude Code: context, skills, subagents, hard guardrails and versioned memory. It applies the ideas from the Anthropic memory/dreaming talk, Anthropic's "Building effective agents" patterns, Lauren Tan's verification-first workflow and the "new hire" handoff method to any kind of work: apps, games, backends, data, research, writing and security reviews of your own code.

## Requirements
- A current Claude Code: the contract workflow needs `agent_id`/`agent_type` in tool hooks, the SubagentStart/SubagentStop hooks and the Agent tool's per-call `model`; `advisorModel` needs the advisor tool
- Python 3.8+ (`python3`, `python` or `py` on PATH; on Windows use `python` or `py`, the `python3` there is usually the Microsoft Store stub)
- `sh` on PATH for the hook launcher (`harness_run.sh`); on Windows it comes with Git for Windows, which Claude Code already requires
- git (for memory versioning)
- Optional, used automatically when installed: `dart`/`flutter`, `ruff`, `prettier`/`eslint` (project-local), `rustfmt`/`cargo`, `gofmt`/`go`, `shellcheck`, `gdformat`/`gdlint`, `stylua`, `ktlint`, `swiftlint`, `clang-format`

## Install
```bash
python install.py                        # all projects (~/.claude)
python install.py --project ~/code/myapp # one project (.claude/, commit it to share with a team)
python install.py --uninstall            # remove (add --project PATH for project scope)
```
On macOS/Linux use `python3` if `python` is not found; on Windows `py install.py` also works.

Choose one scope per machine and project; installing in both runs every hook twice.
The installer keeps your existing CLAUDE.md text, settings and hooks. It manages only its marked CLAUDE.md block, the skills/agents/hooks/rules it recorded in `.claude/harness-kit-manifest.json`, hook entries that run `harness_run.sh` or one of the kit's `harness_*.py` scripts, and three settings: `"model": "opusplan"` and `"advisorModel": "opus"` (only when you have not set them) and `Read` denies for `.env`, `key.properties`, `*.jks`, `*.keystore`, `*.p12` and `*.pem`. The manifest records which of these it added; uninstall removes them only while they still hold the kit's value. If a skill, agent or hook with a kit name already exists, is not recorded in the manifest and differs from this version (your own file, or a copy from an older kit version without a manifest), it is moved to `.claude/harness-kit-backups/<timestamp>/` first and the path is printed. Uninstall removes only manifest entries. `settings.json` is backed up to `settings.json.bak` on every run. Re-running it upgrades in place, including the shipped guard patterns and marker lists.

Hooks run through `harness_run.sh`, which picks the first working Python 3.8+: the interpreter that ran the installer (user scope), then `$HARNESS_PYTHON`, `python3`, `python`, `py`. Project-scope installs therefore work on teammates' machines and on Windows without editing `settings.json`.

The installer also sets the status line to `harness_statusline.py`, which records the plan usage for the usage guard (below). An existing status line of yours keeps running: its command is recorded in `hooks/harness_statusline_chain.json` and its output printed first; uninstall restores it. `--no-statusline` skips this.

Restart Claude Code after installing. Check with `/hooks` (7 harness scripts in 13 entries), `/agents` (explorer, implementer, judge, doc-reader, doc-writer, reviewer, worker, verifier, test-runner, transcript-analyst) and by asking "which skills do you have?".

## How it fits together: agent, loop, harness, graph
- **Agent**: a model with tools and a prompt: the main session and the 10 subagents, each pinned to its model.
- **Loop**: each agent works in a bounded loop: the Stop gate (3 tries), the loop breaker and halt (3 identical failures), fix rounds (2), the worker's run/fix loop (3).
- **Harness**: everything around the loop: CLAUDE.md, skills, the hooks, the gate and its baseline, project trust, versioned memory, the usage guard.
- **Graph**: large tasks are a contract whose units form a dependency graph (`after:`), with a phase machine deciding the legal next step and `harness_graph.py` walking it in code, one fresh headless session per node, parallel where the graph allows, resumable after any stop. Opt-in: `parallel_agents` (off by default; see Large tasks).

`Harness workflow3.html` draws the whole flow.

## What you get

### 1. Context: `CLAUDE.md`
A block of working principles: verify before "done", no claims without reading, scoped tasks with stopping points, no TODO/placeholder/mock/workaround, no closing summaries, your Flutter rules (16 KB pages, .arb, light/dark), the standing request to use the named subagents (Opus sessions only; Sonnet and Haiku sessions work alone), and token-economy rules (batched calls, Edit instead of shell scripts, short command output, `worker`/`explorer` delegation, a fresh session per unrelated task, `reviewer` before a large change is reported done).

### 2. Skills (`~/.claude/skills/`)
| Skill | Trigger | Use it for |
|---|---|---|
| `contract` | automatic | Large tasks: plan in plan mode, write `.claude/state/contract.md` with work units (code `U<n>` on Opus or Sonnet, documents `D<n>` on Haiku unless importance needs more), dispatch one subagent per unit. |
| `ship` | automatic or `/ship` | Finish a contract task: gate, cold Opus judge, fix loop, receipt (models and tokens per unit), local commit, hardening. |
| `progress` | automatic | For large tasks only (3+ milestones, over 30 minutes, or spanning sessions; never for minor fixes or small changes): maintain `PROGRESS.md` (task, next step, context pointers, milestones, decisions, backlog) so sessions resume without re-exploring. A finished task is archived to `.claude/progress/ARCHIVE.md`; the next Backlog item is promoted, or the file is deleted when the Backlog is empty. |
| `verify` | automatic | Prove any change works with evidence (app, game, API, data, doc). |
| `root-cause` | automatic | Debug without guessing: reproduce, trace, discriminate hypotheses. |
| `failure-to-guardrail` | automatic | Turn a repeated mistake into the strongest check (architecture > compiler > lint > gate > hook > rule > skill > memory). |
| `handoff` | automatic | Scoped delegation: inventory with hashes, missing-reference scan, deliverables next to untouched originals, approval gate. |
| `agent-patterns` | automatic | Pick chaining / routing / parallel / orchestrator-workers / evaluator-optimizer / agent. |
| `bootstrap-harness` | `/bootstrap-harness` | Set up a project: CLAUDE.md, path rules, `.claude/gate.py`, permissions. |
| `create-verification-skill` | `/create-verification-skill` | Build `verify-<project>` + `FEATURES.md` feature map so agents can drive your app/game/service. |
| `memory-dream` | `/memory-dream` | "Dreaming": analyse recent transcripts with subagents and propose evidence-backed memory changes. |
| `skill-eval` | `/skill-eval` | Test and improve a skill with isolated subagent runs and an independent judge. |

### 3. Subagents (`~/.claude/agents/`)
| Agent | Model | Job |
|---|---|---|
| `explorer` | Haiku | read-only broad search across many files, directories or naming conventions; returns `file:line` only |
| `doc-reader` | Haiku | reads PDFs, Word/ODT/RTF/EPUB/slides and long Markdown; returns only what was asked, with page or line references |
| `doc-writer` | Haiku (Sonnet/Opus only when the judge assigns it) | writes text documents from a brief |
| `implementer` | per unit: Opus or Sonnet | writes one contract code unit and its tests |
| `judge` | Opus | cold review of contract + diff + gate log (PASS / FAIL / REPLAN); DOC-TRIAGE picks the document writer's model |
| `reviewer` | Sonnet | fresh-context review of a finished change, starting from the diff and the caller's test evidence; APPROVE / CHANGES REQUIRED; required by the Stop hook for large changes |
| `worker` | Sonnet (Haiku for read-only summaries) | carries out implementation handed off by the main session outside a contract (code edits from a brief, even a single step; run/test/fix or screenshot loops; bulk reading) in a small context and reports briefly |
| `verifier` | Sonnet | runs the project's verification against claims and returns evidence |
| `test-runner` | Haiku | runs given test/build/lint commands and reports pass/fail, failing names and the first error lines verbatim; no diagnosis |
| `transcript-analyst` | Haiku | finds cross-session failure patterns for `memory-dream` |

The hooks hold these models: `explorer`, `doc-reader` and `test-runner` run only on Haiku, `reviewer` only on Sonnet, `judge` only on Opus, a `worker` on Sonnet or Haiku (never Opus, and not during a contract), an implementer only on its unit's model, and a doc-writer only on Haiku unless the judge's DOC-TRIAGE or a contract D unit says otherwise. Each agent sets its reasoning effort in its frontmatter (`effort:`): `explorer` and `doc-reader` low; `reviewer`, `worker`, `verifier`, `doc-writer` and `transcript-analyst` medium; `judge` high; the `implementer` inherits the session's effort.

### Rules (`~/.claude/rules/`)
add your rules under there

### 4. Hooks (deterministic, cannot be forgotten)
| Hook | Event | Behaviour |
|---|---|---|
| `harness_guard_bash.py` | PreToolUse(Bash/PowerShell) | A seatbelt for common accidents, not a sandbox: it regex-matches the command text and can be bypassed (for example by a script file it never reads). Denies catastrophic commands (`rm -rf` on `/`, `~`, `$HOME`, a drive root such as `/c` or `C:\` or a home folder under `Users`, the PowerShell/cmd equivalents `Remove-Item -Recurse` / `rd /s`, `find / -delete`, `mkfs`, raw `dd` to disks, force pushes including `+refspec` and `git -C <dir> push -f`); asks before `git reset --hard`, pushes to main, `DROP TABLE`, `terraform apply`, piping curl/wget/`iwr` into a shell or interpreter, `sudo` and more. `bash_sensitive_patterns` always ask, even for a read-only search: commands that name a local `.env` file, the baseline or `--update-baseline`, and writes (redirects, `cp`/`mv`/`sed -i`/`Set-Content`, inline `python -c`/`node -e`) to `.claude/state/`, `.claude/harness.json`, the gate, the settings files or the harness hooks. Any other single read-only search (`grep`, `rg`, `git log` without `--output` or `--pre`) is never asked about. |
| `harness_protect.py` | PreToolUse(Edit/Write/MultiEdit/NotebookEdit) | Denies edits to `.claude/gate-baseline.json` (only you update the baseline); asks before edits to `.claude/gate.py`, `.claude/gate.d/`, `.claude/harness.json`, the harness hooks, `~/.claude/harness/` and the `settings.json` / `settings.local.json` files that register the hooks (project and user scope). Globs: `protected_deny_globs`, `protected_ask_globs`. Because a script can still write the baseline, the gate itself trusts only the committed baseline (see the ratchet below). |
| `harness_post_edit.py` | PostToolUse(Edit/Write) | Rejects newly added TODO/FIXME/HACK/placeholder/mock/workaround lines outside tests, fixtures, mocks, stories and docs (lines already in the replaced text are not flagged); formats the edited file and lints it with whatever tool fits the language (prettier/eslint from the project's `node_modules` only in a trusted project), reporting only findings on the lines the edit changed (a Write counts as the whole file). Problems go straight back to Claude. |
| `harness_stop_gate.py` | Stop | If files were edited, runs `.claude/gate.py` (or `gate.sh`) of a trusted project (see "Trusting a project" below); Claude cannot finish while it reports findings that are new relative to the baseline (max 3 retries, then it releases; the same unchanged failure is not blocked again in that session). A pass is cached by working-tree fingerprint, so an unchanged tree is never gated twice. During a contract the second identical failure adds a LOOP BREAKER (call the advisor) and the third halts the run (also for post-edit failures). Review check, after the gate passes or when there is no gate: when `git diff` growth since the session's baseline (taken at the first prompt) or since the last `reviewer` run reaches 100 added lines, or 3 files with at least 30 added lines in total, Claude must run `reviewer` before finishing. It counts edits made through Bash or scripts and untracked files, ignores `.claude/` and the progress file, adjusts its baseline when commits move HEAD, blocks once per change and then releases, and is off in plan mode, during a contract (the judge reviews that work) and outside git. |
| `harness_progress.py` | SessionStart, Stop | Injects `PROGRESS.md` at startup, after `/clear` and after compaction (not on resume); while it exists, makes Claude update it before finishing a turn that changed project files (max 2 nudges). Without one it never asks on small work: it suggests creating one at most once per session, after `progress_create_nudge_files` (8) edited files or `progress_create_nudge_minutes` (30) since the first edit. Post-edit rejects a progress file over 80 lines. |
| `harness_workflow.py` | UserPromptSubmit, PreToolUse(Agent/Read/edits), PostToolUse(edits/Agent/Bash/Read/Grep/Glob/ExitPlanMode), SubagentStart/Stop | Document routing, always on: the main session's `Read` of a PDF/Word/slides file, or of a text document over 16 KB without a `limit` of at most 150 lines, is sent to `doc-reader`; its writes adding over 30 lines to a document go to `doc-writer`; local `.env` files (`.env`, `.env.local`, `.env.production`, ...; not `.env.example`) are never read or grepped by the main session or any subagent. Contract workflow, only while `.claude/state/contract.md` exists: validates the contract on save, rejects a dispatch on the wrong model, keeps the main session out of project files and every subagent inside its unit's paths, runs the gate before an implementer may return, accepts a REVIEW judge only on its fixed cold prompt, stores the judge's verdict (with its hash recorded under `~/.claude/harness/state/verdicts/`), escalations and DOC-MODEL decisions, records the model and tokens of every subagent, and handles `--opus`/`--sonnet`/`--auto` prompt flags. `.claude/state` is written by the hooks only. Token notes, main session only: on a prompt, once per 60k-token band of context, a note that a new unrelated task belongs in a fresh session; once per turn when the turn's model calls have re-read 250k+ tokens of context in total (not on Sonnet or Haiku sessions), a note to hand the remaining implementation steps to a `worker`; once per turn on an Opus session's 3rd project edit (`.claude/` and PROGRESS.md excluded), a note that Opus implements only trivial edits and critical code and hands the rest to a `worker`; after `ExitPlanMode` while the session runs on Opus, a note to execute every implementation step through `worker` subagents. The turn, edit and plan notes are never given during a contract. Each note is two or three sentences and appears only when its condition is met. The hook also records the review baseline at the first prompt, snapshots it when `reviewer` is dispatched and moves it when the reviewer finishes, and pins `reviewer` to Sonnet and `worker` to Sonnet or Haiku. The contract file is validated after an edit, not on a read. |
| `harness_memory_snapshot.py` | SessionStart/End | Commits the project's auto-memory folder to its own git repo, so every memory change is versioned and revertible. |

Configuration is layered: the shipped defaults in `hooks/harness_defaults.json` (installed and upgraded with the hooks, in both scopes), then your overrides in `~/.claude/harness/config.json`, then the project's `.claude/harness.json`. The user config is an override layer: put only the keys you want to change there (the installer creates it as `{}`, and on upgrade removes keys that are still verbatim copies of shipped defaults, keeping a `.bak`). In both the user and the project file a key replaces the default, and a key ending in `_extra` appends to the list of that name. The exception: the project file travels with the repository, so for the safety lists (`bash_deny_patterns`, `bash_ask_patterns`, `bash_sensitive_patterns`, `protected_deny_globs`, `protected_ask_globs`) it can only add entries; a cloned project cannot remove your guards. Example:
```json
{"run_tests": true, "forbidden_markers_extra": ["console\\.log\\("], "bash_ask_patterns_extra": ["\\bprisma\\s+migrate\\s+reset\\b"]}
```
Document routing keys: `doc_routing` (on/off), `doc_suffixes`, `doc_binary_suffixes`, `doc_exempt_globs` (CLAUDE.md, AGENTS.md, SKILL.md, MEMORY.md, `.claude/**` and the progress file are never routed), `doc_read_max_bytes` (16000), `doc_read_max_lines` (150), `doc_write_max_lines` (30). Contract keys: `workflow_advise_at` (2), `workflow_max_same_failure` (3). Review check keys: `review_gate` (on/off), `review_min_lines` (100), `review_min_files` (3), `review_min_files_lines` (30), `review_max_blocks` (1). Token-note keys: `context_nudge_tokens` (60000; 0 turns it off), `turn_nudge_tokens` (250000; 0 turns it off), `opus_edit_nudge` (3; 0 turns it off). Self-learning keys (user config only; a project `harness.json` cannot set them): `self_learning` (`true`) and `self_learning_days` (7). While on, a session start with no `last_run` in `~/.claude/harness/state/self-learning.json` newer than that many days adds one line offering the `/memory-dream` usage review (it only proposes changes); "self-learning on/off" runs `memory_tool.py learning on|off` from the memory-dream skill folder (`~/.claude/skills/memory-dream/` for a user install, `.claude/skills/memory-dream/` for a project install). Graph runner key: `parallel_agents` (`false`; see Large tasks).

### 5. Project gate (`/bootstrap-harness` installs it as `.claude/gate.py`)
Detects the stack and runs fast checks: Flutter/Dart (analyze, .arb key and placeholder parity, hardcoded colors outside theme files, hardcoded `Text('...')`, 16 KB build config (AGP 8.5.1+, NDK r28+), 16 KB ELF and zip alignment of arm64/x86_64 native libraries in built APK/AABs), Node/TS (lint/typecheck scripts or `tsc`), Python (ruff, mypy), Rust (clippy), Go (vet), .NET (build), Godot (gdlint), a `security: secrets` scan (private keys including encrypted and PGP ones, AWS/GitHub/GitLab/Slack/Google/Stripe/Anthropic/OpenAI/npm tokens; in a git repo only files git lists, so a gitignored `.env` is not flagged), a `quality: no mock files outside tests` check, plus your own scripts in `.claude/gate.d/`. Set `"run_tests": true` to include test suites. Use the same command in CI.

**Ratchet baseline.** Every finding has a stable identity (`check | file | rule or message`, no line numbers; for the Flutter hardcoded checks the color token or the `Text` string's content, so `dart format` re-wrapping a line keeps it). Baselines from older versions are converted on read; `--update-baseline` writes the current format. `.claude/gate-baseline.json` records the findings you have accepted; the gate fails only on findings that are new or more frequent than recorded, prints only those, and reports how many known issues it tolerated. Commit the baseline yourself: in a git repository with commits the gate tolerates a finding only as far as the baseline committed at HEAD also lists it, so an uncommitted baseline, or uncommitted growth of one, counts for nothing until you review and commit it (a shrink applies at once). Projects bootstrapped with an older kit keep their old `.claude/gate.py`; copy the new `gate_template.py` over it to get this.
```bash
python .claude/gate.py                                   # normal run (Stop hook, CI); never writes the baseline
python .claude/gate.py --update-baseline                 # shrink to the current state; never adds entries
python .claude/gate.py --update-baseline --allow-growth  # first baseline, or debt you deliberately accept
```
When the project improves, the gate prints `Baseline can shrink by K`. Checks matching `gate_never_baseline` in `.claude/harness.json` (default `["security:*"]`, which includes `gate.d/security_*` scripts) are never recorded and always fail. A deliberate test value can be exempted with `harness: allow-secret` on its line. `gate.d` scripts report findings as `FINDING: <file> | <message>` lines. Claude's Edit/Write calls on the baseline are denied (`harness_protect.py`); anything else it writes there is ignored by the gate until you commit it.

### Trusting a project
Hooks run without Claude Code's permission prompts, and some of what they run comes with the repository: `.claude/gate.py` / `gate.sh`, the `.claude/gate.d/` scripts, the `package.json` scripts the gate calls (`npm run lint`, ...) and prettier/eslint from `node_modules`. In a cloned repository that is someone else's code. So the hooks run it only for a project you approved on this machine, and only while `.claude/gate.py`, `gate.sh`, `gate.d/` and the `package.json` scripts still match what you approved. Until then the gate and those linters are skipped, and Claude is told once per session to ask you to review and approve. Projects with neither a gate nor `node_modules` linters never ask.
```bash
python ~/.claude/hooks/harness_trust.py status  [PROJECT]   # what would run, and whether it is approved
python ~/.claude/hooks/harness_trust.py approve [PROJECT]   # after reviewing those files; asks y/N
python ~/.claude/hooks/harness_trust.py revoke  [PROJECT]
python ~/.claude/hooks/harness_trust.py list
```
`PROJECT` defaults to the current folder (`.claude/hooks` instead of `~/.claude/hooks` in project scope). Run `approve` in your own terminal: it refuses inside a Claude Code session, and the Bash guard asks before any command that mentions it. Without an interactive terminal (Git Bash in mintty) add `--yes`. Approvals live in `~/.claude/harness/trusted.json`. A change to the gate files (including one Claude makes through `failure-to-guardrail`) needs a new approval, so a weakened gate never runs silently. Approving means trusting the repository's build tooling too: the gate's analyzers (`cargo check` build scripts, `dotnet build` targets, mypy plugins) execute project code. Tools installed on your system (ruff, dart, gofmt, ...) still format and lint edited files without approval.

## Large tasks: the contract workflow
Small work runs with the hooks above and nothing else. For a large task Claude uses the `contract` skill:

| Stage | Who | Model | Enforced by |
|---|---|---|---|
| 1 Plan | main session in plan mode | `opusplan`: Opus while planning | the skill; broad searches go to `explorer`, documents to `doc-reader` (Haiku) |
| 2 Contract | main session | | validated on save; an invalid contract blocks every dispatch and edit |
| 3 Execute | one `implementer` per code unit, one `doc-writer` per document unit, in order | per unit; `opusplan` runs the main session on Sonnet | dispatch model check, unit path guard, per-edit format/lint, gate before an implementer returns |
| 4 Judge | `judge`, cold context | Opus | `/ship`; only the fixed review prompt is accepted, and the verdict is captured from the judge's reply with its hash recorded outside the project |
| 5 Receipt + commit | `/ship` | | `receipt` refuses unless the gate passes, the verdict is PASS and matches the captured hash for this review pack, nothing changed since the pack, and the baseline has no uncommitted changes |
| 6 Harden | `/ship` + `failure-to-guardrail` | | every failure class becomes a test, gate check, rule or hook pattern |

**Cost rules.** Code units go to Opus only for concurrency, security, persistence, shared interfaces, native/build config, tricky algorithms or more than five files; routine units go to Sonnet. Documents go to Haiku unless the Opus planner (D unit) or the Opus judge (`DOC-TRIAGE`) decides the document's importance needs Sonnet (published, customer-facing, multi-source) or Opus (legal, security, specs that drive implementation), always choosing the cheapest model that meets the bar. A halted unit is escalated (code to Opus, documents one step), code fix round 2 runs on Opus, and the judge can escalate a unit with an `ESCALATE` line. Searches and document reading on Haiku keep the expensive contexts small, which also keeps advisor calls cheap.

**Prompt flags.** `--opus <task>` or `--sonnet <task>` forces every code unit onto that model until the task is shipped; `--auto` returns the choice to the planner; `HARNESS_EXECUTOR=opus` does the same for a whole session. Document units keep their own model.

**Commands** (`<hooks>` is `.claude/hooks` in project scope, `~/.claude/hooks` in user scope):
```bash
python <hooks>/harness_workflow.py status        # units, effective models, judge DOC-MODEL decisions, halt
python <hooks>/harness_workflow.py unit-of <path> # which unit owns a file
python <hooks>/harness_workflow.py release       # free the slot of an interrupted subagent
python <hooks>/harness_workflow.py review-pack   # used by /ship
python <hooks>/harness_workflow.py receipt --rounds 1
python <hooks>/harness_workflow.py close         # archive the task state after the commit
```
**Graph and phases.** A unit may name `after: U1, D2`; it is dispatched only after those are done, and the contract is rejected for unknown references, cycles and two units claiming one file. The task's phase (`.claude/state/phase.json`) decides the legal next step: CONTRACT → EXECUTE → REVIEW → (FIX → REVIEW) → RECEIPT; HALTED and REPLAN wait for a new contract. review-pack needs every unit done, a ROUND 2 dispatch needs a FAIL verdict, a receipt needs a PASS in REVIEW, and nothing is dispatched while the judge reviews.

**Graph runner.** `harness_graph.py` runs the contract in code instead of the main session:
```bash
python <hooks>/harness_graph.py plan [--mermaid]   # layers, parallel groups, edges
python <hooks>/harness_graph.py run [--commit] [--wait-for-reset] [--max-parallel N] [--dry-run]
python <hooks>/harness_graph.py status             # node states, cost per node, usage level, log
```
Every node is a fresh `claude -p` session (`graph_node_model`, Sonnet by default, a few thousand tokens) that dispatches one subagent under the same hooks, so model pins, unit paths and the per-unit gate apply unchanged. Ready units without a dependency between them run in parallel (`graph_max_parallel`, 2), each in a git worktree made from a snapshot of the current tree (uncommitted work included); dependency folders (`graph_worktree_links`, default `node_modules`, `.dart_tool`, `.venv`, `venv`) are linked in, the worktree inherits the project's trust while its gate files are unchanged, and its changes are applied back as a patch (units own disjoint files). Then review-pack (the integration gate), the cold judge, on FAIL one Opus fix node per unit named in the BLOCKING lines and a second review (`graph_max_rounds`, 2), on PASS the receipt and with `--commit` the local commit and `close` (never a push). Exit codes: 0 done, 3 needs you (halt, REPLAN, second FAIL, a node failing twice), 75 paused for a usage limit, 1 error. The state (`.claude/state/graph.json`) is saved after every node, so `run` resumes where it stopped; node streams are kept in `.claude/state/graph-logs/`, and each node's tokens and cost appear in the receipt. Headless sessions cannot ask for permission: the project's allow rules decide which commands units may run (`graph_permission_mode`, default `acceptEdits`).

**Parallel agents (opt-in).** `parallel_agents` is off by default because every node needs the Claude Code CLI installed and logged in. Say "parallel agents on" and the session runs `python <hooks>/harness_graph.py enable`, which checks the CLI and sets `parallel_agents: true` in `~/.claude/harness/config.json`; if the CLI is not logged in, it tells you to run `"<cli path>" /login` in your own terminal and to say it again. "parallel agents off" runs `python <hooks>/harness_graph.py disable`. While on, `run` works and the SessionStart hook suggests it for contracts with 3+ units; if the login expires during a run, the run stops with the same instruction. While off, `run` refuses; `plan` still works, and the contract is dispatched in the conversation with `after:` order, overlap checks and phases unchanged.

If a run halts, read `.claude/state/halted.md`, switch to plan mode, re-plan and save a new contract; that clears it. Receipts go to `.claude/receipts/` and list the planned model, the model each unit ran on and the tokens per subagent and model. Isolate risky tasks in a worktree: `claude -w <task-name>`.

## Usage guard (5-hour and weekly limits)
The harness stops work safely before a plan limit is reached instead of running into it.

**Readings.** Claude Code reports subscription usage in two places the harness can read: the status line input (`rate_limits.five_hour` / `seven_day`: percent used and reset time) and the `rate_limit_event` messages of headless runs. The kit's status line and the graph runner write them to `~/.claude/harness/usage.json`; a reading is dropped when its window resets. API-key billing has no such limits and no readings, and a surface that runs no status line gives readings only through graph runs; the guard is then idle. `python <hooks>/harness_limits.py status` shows the readings and the level.

**Levels** (percent of the window used; your overrides go in `~/.claude/harness/config.json`):

| Setting | Default | Level reached |
|---|---|---|
| `usage_wrapup_five_hour` / `usage_wrapup_seven_day` | 85 / 90 | WRAP-UP |
| `usage_stop_five_hour` / `usage_stop_seven_day` | 95 / 97 | STOP (also when the API reports the limit reached) |

**What happens.**
- WRAP-UP: the prompt and the next tool result carry a note (once per level, also inside subagents): finish only the step in progress to a working state, start nothing new. New implementer, doc-writer and worker dispatches are refused; readers and the reviewer still run.
- STOP: every new subagent is refused; the Stop gate allows one repair attempt instead of three; the review check is skipped (the pause record names it as the next step).
- At Stop, a session that edited project files must first write a `## Paused (usage limit)` section in PROGRESS.md (created if missing): when and why, what was done with evidence, what was cut off and its state, the exact next action (`usage_pause_max_blocks`, 2).
- The graph runner checks the level before every node: it starts nothing new, lets running nodes finish, writes the pause record itself (done units, next nodes, the resume command) and exits 75. A node refused by the guard is not counted as a failed attempt. With `--wait-for-reset` it sleeps until the reset (`graph_wait_margin_seconds` after it) and continues; the pause record is removed when work resumes.
- At session start the level is added to the context; `usage_guard: false` turns the guard off.

## Haiku for test runs
`test-runner` (Haiku, low effort) runs given commands and reports PASS/FAIL, failing names and the first error lines verbatim. Running a fixed command and copying its output is mechanical, and the input tokens of long test logs are the cost, so Haiku's lower price applies where it matters. It does not diagnose: interpreting failures, deciding whether evidence proves a claim and driving apps or emulators stay with `verifier` (Sonnet) or the session. The cheapest test run is still no model at all: the gate (with `"run_tests": true`) runs suites in code on every Stop and before every implementer returns.

## Token economy
Every model call re-reads the whole context. Measured on a real medium task (Opus 5.5, effort high): 55 main-session calls at about 110k context each, 5.99M cache-read tokens; 52k tokens of fixed context before any work (tools, system prompt, skills, memory); 41 of the 55 calls carried a single tool; tool output was only about 22k tokens. The fresh-context review was about 4% of the volume (0.21M cache reads, on Sonnet). The same task in an earlier session without a review: 48 calls, 6.36M cache-read tokens. The number of main-session calls and the main model decide the cost, not the review.

**What the kit does.**
- Delegation follows the session's model. On Opus the planning and delegating flow runs (contract, `worker`, `explorer`, `doc-reader`/`doc-writer`, `reviewer`). A session on a model in `solo_models` (default `["sonnet", "haiku"]`) is already cheap, so it does the work itself: `CLAUDE.md` tells it to skip the delegation rules, and the hooks stop routing documents to subagents, give no turn note, skip the Stop hook's review check and refuse a new contract (an active contract stays enforced). The hooks read the model of the session's last call from the transcript, so a switch in the model picker takes effect from the next call. Set `"solo_models": []` in `~/.claude/harness/config.json` to delegate on every model.
- The `worker` agent plus the turn note move implementation handed off by the main session (code edits from a brief, run/test/fix loops, bulk reading) out of the main context; design decisions stay in the main session.
- The context note suggests a fresh session for an unrelated new task.
- The review check is cheap and shell edits cannot bypass it: it measures the change with `git`.
- An effort level per agent (`effort:` in its frontmatter; the implementer inherits the session's).
- The fixed context is smaller: the kit's own share of every call is about 1.9k tokens, down from about 2.4k.

**Measuring.** `harness_usage.py` reads the session transcripts:
```bash
python ~/.claude/hooks/harness_usage.py --project <path> --last 5   # from a checkout: python claude/hooks/harness_usage.py ...
```
Also `--session <id>` (sessions whose id starts with it) and `--projects-root <dir>` (default `~/.claude/projects`). Per session and model it shows calls, context at the first call, median and max, cache reads and writes, output tokens, single-tool calls and subagents, then totals. Compare sessions before and after a change.

**Settings that stay yours** (the kit never overrides them; they are the largest savings):
- Model: the desktop app's model picker remembers its own choice and overrides `"model": "opusplan"`; in the measured sessions every call ran on Opus. Use Sonnet for routine sessions and Opus for design-heavy ones; Opus 5.5 costs about twice Sonnet 5.5 per token (https://platform.claude.com/docs/en/about-claude/pricing). A session cannot change its own model.
- Effort: the app's per-session effort was high in the measured sessions; medium is enough for routine work. Thinking counts as output, the most expensive token type.
- Fixed context: turn off the built-in browser tools when you do no web work (Settings > Claude Code > Browser), disconnect connectors you do not use, and delete a local copy of a skill that a plugin also provides (it is listed twice otherwise).
- Prompt suggestions: each suggestion is one more model request (Code tab setting).
- Long sessions: the `autoCompactWindow` setting (Claude Code settings reference) compacts before the context grows past the window you set, for example 200000; `PROGRESS.md` is re-injected after compaction.

**Tests.** `python -m unittest discover -s tests -v` runs the workflow hooks, the Stop hook's review check, the usage report, the usage guard, the contract graph and phases, the graph runner (driven by `tests/fake_claude.py`, a test double of `claude -p` that leaves what a node session and its hooks would) and the installer with simulated events and transcripts in a temporary home (standard library only, git on PATH; the real `~/.claude` is never touched).

## Recommended rollout (the trust curve)
1. Install at user scope. Work normally for a few days; let the post-edit hook and guard catch things.
2. In each serious project run `/bootstrap-harness`, then `/create-verification-skill` for anything runnable.
3. Every time you correct Claude twice, say "make this a guardrail" (`failure-to-guardrail`).
4. Weekly: `/memory-dream` and approve or reject its proposals.
5. After changing a skill: `/skill-eval` on it.
6. Only after verification is reliable: parallel sessions in git worktrees, background or cloud agents, and auto-merge behind the gate in CI.

## Rolling back memory
```bash
python ~/.claude/skills/memory-dream/memory_tool.py paths    # find the memory folder (python3 on macOS/Linux)
git -C <memory-folder> log --oneline
git -C <memory-folder> revert <sha>
```
