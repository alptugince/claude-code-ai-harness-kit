#!/usr/bin/env python3
"""Approve a project's own code for the ai-harness-kit hooks.

The Stop gate runs the project's .claude/gate.py (or gate.sh) and its .claude/gate.d/ scripts, the
gate runs package.json scripts, and the post-edit hook runs prettier/eslint from node_modules. All
of that comes with the repository, so the hooks run it only for a project approved here, and only
while the gate files and package.json scripts still match what was approved.

  python harness_trust.py status  [PROJECT]   trusted / not approved / changed, and the files
  python harness_trust.py approve [PROJECT]   review the listed files first; asks for confirmation
  python harness_trust.py revoke  [PROJECT]
  python harness_trust.py list

PROJECT defaults to the current folder. Run `approve` in your own terminal: it refuses to run inside
a Claude Code session, so Claude cannot approve a project for you. Without an interactive terminal
(for example Git Bash in mintty) add --yes.
"""

import argparse
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_common = importlib.import_module("harness_common")

STATUS_TEXT = {
    "trusted": "trusted: the hooks run this project's gate and linters",
    "new": "not approved: the hooks skip this project's gate and node_modules linters",
    "changed": "changed since approval: the hooks skip them until you approve again",
}


def project_root(raw):
    root = Path(raw or os.getcwd()).expanduser().resolve()
    if not root.is_dir():
        sys.exit(f"Project folder not found: {root}")
    return root


def show(root):
    status, labels = _common.project_trust(root)
    inputs = _common.trust_inputs(root)
    print(f"{root}\n  {STATUS_TEXT[status]}")
    if inputs:
        print("  code the hooks would run (review it before approving):")
        for label in sorted(inputs):
            mark = " (changed)" if status == "changed" and label in labels else ""
            print(f"    {label}{mark}")
    for label in labels:
        if label not in inputs:
            print(f"    {label} (removed since approval)")
    if (root / "node_modules" / ".bin").is_dir():
        print("  plus node_modules/.bin/prettier and eslint, if installed, with the project's config files")
    return status


def cmd_status(args):
    show(project_root(args.project))
    return 0


def cmd_approve(args):
    if os.environ.get("CLAUDECODE"):
        print(
            "Refused: this is running inside a Claude Code session. Approve the project yourself, in your own "
            "terminal, after reviewing the files listed by `status`.",
            file=sys.stderr,
        )
        return 1
    root = project_root(args.project)
    if show(root) == "trusted":
        print("Already approved.")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("No interactive terminal to confirm in; re-run with --yes after reviewing the files.", file=sys.stderr)
            return 1
        answer = input("Allow the harness hooks to run this project's code on this machine? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Not approved.")
            return 1
    _common.set_project_trust(root, approve=True)
    print(f"Approved. Stored in {_common.TRUST_FILE}")
    return 0


def cmd_revoke(args):
    root = project_root(args.project)
    _common.set_project_trust(root, approve=False)
    print(f"Revoked: the hooks no longer run {root}'s own code.")
    return 0


def cmd_list(_args):
    data = _common._load_json(_common.TRUST_FILE)
    if not data:
        print("No approved projects.")
    for key, entry in sorted(data.items()):
        approved = entry.get("approved", "?") if isinstance(entry, dict) else "?"
        print(f"{approved}  {key}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, func in (("status", cmd_status), ("approve", cmd_approve), ("revoke", cmd_revoke)):
        p = sub.add_parser(name)
        p.add_argument("project", nargs="?")
        if name == "approve":
            p.add_argument("--yes", action="store_true", help="skip the confirmation question")
        p.set_defaults(func=func)
    sub.add_parser("list").set_defaults(func=cmd_list)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
