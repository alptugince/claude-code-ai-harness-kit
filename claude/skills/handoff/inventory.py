#!/usr/bin/env python3
"""File inventory for handoffs.

  inventory.py create <dir> [-o manifest.csv]   path,size,sha256 for every file
  inventory.py verify <manifest.csv> <dir>      report unchanged / changed / missing / new
  inventory.py refs <doc> [<doc> ...] --root <dir>
                                                 find file names referenced in docs that do not exist under <dir>
Exit code 1 when verify finds changes or refs finds missing files.
"""

import argparse
import csv
import hashlib
import re
import sys
import zipfile
from pathlib import Path

IGNORED = {".git", "node_modules", ".dart_tool", "__pycache__", ".venv", ".DS_Store"}
REF_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:md|txt|csv|json|ya?ml|toml|py|sh|js|ts|dart|png|jpe?g|gif|svg|webp|mp4|mov|wav|mp3|pdf|docx|xlsx|pptx|zip|html|css|gd|tscn|cs|unity|blend|fbx|glb))(?![\w/-])",
    re.IGNORECASE,
)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk(root):
    for path in sorted(root.rglob("*")):
        if path.is_file() and not any(part in IGNORED for part in path.relative_to(root).parts):
            yield path


def create(args):
    root = Path(args.dir).resolve()
    rows = [[p.relative_to(root).as_posix(), p.stat().st_size, sha256(p)] for p in walk(root)]
    if args.output:
        with open(args.output, "w", newline="", encoding="utf-8") as out:
            csv.writer(out).writerows([["path", "size", "sha256"], *rows])
        print(f"{len(rows)} files -> {args.output}")
    else:
        csv.writer(sys.stdout).writerows([["path", "size", "sha256"], *rows])
    return 0


def verify(args):
    root = Path(args.dir).resolve()
    with open(args.manifest, newline="", encoding="utf-8") as fh:
        expected = {row["path"]: row["sha256"] for row in csv.DictReader(fh)}
    actual = {p.relative_to(root).as_posix(): p for p in walk(root)}
    changed = [p for p in expected if p in actual and sha256(actual[p]) != expected[p]]
    missing = [p for p in expected if p not in actual]
    new = [p for p in actual if p not in expected]
    print(f"unchanged: {len(expected) - len(changed) - len(missing)}")
    for label, items in (("changed", changed), ("missing", missing), ("new", new)):
        print(f"{label}: {len(items)}")
        for item in items:
            print(f"  {item}")
    return 1 if changed or missing else 0


def available_names(root):
    names = set()
    for path in walk(root):
        rel = path.relative_to(root).as_posix()
        names.add(rel)
        names.add(path.name)
        if path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as zf:
                    for member in zf.namelist():
                        names.add(member.rstrip("/"))
                        names.add(member.rstrip("/").split("/")[-1])
            except zipfile.BadZipFile:
                pass
    return names


def refs(args):
    root = Path(args.root).resolve()
    names = available_names(root)
    missing = {}
    for doc in args.docs:
        text = Path(doc).read_text(encoding="utf-8", errors="ignore")
        for match in REF_RE.finditer(text):
            ref = match.group(1).lstrip("./")
            if ref not in names and ref.split("/")[-1] not in names:
                missing.setdefault(ref, set()).add(Path(doc).name)
    if not missing:
        print("all referenced files are present")
        return 0
    print(f"{len(missing)} referenced files not found under {root}:")
    for ref, docs in sorted(missing.items()):
        print(f"  {ref}  (referenced in {', '.join(sorted(docs))})")
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create")
    p.add_argument("dir")
    p.add_argument("-o", "--output")
    p.set_defaults(func=create)
    p = sub.add_parser("verify")
    p.add_argument("manifest")
    p.add_argument("dir")
    p.set_defaults(func=verify)
    p = sub.add_parser("refs")
    p.add_argument("docs", nargs="+")
    p.add_argument("--root", required=True)
    p.set_defaults(func=refs)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
