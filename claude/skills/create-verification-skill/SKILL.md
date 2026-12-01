---
name: create-verification-skill
description: Build or update a project-specific verification skill and feature map so agents can run, drive and inspect this exact project (app, game, service, CLI, pipeline) without a human checking for them. Use when starting serious work on a project, when agents keep failing to find or exercise features, or when the feature map is out of date.
disable-model-invocation: true
---

# Create (or maintain) a verification skill

Output lives in the project so the whole team and every agent benefit:
- `.claude/skills/verify-<project>/SKILL.md`: how to start, drive, inspect and tear down the project.
- `.claude/skills/verify-<project>/FEATURES.md`: the feature map.
- Helper scripts next to them when a step needs more than one command.

## 1. Explore before writing
Use subagents in parallel to collect, each returning file:line evidence:
- How the project is built, started and stopped in dev (commands, ports, env vars, seed data, test accounts that exist for local use).
- How a user reaches every feature: routes, screens, menus, scenes, commands, endpoints, keyboard shortcuts.
- Stable handles for automation: widget Keys, test IDs, ARIA labels, node paths, scene names, endpoint paths, CLI flags.
- Existing test, debug and profiling tooling (integration tests, Playwright, simulators, headless engine flags, profilers, log locations).

## 2. Choose the control channel
Pick the most direct programmatic way to act like a user and observe the result:
- Web / Electron: Playwright or Chrome DevTools Protocol (DOM, console, network, screenshots, performance traces).
- Flutter / mobile: `integration_test` with `flutter drive`, emulator/simulator commands, `flutter screenshot`, DevTools timeline.
- Games: the engine's headless or test mode (Godot `--headless` with a test scene, Unity batchmode test runner, a scripted input replay), plus frame-time and state dumps.
- Services / CLIs: the real binary or HTTP API against a local instance with fixtures.
- Data pipelines: a small fixture dataset with known expected outputs.

## 3. Write `SKILL.md`
Sections: Start, Health check (how to know it is ready), Drive (how to perform actions), Observe (screenshots, logs, traces, state), Reset (back to a clean state), Teardown, Known pitfalls. Every command must be copy-paste runnable and must have actually been run while writing the skill.

## 4. Write `FEATURES.md`
One entry per user-facing feature:
```
## <Feature name>
- What it does (user point of view)
- How to get there: <navigation steps / route / command>
- Handles: <keys, selectors, endpoints>
- Sub-features and states: <empty, loading, error, permissions>
- Preconditions: <data, flags, account state>
- Code: <main files/directories>
```

## 5. Prove the skill works
Run the `skill-eval` skill on it with at least three realistic tasks ("reproduce: sidebar is laggy", "check the settings page in dark mode in German", "confirm the export button works with an empty project"). Fix the skill until fresh subagents complete them without help.

## Maintenance mode
When invoked on a project that already has the skill: diff the current routes/screens/commands against `FEATURES.md`, add missing features, remove deleted ones, re-run every command in `SKILL.md`, and re-run `skill-eval`.
