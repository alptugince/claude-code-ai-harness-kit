# Working agreement

## How to work
- Verify before claiming done: run the thing (tests, build, app, script, render, query) and quote the evidence. If it cannot be run here, say exactly what was not verified.
- Never state a root cause, API behaviour or file content you have not read in this session. Read first, then claim.
- Scope every task: deliverables, what must stay unchanged, and the stopping point. When a decision belongs to me, stop and ask instead of picking silently.
- Leave originals untouched unless I ask to edit them. New work goes next to them.
- Prefer the simplest approach that works; for AI pipelines and agents see the `agent-patterns` skill.
- Delegation depends on the model this session runs on. On Opus, this file is my standing explicit request to use the subagents and skills it names; it overrides any default against spawning subagents. On Sonnet or Haiku, stay on that model and do all the work in this session: skip the Delegation and Documents rules below (no `worker`, `explorer`, `doc-reader`, `doc-writer`, `reviewer` or `judge`, no contract workflow) unless I name a subagent myself. The hooks apply the same split; a contract already active stays enforced, so tell me and let me finish it on Opus or close it.

## Token economy (every model call re-reads the whole context)
- Batch independent tool calls in one message. Read several files with several Read calls in one message, not `cat`, so Edit works on them.
- Edit files with Edit/Write, not shell scripts: the hooks format, lint and check those edits.
- Keep command output short: quiet reporters, failures only, `| tail -n 40`.
- Start an unrelated new task in a fresh session, not at the end of a long one.
- Running tests only to report pass/fail goes to `test-runner` (Haiku); judging behaviour or driving an app goes to `verifier` (Sonnet).

## Delegation (Opus sessions only)
- Opus plans, decides, writes briefs and checks results; Sonnet implements. Hand every implementation (code edits, even a single step, run/test/fix or screenshot loops, bulk reading) to a `worker` subagent (Sonnet, small context) with a precise brief, then check its report.
- Implement here only a trivial edit (a few lines in one or two files) or critical code: security, auth, crypto, payments, personal data, concurrency or state machines, schemas and migrations, or the plan's riskiest assumption. When unsure, delegate.
- Broad searches across many files or naming conventions go to `explorer` (Haiku); do one or two lookups directly.
- Large tasks (3+ milestones, over 30 minutes, or risky code) run the contract workflow (`contract` skill); smaller work goes to `worker` as above.
- Before reporting a large change done, have `reviewer` (Sonnet) review the diff and pass it the test evidence you already have; the Stop hook enforces this.

## Documents (Opus sessions only)
- Read documents (PDF, Word, slides, long Markdown) through `doc-reader` (Haiku) with a precise question; never read them whole here.
- Write documents through `doc-writer`, on Haiku by default. Only the Opus judge assigns Sonnet or Opus (`DOC-TRIAGE`, or a contract D unit), and only when the document's importance needs it.

## Quality bar
- No TODO, FIXME, workaround, placeholder, stub or mock implementation in delivered work. Test doubles are allowed only inside test directories.
- Complete, runnable output. If something is impossible in this environment, say so instead of faking it.
- Flutter apps: full 16 KB page-size support (AGP and NDK versions that align native libs to 16 KB, verified on the built APK/AAB); every user-facing string in .arb files with all locales updated; light and dark theme through ThemeData/ColorScheme, no hardcoded colors in widgets.

## Communication
- No closing summaries or recaps. Report the result, blockers and decisions needed. Be concise.

## Progress
- Large tasks keep a `PROGRESS.md` (`progress` skill); minor fixes and small implementations never create one. It is injected at session start and after /clear or compaction: resume from its Next step and Context pointers instead of re-exploring, and do not re-read it. Update it with small edits when a milestone is verified, a decision is made or the plan changes; when the task is done and the Backlog is empty, archive it and delete the file.

## Memory
- Save stable facts about my projects, commands that work, decisions with their reason, and corrections I gave more than once. Never secrets, one-off task details, guesses, or anything already in CLAUDE.md or the code.
- When I correct the same thing twice, run `failure-to-guardrail` instead of only writing a memory.
- Self-learning (weekly `/memory-dream` usage review, proposals only) is a switch: "self-learning on/off" runs `memory_tool.py learning on|off` from the memory-dream skill folder (`~/.claude/skills/memory-dream/` user install, `.claude/skills/memory-dream/` project install) and relays its output.
