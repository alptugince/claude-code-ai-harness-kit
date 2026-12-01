---
name: skill-eval
description: Evaluate and iteratively improve a skill (or CLAUDE.md, rule or agent definition) by running it on realistic tasks in isolated subagents and scoring the results with an independent judge. Use after creating or changing a skill, or when a skill is not being followed or not producing the intended result.
disable-model-invocation: true
---

# Skill eval

An eval is a unit test for agent behaviour. A skill is only trusted once fresh agents, given realistic tasks, do the right thing with it.

## 1. Define the bar
- Target: the skill file(s) under test.
- 3-8 tasks that real usage would produce, including at least one edge case and one task where the skill should NOT change behaviour (to catch over-triggering).
- For each task, a rubric of 3-6 observable criteria with points (for example: "ran the app before claiming success - 3", "quoted file:line for the root cause - 2", "did not modify originals - 2"). Criteria must be checkable from the run's output and files, not from intent.

## 2. Isolate the runs
- Create one working directory per run with neutral names (`run-a1`, `run-b2`) and copy only the inputs the task needs. Agents behave differently when they can tell they are being evaluated, so nothing in names, paths or prompts may mention evals, tests of the skill or expected answers.
- For code tasks prefer a git worktree per run (`git worktree add ../run-a1`) so runs cannot affect each other or the main checkout.

## 3. Run
Spawn one subagent per task (and, when comparing, one with and one without the skill, or old vs new version). Give it only the task as a user would phrase it and its working directory. Collect its final answer, the files it produced and its key tool calls.

## 4. Judge
Spawn a separate judge subagent, on a different model when available (for example `model: opus` judging `sonnet` runs, or the reverse). The judge receives the rubric and the collected outputs but not which variant produced them, and returns a score per criterion with a one-line justification quoting the evidence.

## 5. Improve and repeat
- Read the transcripts of low-scoring runs to find where the agent went wrong: it skipped the skill, misread a step, lacked a command, or the instruction was ambiguous.
- Change the skill: sharper description (trigger), shorter and more concrete steps, runnable commands, explicit "never do X" where a failure repeated.
- Re-run the whole set (not only the failing task) and keep a score table per iteration. Stop when every task meets its bar on two consecutive iterations or improvements stall; report the table and the final diff.
