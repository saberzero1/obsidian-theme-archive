#!/usr/bin/env python3
"""Fill gaps in the archive from themes committed inside public Obsidian vaults.

Many people push their vault, `.obsidian/` folder included, to GitHub (often
nested, e.g. `content/.obsidian` for Quartz sites). Obsidian stores installed
themes there byte-for-byte, so a vault's git history can hold several versions
of a theme, including versions or whole themes that are gone elsewhere.

Subcommands
-----------
discover   Find vault repositories by searching GitHub code for theme
           manifests by name (works at any path depth), plus legacy
           `themes/<Name>.css` files for themes whose repositories are gone.
           Resumable; results go to state/vaults.json.
           --repos-file adds repositories from a file (one owner/repo per line).
import     Walk each vault's history for theme folders at any depth, verify
           copies, and store versions the archive doesn't have yet.

Verification. A copy is accepted only when its manifest names a registered
theme and its author matches that theme (registry authors, repository owners,
or the author in an upstream manifest already archived). Manifest-less legacy
files are accepted only for themes whose repositories are all gone, on an exact
name match, as `vault-<sha256 prefix>`.

Vault copies rank lowest (below quartz-themes): they never replace a version
from the theme's own repository. When vaults disagree about a version, the
copy found in the most vaults wins. Each version's archive.json lists the
vaults and commits it came from.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive as A  # noqa: E402
from import_quartz_themes import Matcher, norm  # noqa: E402

VAULTS_FILE = A.ROOT / "state" / "vaults.json"

# <anything>/themes/<Theme Name>/{manifest.json,theme.css,obsidian.css}
FOLDER_RE = re.compile(r"^(?P<dir>(?:.*/)?themes/(?P<name>[^/]+))/(?P<file>manifest\.json|theme\.css|obsidian\.css)$")
# <anything>/themes/<Theme Name>.css  (Obsidian before 0.16)
LEGACY_RE = re.compile(r"^(?P<dir>(?:.*/)?themes)/(?P<name>[^/]+)\.css$")


def in_config_dir(path: str) -> bool:
    """Theme paths must sit under an Obsidian config folder (.obsidian, etc.)."""
    parts = path.split("/")
    i = parts.index("themes") if "themes" in parts else -1
    return i > 0 and any("obsidian" in p.lower() for p in parts[:i])


def load_vaults():
    return A.read_json(VAULTS_FILE, {"repos": {}, "searched": {}})


def save_vaults(v):
    v["repos"] = dict(sorted(v["repos"].items()))
    v["searched"] = dict(sorted(v["searched"].items()))
    A.write_json(VAULTS_FILE, v)


def lost_theme_ids(registry, state) -> set[str]:
    out = set()
    for tid, t in registry["themes"].items():
        if not any(state.get(r["repo"].lower(), {}).get("status") == "ok" for r in t["repos"]):
            out.add(tid)
    return out


# --------------------------------------------------------------------------
# discover


def code_search(q: str, max_pages: int = 10) -> list[dict]:
    items = []
    for page in range(1, max_pages + 1):
        for attempt in range(6):
            r = subprocess.run(
                ["gh", "api", "-X", "GET", "search/code", "-f", f"q={q}", "-f", "per_page=100", "-f", f"page={page}"],
                capture_output=True,
                text=True,
            )
            time.sleep(6.5)  # code search allows 10 requests per minute
            if r.returncode == 0:
                break
            time.sleep(30 * (attempt + 1))
        else:
            A.log(f"  search failed: {q!r}: {r.stderr.strip()[:200]}")
            break
        d = json.loads(r.stdout)
        items += d["items"]
        if len(d["items"]) < 100 or page * 100 >= min(d["total_count"], 1000):
            break
    return items


def cmd_discover(args):
    registry = A.read_json(A.REGISTRY_FILE, None)
    state = A.read_json(A.STATE_FILE, {})
    vaults = load_vaults()
    lost = lost_theme_ids(registry, state)

    def add(repo, how):
        rec = vaults["repos"].setdefault(repo, {"found_via": []})
        if how not in rec["found_via"] and len(rec["found_via"]) < 20:
            rec["found_via"].append(how)

    if args.repos_file:
        for line in Path(args.repos_file).read_text().splitlines():
            line = line.strip()
            if re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", line):
                add(line, "repos-file")
        save_vaults(vaults)

    themes = list(registry["themes"].items())
    if args.only:
        themes = [(t, v) for t, v in themes if t in set(args.only)]
    themes.sort(key=lambda kv: (kv[0] not in lost, kv[0]))  # lost themes first
    for i, (tid, t) in enumerate(themes, 1):
        if tid in vaults["searched"] and not args.retry:
            continue
        found = set()
        for name in t["names"]:
            for it in code_search(f'filename:manifest.json "name" "{name}" minAppVersion'):
                m = FOLDER_RE.match(it["path"])
                if m and in_config_dir(it["path"]):
                    found.add(it["repository"]["full_name"])
            if tid in lost:
                for it in code_search(f'filename:"{name}.css"', max_pages=3):
                    m = LEGACY_RE.match(it["path"])
                    if m and in_config_dir(it["path"]) and norm(m["name"]) == norm(name):
                        found.add(it["repository"]["full_name"])
        for repo in found:
            add(repo, f"search:{tid}")
        vaults["searched"][tid] = A.now_iso()
        save_vaults(vaults)
        A.log(f"[{i}/{len(themes)}] {tid}: {len(found)} vaults")
    A.log(f"discover: {len(vaults['repos'])} vault repositories known")


# --------------------------------------------------------------------------
# import


def walk_vault(repo: str) -> list[dict]:
    """Every distinct theme snapshot in a vault's default-branch history."""
    with tempfile.TemporaryDirectory(prefix="ota-vault-") as tmp:
        d = Path(tmp) / "repo.git"
        A.git("clone", "-q", "--bare", "--filter=blob:none", "--single-branch", f"https://github.com/{repo}.git", str(d), timeout=1800)
        out = A.git(
            "log", "--reverse", "--first-parent", "--diff-merges=first-parent", "--no-renames", "--raw", "--no-abbrev", "-z",
            "--format=%x01%H %ct", "HEAD", "--",
            ":(glob)**/themes/*/manifest.json", ":(glob)**/themes/*/theme.css",
            ":(glob)**/themes/*/obsidian.css", ":(glob)**/themes/*.css",
            cwd=d, check=False, timeout=1800,
        ).decode("utf-8", "replace")
        current: dict[str, str] = {}  # path -> blob oid
        snaps: dict[tuple, dict] = {}
        for chunk in out.split("\x01")[1:]:
            # With -z the header ends in NUL (sometimes followed by a newline).
            m_hdr = re.match(r"([0-9a-f]{40}) (\d+)[\0\n]*", chunk)
            if not m_hdr:
                continue
            h, ts = m_hdr.group(1), m_hdr.group(2)
            raw = chunk[m_hdr.end():]
            touched = set()
            fields = raw.lstrip("\n\0").split("\0")
            for j in range(0, len(fields) - 1, 2):
                meta, path = fields[j], fields[j + 1]
                if not meta.startswith(":"):
                    continue
                new_oid, status = meta.split()[3], meta.split()[4]
                if status.startswith("D"):
                    current.pop(path, None)
                else:
                    current[path] = new_oid
                if in_config_dir(path):
                    touched.add(path)
            for path in touched:
                m = FOLDER_RE.match(path)
                if m:
                    files = {f: current.get(f"{m['dir']}/{f}") for f in A.TRACKED_FILES}
                    key = ("folder", m["dir"], tuple(sorted((k, v) for k, v in files.items() if v)))
                    entry = {"kind": "folder", "dir": m["dir"], "name": m["name"], "files": {k: v for k, v in files.items() if v}}
                else:
                    m = LEGACY_RE.match(path)
                    if not m or path not in current:
                        continue
                    key = ("legacy", path, current[path])
                    entry = {"kind": "legacy", "dir": path, "name": m["name"], "files": {"obsidian.css": current[path]}}
                if entry["files"] and key not in snaps:
                    snaps[key] = {**entry, "commit": h, "date": A.iso(int(ts))}
        A.prefetch_blobs(d, [o for s in snaps.values() for o in s["files"].values()])
        reader = A.BlobReader(d)
        result = []
        for s in snaps.values():
            data = {f: reader.read(o) for f, o in s["files"].items()}
            s["data"] = {f: b for f, b in data.items() if b is not None}
            result.append(s)
        reader.close()
    return result


class Verifier:
    def __init__(self, registry, lost):
        self.registry = registry
        self.matcher = Matcher(registry)
        self.lost = lost
        self.authors: dict[str, set[str]] = {}
        self.names: dict[str, set[str]] | None = None

    def people(self, tid) -> set[str]:
        if tid not in self.authors:
            ppl = set(self.matcher.people(tid))
            for mf in (A.THEMES_DIR / tid).glob("*/manifest.json"):
                m = A.parse_json_bytes(mf.read_bytes())
                if isinstance(m, dict) and isinstance(m.get("author"), str):
                    ppl.add(norm(m["author"]))
            self.authors[tid] = ppl - {""}
        return self.authors[tid]

    def check(self, snap) -> tuple[str, str] | None:
        """Return (theme id, version) for an acceptable copy, else None."""
        data = snap["data"]
        if not any(f in data for f in A.CSS_FILES):
            return None
        manifest = A.parse_json_bytes(data["manifest.json"]) if "manifest.json" in data else None
        if isinstance(manifest, dict) and manifest.get("name"):
            tid = self.matcher.match(snap["name"], None, manifest)
            if not tid:
                return None
            claims = set()
            if isinstance(manifest.get("author"), str):
                claims.add(norm(manifest["author"]))
            url = manifest.get("authorUrl")
            if isinstance(url, str):
                m = re.search(r"github\.com/([A-Za-z0-9-]+)", url)
                if m:
                    claims.add(norm(m.group(1)))
            claims.discard("")
            if not claims or not (claims & self.people(tid)):
                return None
            version = A.manifest_version(data["manifest.json"])
            return (tid, version) if version else None
        # No manifest: only for lost themes, exact name, unversioned. The name
        # must be unambiguous across every theme's current and former names
        # (bcdavasconcelos's "Ayu" is not taronull's theme once called "Ayu").
        if self.names is None:
            self.names = {}
            for t_id, t in self.registry["themes"].items():
                for n in t["names"]:
                    self.names.setdefault(norm(n), set()).add(t_id)
        tids = self.names.get(norm(snap["name"]), set())
        if len(tids) != 1:
            return None
        (tid,) = tids
        if tid not in self.lost:
            return None
        css = data.get("theme.css") or data.get("obsidian.css")
        return tid, f"vault-{A.sha256(css)[:12]}"


def cmd_import(args):
    registry = A.read_json(A.REGISTRY_FILE, None)
    state = A.read_json(A.STATE_FILE, {})
    vaults = load_vaults()
    lost = lost_theme_ids(registry, state)
    verifier = Verifier(registry, lost)
    archive = A.Archive(dry_run=args.dry_run)

    repos = sorted(vaults["repos"])
    if args.only_repos:
        repos = [r for r in repos if r in set(args.only_repos)]
    todo = []
    for repo in repos:
        rec = vaults["repos"][repo]
        refs = A.ls_remote_hash(f"https://github.com/{repo}.git")
        if refs is None:
            rec["status"] = "unavailable"
            continue
        if rec.get("refs") == refs and rec.get("status") == "ok" and not args.full:
            continue
        todo.append((repo, refs))
    A.log(f"import: walking {len(todo)} of {len(repos)} vaults")

    # (tid, version) -> css hash -> list of copies
    found: dict[tuple, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    lock = threading.Lock()

    def work(item):
        repo, refs = item
        try:
            snaps = walk_vault(repo)
        except Exception as e:  # noqa: BLE001
            return repo, refs, f"error: {e}"[:300], 0
        n = 0
        for s in snaps:
            hit = verifier.check(s)
            if not hit:
                continue
            css = s["data"].get("theme.css") or s["data"].get("obsidian.css")
            with lock:
                found[hit][A.sha256(css)].append({"repo": repo, "path": s["dir"], "commit": s["commit"], "date": s["date"], "data": s["data"]})
            n += 1
        return repo, refs, "ok", n

    done = 0
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for repo, refs, status, n in pool.map(work, todo):
            rec = vaults["repos"][repo]
            rec["status"] = "ok" if status == "ok" else "error"
            if status == "ok":
                rec["refs"] = refs
                rec.pop("error", None)
            else:
                rec["error"] = status
            rec["copies"] = n
            done += 1
            if done % 50 == 0:
                A.log(f"[{done}/{len(todo)}] vaults walked")
                if not args.dry_run:
                    save_vaults(vaults)

    def support(item):
        _key, by_hash = item
        copies = [c for cs in by_hash.values() for c in cs]
        return (-len({c["repo"] for c in copies}), min(c["date"] for c in copies))

    # Best-supported candidates first: when two versions carry identical CSS
    # (e.g. manifests saying "1.1" and "1.1.0"), only the first is stored.
    # Versions checked by hand and found not to be real releases (a local
    # build, for example), keyed "theme-id/version" with the reason.
    rejected = vaults.get("rejected", {})
    stored = 0
    for (tid, version), by_hash in sorted(found.items(), key=support):
        if f"{tid}/{version}" in rejected:
            continue
        known = archive.known_hashes(tid)
        if set(by_hash) & known:
            continue  # this exact CSS is already archived for the theme
        # Most vaults first; on a tie, the copy seen earliest.
        css_hash, copies = min(
            by_hash.items(),
            key=lambda kv: (-len({c["repo"] for c in kv[1]}), min(c["date"] for c in kv[1])),
        )
        copies.sort(key=lambda c: c["date"])
        best = copies[0]
        vaults_seen = sorted({c["repo"] for c in copies})
        source = {
            "type": "vault",
            "copies": len(vaults_seen),
            "variants": len(by_hash),
            "vaults": [
                {"repo": c["repo"], "path": c["path"], "commit": c["commit"], "date": c["date"]}
                for c in {c["repo"]: c for c in copies}.values()
            ][:10],
        }
        if archive.store(tid, version, source, best["data"]):
            stored += 1
    if not args.dry_run:
        save_vaults(vaults)
    A.log(f"import: {stored} versions stored ({len(archive.added)} new, {len(archive.updated)} updated)")
    for label in sorted(archive.added):
        A.log(f"  + {label}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--only", nargs="+", help="theme ids to search for")
    d.add_argument("--retry", action="store_true", help="search again for themes already searched")
    d.add_argument("--repos-file", help="also add these vault repositories (one owner/repo per line)")
    i = sub.add_parser("import")
    i.add_argument("--jobs", type=int, default=8)
    i.add_argument("--full", action="store_true", help="re-walk vaults even if unchanged")
    i.add_argument("--only-repos", nargs="+")
    i.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    {"discover": cmd_discover, "import": cmd_import}[args.cmd](args)


if __name__ == "__main__":
    main()
