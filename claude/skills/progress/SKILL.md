---
name: progress
description: Create and maintain PROGRESS.md (task, next step, context pointers, milestones, decisions, blockers) so a new, cleared or compacted session resumes cheaply. Use for large tasks, after a verified milestone, when switching tasks, before /compact or /clear, and when the harness asks.
---

# Progress file

`PROGRESS.md` in the project root is the hand-over note between sessions. The harness injects it automatically at session start and after `/clear` or compaction, so it must stay short, current and precise. Every line costs tokens in every future session; every missing line costs a re-exploration.

## Format (keep this exact section order)
```markdown
# Progress: <project name>
Updated: <YYYY-MM-DD HH:MM>

## Current task
<one-sentence goal>. Started <YYYY-MM-DD>.
Done when: <observable criteria, e.g. "integration test login_flow passes; en+tr strings; dark mode screenshot checked">

## Next step
<the exact next action, specific enough to start without exploring: file, function, command>

## Context pointers
- <path>[:<symbol or line>]: <why it matters for the current task>
- <command that builds/tests/runs the relevant part>

## Milestones
- [x] <YYYY-MM-DD> <milestone>: verified by <test name / command / screenshot path> (<commit sha>)
- [ ] <milestone>
- [ ] <milestone>

## Decisions
- <YYYY-MM-DD> <decision>: <one-line reason>

## Blockers / open questions
- <blocker or question>, owner: <user|claude>

## Backlog
- <future task, one line>
```
Omit a section's bullets (keep the heading) when it is empty.

When the usage guard stops work (5-hour or weekly limit), add this section right after `Updated:`
and set Next step to the same action; create the file for it if it does not exist:
```markdown
## Paused (usage limit)
- When: <YYYY-MM-DD HH:MM>; why: <limit and %, reset time from the harness message>
- Done: <what this session finished, each with its evidence>
- Cut off: <the step in progress and its state: builds or not, tests pass or not, not verified>
- Next: <the exact first action after the reset>
```
Remove the section when work resumes (the graph runner removes its own).

## Rules
1. **Size**: at most 80 lines, one line per item. No code, logs, stack traces, diffs or prose paragraphs; point to files, commits, tests and commands instead.
2. **Verified only**: tick a milestone `[x]` only after the `verify` skill produced evidence, and name that evidence on the line. Unverified work stays `[ ]` with "(implemented, not verified)".
3. **Next step is mandatory and concrete**: "Add `loginFailed` key to app_en.arb and app_tr.arb, then wire it in lib/features/auth/login_page.dart:142" not "continue with login".
4. **Context pointers replace exploration**: list only the 3-10 files and commands the current task needs. On resume, read these and nothing broader unless the task requires it.
5. **Decisions prevent re-litigating**: record every choice the user made or approved and every non-obvious technical choice, with the reason.
6. **Update with small edits** (Edit tool on the changed lines, never rewrite the whole file) at these moments: a milestone is verified, the plan changes, a decision is made, a blocker appears or clears, before `/compact` or `/clear`, and at the end of any turn that changed project files (the harness Stop hook enforces this last one).
7. **Finishing a task**: move its milestones and decisions to `.claude/progress/ARCHIVE.md` as one dated block (newest first; that file is never auto-loaded). Then:
   - **Backlog has items**: promote the next Backlog item to Current task, and write its milestones and Next step.
   - **Backlog is empty**: delete `PROGRESS.md` in the same turn and report it in one line: "Task done and archived; PROGRESS.md removed". ARCHIVE.md keeps the history; the next large task creates a fresh file under the creation rule below.
8. **Truthfulness**: the file must match reality. If the code and the progress file disagree, the code wins: fix the file and note the discrepancy in Blockers.
9. **Multiple parallel tasks** (e.g. git worktrees): each worktree has its own PROGRESS.md; do not merge them.

## Starting in a project without the file
Create the file only for a **large task**, meaning at least one of:
- multi-step work with 3 or more milestones,
- work likely to take more than 30 minutes,
- work that will span more than one session.

Never create it for small work, for example: fixing a typo or a minor bug, renaming, a config tweak, a small feature in one or two files, a one-file change, or answering a question. Just do the work and finish. If the harness suggests creating it, apply these same criteria.

When the task qualifies, create it from the format above with the real current task, its milestones as you plan them, and context pointers from what you have already read. Do not explore the project just to fill the file.

## Resuming
The file is already in context; do not read it again. Start from Next step, using Context pointers. If Next step is unclear or contradicted by the code, inspect only the pointed files, fix the file, then continue.
