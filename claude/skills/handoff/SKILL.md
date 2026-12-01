---
name: handoff
description: "Run a delegated assignment (a package, folder, release or brief to inspect, prepare, document or hand over): scope it, inventory the inputs, produce outputs next to untouched originals, report findings and stop at an approval gate."
---

# Handoff

## 1. Assignment card (write it before working)
- **Inputs**: exact files/folders/links received.
- **Deliverables**: file names and what each must contain.
- **Must stay unchanged**: originals, external systems, anything published.
- **Stopping point**: "return the deliverables and wait for review". Nothing gets sent, published, merged or deleted without explicit approval.
- **Decisions reserved for the owner**: list them; do not resolve them silently.

If any of these is unclear and a wrong guess would be costly, ask before starting.

## 2. Inventory the inputs
Use `inventory.py` from this skill's directory:
```bash
python <skill-dir>/inventory.py create <input-dir> -o INPUT-MANIFEST.csv
python <skill-dir>/inventory.py refs <input-dir>/README.md --root <input-dir>
```
If `python` is not found, use `python3` (macOS/Linux) or `py` (Windows).
`refs` lists every file a document mentions that is not in the package (archives are searched too). Missing references are findings: they mean the reader would hit dead ends.

## 3. Inspect
- Follow the documented path exactly as a new reader would: which file first, what to run, what they need to bring.
- Note contradictions (two entry points, outdated instructions), missing permissions or rights, claims that cannot be checked from the package, and anything that implies work was done when it was not.
- Classify each finding: blocking, fix in deliverables, needs owner decision, minor.

## 4. Produce deliverables next to the originals
Typical set (adapt names to the assignment):
- `START-HERE.md`: the single recommended route for the reader.
- `HANDOFF-MANIFEST.csv`: every input and output with its role.
- `NOTE.txt`: the short message for the recipient, within any requested word limit.
- `SESSION-REPORT.md`: what was checked, findings with counts and status (resolved / open / owner decision), what was not verified.

## 5. Verify and stop
```bash
python <skill-dir>/inventory.py verify INPUT-MANIFEST.csv <input-dir>
```
must report 0 changed and 0 missing originals. Paste any message that needs approval verbatim into the reply, then stop and wait. After approval, do only what was approved (for example "approved but hold" means do not send).

## Delegating to subagents
Give each subagent the same assignment card: inputs, deliverable format, what must not change, and the stopping point. Ask for evidence (file:line, command output) rather than conclusions.
