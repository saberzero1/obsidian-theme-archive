#!/usr/bin/env python3
"""Commit and push the archive in batches that stay under GitHub's limits.

GitHub rejects pushes larger than 2 GB and files larger than 100 MB. This
commits themes/ in batches of at most --max-batch raw bytes (a pack is never
meaningfully larger than its raw content, so a 1.5 GB batch can't exceed the
push limit) and pushes after every batch. Themes larger than one batch are
split by version.

Order matters:
  1. .gitattributes, scripts and README first, so line-ending rules apply
     before any theme file is committed.
  2. themes/ in batches.
  3. registry.json, state/, THEMES.md and the workflow last, so the scheduled
     job can't start while the upload is half done.

Safe to re-run: paths that are already committed stage nothing and are
skipped.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILE_LIMIT = 100 * 1024**2


def run(*args, input=None, check=True):
    res = subprocess.run(args, cwd=ROOT, input=input, text=True, capture_output=True)
    if check and res.returncode != 0:
        sys.exit(f"{' '.join(args)} failed:\n{res.stderr}")
    return res


def dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            total += os.path.getsize(os.path.join(dirpath, f))
    return total


def staged_anything() -> bool:
    return run("git", "diff", "--cached", "--quiet", check=False).returncode != 0


def commit_and_push(paths: list[str], message: str, args) -> bool:
    run("git", "add", "--pathspec-from-file=-", input="\n".join(paths) + "\n")
    if not staged_anything():
        return False
    if args.dry_run:
        print(f"[dry-run] would commit: {message}")
        run("git", "reset", "-q")
        return True
    run("git", "commit", "-q", "-m", message)
    for attempt in range(1, 6):
        t = time.time()
        res = run("git", "push", "-q", args.remote, f"HEAD:{args.branch}", check=False)
        if res.returncode == 0:
            print(f"  pushed in {time.time() - t:.0f}s")
            return True
        print(f"  push failed (attempt {attempt}): {res.stderr.strip()}", file=sys.stderr)
        time.sleep(15 * attempt)
    sys.exit("giving up; fix the problem and re-run (committed batches are kept)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--max-batch", type=float, default=1.5, help="raw GB per commit/push (default 1.5)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--branch", default="master")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    limit = int(args.max_batch * 1024**3)

    if not run("git", "check-attr", "text", "--", "themes/x/1/theme.css").stdout.strip().endswith("unset"):
        sys.exit(".gitattributes must mark themes/** as -text before committing themes")

    # 1. Tooling.
    print("phase 1: tooling")
    commit_and_push(
        [".gitattributes", "README.md", "scripts"],
        "Add archive tooling",
        args,
    )

    # 2. Themes.
    units: list[tuple[str, int]] = []
    oversized = []
    for theme in sorted((ROOT / "themes").iterdir()):
        if not theme.is_dir():
            continue
        for f in theme.rglob("*"):
            if f.is_file() and f.stat().st_size > FILE_LIMIT:
                oversized.append(str(f.relative_to(ROOT)))
        size = dir_size(theme)
        if size <= limit:
            units.append((f"themes/{theme.name}", size))
        else:
            for v in sorted(theme.iterdir()):
                units.append((str(v.relative_to(ROOT)), dir_size(v)))
    if oversized:
        sys.exit("files over GitHub's 100 MB limit (exclude or use LFS):\n  " + "\n  ".join(oversized))

    batches: list[list[str]] = [[]]
    sizes = [0]
    for path, size in units:
        if batches[-1] and sizes[-1] + size > limit:
            batches.append([])
            sizes.append(0)
        batches[-1].append(path)
        sizes[-1] += size
    print(f"phase 2: {len(units)} theme paths in {len(batches)} batches")
    for i, (batch, size) in enumerate(zip(batches, sizes), 1):
        first = batch[0].split("/")[1]
        last = batch[-1].split("/")[1]
        label = first if first == last else f"{first} … {last}"
        print(f"batch {i}/{len(batches)}: {label} ({size / 1024**3:.2f} GB raw)")
        if not commit_and_push(batch, f"Archive themes: {label} ({i}/{len(batches)})", args):
            print("  already committed")

    # 3. Metadata and automation.
    print("phase 3: metadata and workflow")
    commit_and_push(
        ["registry.json", "state", "THEMES.md", ".github"],
        "Add registry, state, index and daily archive workflow",
        args,
    )
    print("done")


if __name__ == "__main__":
    main()
