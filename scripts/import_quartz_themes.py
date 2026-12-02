#!/usr/bin/env python3
"""One-off import of theme snapshots kept by the quartz-themes project.

quartz-themes stored raw Obsidian themes at various points in its history:

  obsidian/<Theme Name>/{manifest.json,theme.css}
  __OBSIDIAN/<Theme Name>/{manifest.json,theme.css}
  runner/vault/.obsidian/themes/<Theme Name>/{manifest.json,theme.css}
  fidelity/out/theme-cache/<owner>_<repo>@<version>.<file>   (on disk only)

These only fill gaps: anything already archived from the theme's own
repository wins (see SOURCE_RANK in archive.py). Snapshots whose CSS is
identical to an archived version are skipped. Snapshots without a manifest
version are stored as `quartz-<sha256 prefix>`.

Usage: scripts/import_quartz_themes.py [path/to/quartz-themes] [--dry-run]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive as A  # noqa: E402

PREFIXES = ["obsidian", "__OBSIDIAN", "runner/vault/.obsidian/themes"]
CACHE_DIR = "fidelity/out/theme-cache"


def build_lookup(registry):
    by_name, by_repo = {}, {}
    for tid, t in registry["themes"].items():
        for n in t["names"]:
            by_name.setdefault(n.lower(), tid)
        for r in t["repos"]:
            by_repo[r["repo"].lower()] = tid
    return by_name, by_repo


def git_candidates(repo: Path):
    """Yield (theme dir name, files{name: bytes}, source) from git history."""
    commits = []
    for line in A.git(
        "log", "--all", "--format=%H %ct", "--", *PREFIXES, cwd=repo
    ).decode().splitlines():
        h, ts = line.split()
        commits.append((h, int(ts)))
    A.log(f"quartz-themes: scanning {len(commits)} commits")

    seen: dict[tuple, tuple] = {}  # (prefix, dir, oids) -> (commit, ts) oldest
    for h, ts in commits:
        out = A.git("ls-tree", "-r", "-z", h, "--", *PREFIXES, cwd=repo).decode("utf-8", "replace")
        dirs: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for entry in out.split("\0"):
            if not entry:
                continue
            meta, path = entry.split("\t", 1)
            _mode, otype, oid = meta.split(" ")
            if otype != "blob":
                continue
            for p in PREFIXES:
                if path.startswith(p + "/"):
                    rest = path[len(p) + 1 :]
                    if rest.count("/") == 1:
                        d, f = rest.split("/")
                        if f in A.TRACKED_FILES:
                            dirs[(p, d)][f] = oid
                    break
        for (p, d), files in dirs.items():
            key = (p, d, tuple(sorted(files.items())))
            if key not in seen or ts < seen[key][1]:
                seen[key] = (h, ts)

    reader = A.BlobReader(repo)
    for (p, d, files), (h, ts) in seen.items():
        data = {f: reader.read(oid) for f, oid in files}
        data = {f: b for f, b in data.items() if b is not None}
        yield d, None, data, {
            "type": "quartz-themes",
            "path": f"{p}/{d}",
            "commit": h,
            "date": A.iso(ts),
        }
    reader.close()


def cache_candidates(repo: Path):
    """Yield candidates from the on-disk theme cache."""
    cache = repo / CACHE_DIR
    if not cache.is_dir():
        return
    groups: dict[tuple[str, str], dict[str, bytes]] = defaultdict(dict)
    pat = re.compile(r"^([A-Za-z0-9-]+)_(.+)@(.+?)\.(manifest\.json|theme\.css|obsidian\.css)$")
    for f in cache.iterdir():
        m = pat.match(f.name)
        if m:
            owner, name, ver, kind = m.groups()
            groups[(f"{owner}/{name}", ver)][kind] = f.read_bytes()
    for (repo_name, ver), files in groups.items():
        head_manifest = groups.get((repo_name, "HEAD"), {}).get("manifest.json")
        if ver != "HEAD" and "manifest.json" not in files and head_manifest is not None:
            if A.manifest_version(head_manifest) == A.safe_version(ver):
                files = {**files, "manifest.json": head_manifest}
        if not any(k in files for k in A.CSS_FILES):
            continue
        yield None, repo_name, files, {
            "type": "quartz-themes",
            "path": f"{CACHE_DIR}/{repo_name.replace('/', '_')}@{ver}",
            "requested_version": ver,
        }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("path", nargs="?", default=str(Path.home() / "Repos" / "quartz-themes"))
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    repo = Path(args.path).expanduser()
    registry = A.read_json(A.REGISTRY_FILE, None)
    if not registry:
        sys.exit("registry.json missing; run `archive.py registry` first")
    by_name, by_repo = build_lookup(registry)
    archive = A.Archive(dry_run=args.dry_run)

    stats = defaultdict(int)
    unmatched = set()
    hashes: dict[str, set[str]] = {}

    def candidates():
        yield from git_candidates(repo)
        yield from cache_candidates(repo)

    for dirname, repo_name, files, source in candidates():
        stats["candidates"] += 1
        manifest = A.parse_json_bytes(files["manifest.json"]) if "manifest.json" in files else None
        tid = None
        if repo_name:
            tid = by_repo.get(repo_name.lower())
        if not tid and dirname:
            tid = by_name.get(dirname.lower())
        if not tid and isinstance(manifest, dict) and manifest.get("name"):
            tid = by_name.get(str(manifest["name"]).lower())
        if not tid:
            unmatched.add(repo_name or dirname)
            stats["unmatched"] += 1
            continue
        css_hashes = {A.sha256(b) for k, b in files.items() if k in A.CSS_FILES}
        if not css_hashes:
            continue
        known = hashes.setdefault(tid, archive.known_hashes(tid))
        if css_hashes <= known:
            stats["already archived"] += 1
            continue
        version = A.manifest_version(files.get("manifest.json"))
        if not version:
            version = f"quartz-{sorted(css_hashes)[0][:12]}"
        if archive.store(tid, version, source, files):
            known.update(css_hashes)
            stats["imported"] += 1
        else:
            stats["conflicts with upstream (kept upstream)"] += 1

    for k, v in stats.items():
        A.log(f"{k}: {v}")
    if unmatched:
        A.log(f"unmatched theme names ({len(unmatched)}): {', '.join(sorted(unmatched)[:40])}")


if __name__ == "__main__":
    main()
