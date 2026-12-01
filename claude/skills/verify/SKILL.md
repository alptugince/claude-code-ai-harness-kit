---
name: verify
description: Prove that a change or deliverable actually works, with evidence, before reporting it done. Use after implementing or fixing anything (code, app, game, script, document, data pipeline, config) and whenever about to say "done", "fixed" or "works".
---

# Verify

Being correct means the artifact was run the way its user runs it, and the result was observed. Reading code and deciding it looks fine is not verification.

## 1. Find the project's own verification first
- If `.claude/skills/verify-<project>/SKILL.md` or a `FEATURES.md` feature map exists, load it and follow it. It overrides the generic steps below.
- Check `CLAUDE.md`, `README`, `package.json`/`pubspec.yaml`/`Makefile`/`justfile`/`pyproject.toml` for the real test, build and run commands.

## 2. Define the claim
Write one line per behaviour that must be true, phrased so it can be observed: "Tapping Save with an empty title shows the validation error in all locales", not "save works".

## 3. Run the strongest check available for each claim
Pick the highest rung you can reach:
1. Exercise it end to end the way the user would: run the app/CLI/game/service and drive it (browser automation, simulator, emulator, headless engine, HTTP calls, the CLI itself).
2. Integration or end-to-end tests that hit real components.
3. Unit tests that target the changed behaviour, including a test that fails without the change.
4. Build, type-check, lint and static analysis.
5. Reading the code. Only as a last resort, and labelled as unverified.

Domain specifics:
- **UI / mobile / web**: run it, navigate to the feature, capture screenshots in light and dark theme and at least two locales, read the console and logs for errors.
- **Games**: run a headless or scripted scene, assert on state (positions, scores, frame time), capture a frame; check that input, physics and save/load work.
- **Backend / CLI**: call the real endpoints or commands with valid, invalid and edge inputs; check status codes, output and side effects (database rows, files).
- **Data / analysis**: re-run the computation from raw input, check row counts, totals and a few hand-computed values.
- **Documents / reports**: render the output (PDF/HTML/DOCX) and look at it; check every figure against its source and every link and reference.
- **Security fixes in your own code**: add a regression test showing the unsafe input is now rejected or neutralised, and run the existing test suite.
- **Performance**: measure before and after with the same method (profiler, trace, benchmark); report numbers, not impressions.

## 4. Report with evidence
For every claim: PASS or FAIL, the command or action used, and the decisive output (trimmed log lines, test names, a screenshot path, the measured number). List anything that could not be verified and why. Never report a claim as passing without its evidence.

## 5. When verification fails
Do not patch the symptom. Switch to the `root-cause` skill, fix, then run this skill again from step 3.
