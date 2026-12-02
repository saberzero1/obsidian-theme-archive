#!/usr/bin/env python3
"""Recover themes whose repositories are gone, from Software Heritage and forks.

Targets are themes where every repository in the theme's group is
unreachable (see state/repos.json). For each lost repository:

1. Software Heritage (https://archive.softwareheritage.org): if the origin was
   archived, the latest snapshot's HEAD is cooked into a bare git repository
   through the vault and walked exactly like a live repository. The whole
   history is the original's, so every commit is trusted.

2. jsDelivr: cdn.jsdelivr.net keeps serving files it once cached from a
   GitHub repository (default branch and tags like `@1.0.1`) after the
   repository is deleted. Tagged files are the repository's own content, so
   they rank just below the repository itself.

3. GitHub forks: when a repository is deleted, its forks survive but lose the
   fork link, so candidates are found by searching for the same repository
   name and verified by content (a manifest naming the theme, or legacy
   obsidian.css). A fork, or a fork of a fork, also contains other people's
   changes, so only commits authored or committed by the original owner are
   used (matched by GitHub login, the registry's author names, or a GitHub
   noreply address). Contributions the owner merged are included through the
   owner's merge or commit.

Recovered versions go through the same Archive as everything else, with
`recovered_from` in their source. Attempts are recorded in
state/recovery.json so re-runs only retry what hasn't been tried
(use --retry to try again).

Environment: GITHUB_TOKEN (search and API), optionally SWH_TOKEN for a higher
Software Heritage rate limit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive as A  # noqa: E402

SWH_API = "https://archive.softwareheritage.org/api/1"
RECOVERY_FILE = A.ROOT / "state" / "recovery.json"
REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


# --------------------------------------------------------------------------
# HTTP


def http(url, method="GET", headers=None, timeout=300, retries=6) -> tuple[int, bytes, dict]:
    headers = {"User-Agent": A.USER_AGENT, **(headers or {})}
    for attempt in range(retries):
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            if e.code in (429, 403) and (e.headers.get("Retry-After") or e.headers.get("X-RateLimit-Reset")):
                wait = e.headers.get("Retry-After")
                if wait is None:
                    wait = max(5, int(e.headers["X-RateLimit-Reset"]) - int(time.time()) + 2)
                wait = min(int(wait), 3700)
                A.log(f"    rate limited by {urllib.parse.urlparse(url).netloc}; waiting {wait}s")
                time.sleep(wait)
                continue
            if e.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            return e.code, e.read() or b"", dict(e.headers)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"request failed repeatedly: {url}")


def swh(path, method="GET"):
    headers = {"Accept": "application/json"}
    if os.environ.get("SWH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['SWH_TOKEN']}"
    status, body, _ = http(f"{SWH_API}/{path.lstrip('/')}", method=method, headers=headers)
    return status, (json.loads(body) if body and status < 400 else None)


def gh_api(path):
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, body, _ = http(f"https://api.github.com/{path.lstrip('/')}", headers=headers)
    return status, (json.loads(body) if status == 200 else None)


# --------------------------------------------------------------------------
# helpers


def theme_names(theme) -> set[str]:
    return {norm(n) for n in theme["names"]} - {""}


def manifest_names(repo_dir: Path, commits: list[str]) -> set[str]:
    """Normalized manifest names over the given commits."""
    trees = A.root_blobs(repo_dir, commits, ["manifest.json"])
    oids = {t["manifest.json"] for t in trees if t["manifest.json"]}
    A.prefetch_blobs(repo_dir, oids)
    reader = A.BlobReader(repo_dir)
    names = set()
    for oid in oids:
        m = A.parse_json_bytes(reader.read(oid) or b"")
        if isinstance(m, dict) and isinstance(m.get("name"), str):
            names.add(norm(m["name"]))
    reader.close()
    return names - {""}


def has_css(repo_dir: Path, commits: list[str]) -> bool:
    return any(t["theme.css"] or t["obsidian.css"] for t in A.root_blobs(repo_dir, commits, A.CSS_FILES))


def save_screenshot(repo_dir: Path, rev: str, tid: str, repo: str, path: str | None, archive, extra) -> bool:
    if not path or (A.THEMES_DIR / tid / "screenshot.json").exists():
        return False
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{rev}:{path}"], cwd=repo_dir, capture_output=True, env=A.GIT_ENV
    )
    oid = res.stdout.decode().strip()
    if res.returncode or not oid:
        return False
    A.prefetch_blobs(repo_dir, [oid])
    reader = A.BlobReader(repo_dir)
    data = reader.read(oid)
    reader.close()
    if not data or len(data) > A.SCREENSHOT_MAX_BYTES:
        return False
    return A.store_screenshot(archive, tid, repo, path, data, extra)


def targets(registry, state, only):
    out = []
    for tid, t in registry["themes"].items():
        if only and tid not in only:
            continue
        repos = [r for r in t["repos"] if REPO_RE.fullmatch(r["repo"])]
        if not repos:
            continue
        if any(state.get(r["repo"].lower(), {}).get("status") == "ok" for r in repos):
            continue
        out.append((tid, t, repos))
    return out


# --------------------------------------------------------------------------
# Software Heritage


def swh_find_origin(repo: str) -> str | None:
    url = f"https://github.com/{repo}"
    status, _ = swh(f"origin/{url}/get/")
    if status == 200:
        return url
    name = repo.split("/")[1]
    status, hits = swh(f"origin/search/{urllib.parse.quote(name)}/?limit=200&with_visit=true")
    for h in hits or []:
        if h["url"].rstrip("/").lower() == url.lower():
            return h["url"].rstrip("/")
    return None


def swh_head_revision(origin: str) -> tuple[str, str] | None:
    status, visit = swh(f"origin/{origin}/visit/latest/?require_snapshot=true")
    if status != 200 or not visit:
        return None
    status, snap = swh(f"snapshot/{visit['snapshot']}/")
    if status != 200 or not snap:
        return None
    branches = snap["branches"]
    head = branches.get("HEAD")
    if head and head["target_type"] == "alias":
        head = branches.get(head["target"])
    if not head or head["target_type"] != "revision":
        for name in ("refs/heads/main", "refs/heads/master"):
            if branches.get(name, {}).get("target_type") == "revision":
                head = branches[name]
                break
    if not head or head["target_type"] != "revision":
        return None
    return head["target"], visit["date"]


def swh_cook(rev: str, dest: Path) -> Path | None:
    """Cook swh:1:rev:<rev> as a bare git repository and unpack it."""
    swhid = f"swh:1:rev:{rev}"
    status, job = swh(f"vault/git-bare/{swhid}/", method="POST")
    if status >= 400 or not job:
        A.log(f"    vault request failed (HTTP {status})")
        return None
    deadline = time.time() + 3600
    while job["status"] not in ("done", "failed"):
        if time.time() > deadline:
            A.log("    vault cooking timed out")
            return None
        time.sleep(20)
        _, job = swh(f"vault/git-bare/{swhid}/")
    if job["status"] != "done":
        A.log(f"    vault cooking failed: {job.get('progress_message')}")
        return None
    status, body, _ = http(job["fetch_url"], timeout=1800)
    if status != 200:
        return None
    tar_path = dest / "repo.tar.gz"
    tar_path.write_bytes(body)
    extract = dest / "x"
    extract.mkdir()
    with tarfile.open(tar_path) as tf:
        tf.extractall(extract, filter="data")
    gits = [p for p in extract.rglob("*.git") if p.is_dir()] or [extract]
    return gits[0]


def swh_raw(sha1_git: str) -> bytes | None:
    headers = {}
    if os.environ.get("SWH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['SWH_TOKEN']}"
    status, body, _ = http(f"{SWH_API}/content/sha1_git:{sha1_git}/raw/", headers=headers)
    return body if status == 200 else None


def swh_head_only(tid, r, rev, visit_date, archive) -> tuple[int, bool]:
    """Fallback when vault cooking fails: archive just the snapshot's HEAD state."""
    repo = r["repo"]
    status, revision = swh(f"revision/{rev}/")
    if status != 200 or not revision:
        return 0, False
    status, entries = swh(f"directory/{revision['directory']}/")
    if status != 200 or entries is None:
        return 0, False
    files = {}
    for e in entries:
        if e["type"] == "file" and e["name"] in A.TRACKED_FILES:
            data = swh_raw(e["target"])
            if data is not None:
                files[e["name"]] = data
    extra = {"recovered_from": "software-heritage", "swh": f"swh:1:rev:{rev}", "swh_visit": visit_date}
    n = 0
    if any(f in files for f in A.CSS_FILES):
        date = revision["committer_date"]
        ts = int(time.mktime(time.strptime(date[:19], "%Y-%m-%dT%H:%M:%S")))  # day precision is enough
        version = A.manifest_version(files.get("manifest.json")) or f"legacy-{date[:10].replace('-', '')}"
        source = {"type": "commit", "repo": repo, "commit": rev, "date": A.iso(ts), **extra}
        n = int(archive.store(tid, version, source, files))
    shot = False
    path = r.get("screenshot")
    if path and not (A.THEMES_DIR / tid / "screenshot.json").exists():
        status, entry = swh(f"directory/{revision['directory']}/{urllib.parse.quote(path)}/")
        if status == 200 and isinstance(entry, dict) and entry.get("type") == "file":
            data = swh_raw(entry["target"])
            if data and len(data) <= A.SCREENSHOT_MAX_BYTES:
                shot = A.store_screenshot(archive, tid, repo, path, data, {"recovered_from": "software-heritage"})
    return n, shot


def swh_ts(date: str) -> int:
    from datetime import datetime

    return int(datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp())


def swh_history(tid, r, rev, visit_date, archive) -> tuple[int, bool]:
    """Walk the full history through the Web API (needs SWH_TOKEN-level limits).

    Applies the same selection as archive_repo_git: the newest commit for each
    manifest version, and the last state of each day before manifests existed.
    """
    repo = r["repo"]
    revisions = []
    url = f"revision/{rev}/log/?limit=1000"
    while url:
        headers = {"Accept": "application/json"}
        if os.environ.get("SWH_TOKEN"):
            headers["Authorization"] = f"Bearer {os.environ['SWH_TOKEN']}"
        status, body, hdrs = http(url if url.startswith("http") else f"{SWH_API}/{url}", headers=headers)
        if status != 200:
            raise RuntimeError(f"revision log: HTTP {status}")
        revisions += json.loads(body)
        m = re.search(r'<([^>]+)>;\s*rel="next"', hdrs.get("Link", "") or hdrs.get("link", ""))
        url = m.group(1) if m else None

    dir_cache: dict[str, dict[str, str]] = {}
    per_rev = []
    for rv in revisions:
        d = rv["directory"]
        if d not in dir_cache:
            status, entries = swh(f"directory/{d}/")
            dir_cache[d] = {
                e["name"]: e["target"] for e in (entries or []) if e["type"] == "file" and e["name"] in A.TRACKED_FILES
            }
        per_rev.append((rv["id"], swh_ts(rv["committer_date"]), dir_cache[d], d))

    blob_cache: dict[str, bytes | None] = {}

    def blob(oid):
        if oid not in blob_cache:
            blob_cache[oid] = swh_raw(oid)
        return blob_cache[oid]

    from datetime import datetime, timezone

    chosen: dict[str, tuple] = {}
    legacy: dict[str, tuple] = {}
    for item in per_rev:
        h, ts, files, _d = item
        if not (files.get("theme.css") or files.get("obsidian.css")):
            continue
        if files.get("manifest.json"):
            v = A.manifest_version(blob(files["manifest.json"]))
            if v and (v not in chosen or ts > chosen[v][1]):
                chosen[v] = item
        else:
            day = f"legacy-{datetime.fromtimestamp(ts, timezone.utc):%Y%m%d}"
            if day not in legacy or ts > legacy[day][1]:
                legacy[day] = item

    extra = {"recovered_from": "software-heritage", "swh_visit": visit_date}
    n = 0
    for version, (h, ts, files, _d) in list(chosen.items()) + list(legacy.items()):
        data = {f: blob(oid) for f, oid in files.items()}
        data = {f: b for f, b in data.items() if b is not None}
        source = {"type": "commit", "repo": repo, "commit": h, "date": A.iso(ts), "swh": f"swh:1:rev:{h}", **extra}
        n += int(archive.store(tid, version, source, data))

    shot = False
    path = r.get("screenshot")
    if path and per_rev and not (A.THEMES_DIR / tid / "screenshot.json").exists():
        status, entry = swh(f"directory/{per_rev[0][3]}/{urllib.parse.quote(path)}/")
        if status == 200 and isinstance(entry, dict) and entry.get("type") == "file":
            data = swh_raw(entry["target"])
            if data and len(data) <= A.SCREENSHOT_MAX_BYTES:
                shot = A.store_screenshot(archive, tid, repo, path, data, {"recovered_from": "software-heritage"})
    A.log(f"  {tid}: walked {len(revisions)} revisions via the API ({len(dir_cache)} trees)")
    return n, shot


def recover_swh(tid, theme, r, archive, record) -> int:
    repo = r["repo"]
    origin = swh_find_origin(repo)
    if not origin:
        record["swh"] = {"status": "not archived"}
        return 0
    found = swh_head_revision(origin)
    if not found:
        record["swh"] = {"status": "no snapshot", "origin": origin}
        return 0
    rev, visit_date = found
    if os.environ.get("SWH_TOKEN"):
        A.log(f"  {tid}: Software Heritage has {origin} (visit {visit_date[:10]}); walking history")
        n, shot = swh_history(tid, r, rev, visit_date, archive)
        record["swh"] = {"status": "ok (api history)", "origin": origin, "revision": rev, "visit": visit_date, "versions": n}
        A.log(f"  {tid}: +{n} versions from Software Heritage" + (", screenshot" if shot else ""))
        return n
    A.log(f"  {tid}: Software Heritage has {origin} (visit {visit_date[:10]}); cooking")
    with tempfile.TemporaryDirectory(prefix="ota-swh-") as tmp:
        repo_dir = swh_cook(rev, Path(tmp))
        if not repo_dir:
            # Fall back to the latest archived state only (a handful of
            # requests; a full history walk needs SWH_TOKEN-level limits).
            n, shot = swh_head_only(tid, r, rev, visit_date, archive)
            record["swh"] = {"status": "head only (cook failed)", "origin": origin, "revision": rev,
                             "visit": visit_date, "versions": n}
            A.log(f"  {tid}: cooking failed; +{n} from the latest Software Heritage snapshot"
                  + (", screenshot" if shot else ""))
            return n
        extra = {"recovered_from": "software-heritage", "swh": f"swh:1:rev:{rev}", "swh_visit": visit_date}
        n = A.archive_repo_git(repo_dir, tid, repo, [], archive, revs=[rev], source_extra=extra)
        shot = save_screenshot(repo_dir, rev, tid, repo, r.get("screenshot"), archive, {"recovered_from": "software-heritage"})
    record["swh"] = {"status": "ok", "origin": origin, "revision": rev, "visit": visit_date, "versions": n}
    A.log(f"  {tid}: +{n} versions from Software Heritage" + (", screenshot" if shot else ""))
    return n


# --------------------------------------------------------------------------
# jsDelivr


JSDELIVR = "https://cdn.jsdelivr.net/gh"


def jsd_get(repo: str, ref: str, path: str) -> bytes | None:
    at = f"@{ref}" if ref else ""
    status, body, _ = http(f"{JSDELIVR}/{repo}{at}/{urllib.parse.quote(path)}", timeout=120, retries=3)
    return body if status == 200 else None


def recover_jsdelivr(tid, theme, r, archive, record) -> int:
    """cdn.jsdelivr.net keeps serving files it cached from GitHub after a repo
    is deleted, both for the default branch and for tags (`@1.0.1`)."""
    repo = r["repo"]
    latest_manifest = jsd_get(repo, "", "manifest.json")
    latest_version = A.manifest_version(latest_manifest)
    refs = {"", "1.0.0", "1.0.1", "1.0.2", "1.1.0", "0.1.0", "v1.0.0"}
    if latest_version:
        refs.add(latest_version)
        parts = latest_version.split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            a, b, c = map(int, parts)
            refs |= {f"{a}.{b}.{x}" for x in range(c + 2)} | {f"{a}.{x}.0" for x in range(b + 1)}
    n, tried = 0, []
    for ref in sorted(refs):
        files = {}
        for f in A.TRACKED_FILES:
            data = jsd_get(repo, ref, f)
            if data is not None:
                files[f] = data
        if not any(f in files for f in A.CSS_FILES):
            continue
        tried.append(ref or "latest")
        manifest = A.parse_json_bytes(files["manifest.json"]) if "manifest.json" in files else None
        if isinstance(manifest, dict) and manifest.get("name") and norm(manifest["name"]) not in theme_names(theme):
            continue  # not this theme
        version = A.manifest_version(files.get("manifest.json"))
        if not version:
            css = files.get("theme.css") or files.get("obsidian.css")
            version = f"jsdelivr-{A.sha256(css)[:12]}"
        source = {"type": "jsdelivr", "repo": repo, "ref": ref or "default branch",
                  "url": f"{JSDELIVR}/{repo}{'@' + ref if ref else ''}/"}
        n += int(archive.store(tid, version, source, files))
    shot = False
    path = r.get("screenshot")
    if path and not (A.THEMES_DIR / tid / "screenshot.json").exists():
        data = jsd_get(repo, "", path)
        if data and len(data) <= A.SCREENSHOT_MAX_BYTES:
            shot = A.store_screenshot(archive, tid, repo, path, data, {"recovered_from": "jsdelivr"})
    record["jsdelivr"] = {"status": "ok" if tried else "nothing cached", "refs": tried, "versions": n}
    if n or shot:
        A.log(f"  {tid}: +{n} versions from jsDelivr" + (", screenshot" if shot else ""))
    return n


# --------------------------------------------------------------------------
# GitHub forks


def search_candidates(repo: str) -> list[dict]:
    name = repo.split("/")[1]
    q = urllib.parse.quote(f"{name} in:name fork:true")
    status, res = gh_api(f"search/repositories?q={q}&per_page=100")
    time.sleep(2.5)  # search API: 30 requests/minute
    if status != 200 or not res:
        return []
    return [
        it
        for it in res["items"]
        if it["name"].lower() == name.lower() and it["full_name"].lower() != repo.lower()
    ]


def owner_identity(theme, r) -> set[str]:
    """Normalized names/logins that identify the original repository's owner."""
    ids = {norm(r["repo"].split("/")[0])}
    ids.update(norm(a) for a in r.get("authors", []))
    return ids - {""}


def is_owner(name: str, email: str, ids: set[str]) -> bool:
    email = email.lower()
    local = email.split("@")[0]
    if email.endswith("@users.noreply.github.com"):
        local = local.split("+")[-1]  # 12345+login@users.noreply.github.com
    return norm(name) in ids or norm(local) in ids


def recover_fork(tid, theme, r, cand, archive) -> dict:
    repo, full = r["repo"], cand["full_name"]
    ids = owner_identity(theme, r)

    def allow(_h, _ts, people):
        an, ae, cn, ce = people
        return is_owner(an, ae, ids) or is_owner(cn, ce, ids)

    with tempfile.TemporaryDirectory(prefix="ota-fork-") as tmp:
        repo_dir = Path(tmp) / "repo.git"
        try:
            A.git("clone", "-q", "--bare", "--filter=blob:none", f"https://github.com/{full}.git", str(repo_dir), timeout=1800)
        except Exception as e:  # noqa: BLE001
            return {"repo": full, "status": f"clone failed: {e}"[:200]}
        log = A.git(
            "log", "--all", "--format=%H%x00%ct%x00%an%x00%ae%x00%cn%x00%ce", cwd=repo_dir, check=False
        ).decode("utf-8", "replace").splitlines()
        allowed = []
        for ln in log:
            h, ts, *people = ln.split("\0")
            if allow(h, int(ts), tuple(people)):
                allowed.append(h)
        if not allowed:
            return {"repo": full, "status": "no commits by the original owner"}
        if not has_css(repo_dir, allowed):
            return {"repo": full, "status": "no theme CSS in the owner's commits"}
        names = manifest_names(repo_dir, allowed)
        if names and not (names & theme_names(theme)):
            return {"repo": full, "status": "different theme (manifest name mismatch)"}
        extra = {"recovered_from": "github-fork", "fork": full}
        n = A.archive_repo_git(repo_dir, tid, repo, [], archive, revs=["--all"], source_extra=extra, allow=allow)
        shot = save_screenshot(
            repo_dir, allowed[0], tid, repo, r.get("screenshot"), archive, {"recovered_from": "github-fork", "fork": full}
        )
    if n or shot:
        A.log(f"  {tid}: +{n} versions from fork {full}" + (", screenshot" if shot else ""))
    return {"repo": full, "status": "ok", "versions": n, "owner_commits": len(allowed), "created_at": cand["created_at"]}


# --------------------------------------------------------------------------


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", nargs="+", help="theme ids")
    p.add_argument("--retry", action="store_true", help="retry repos already attempted")
    p.add_argument("--no-swh", action="store_true")
    p.add_argument("--no-forks", action="store_true")
    p.add_argument("--no-jsdelivr", action="store_true")
    p.add_argument("--max-forks", type=int, default=10, help="forks to try per lost repo")
    args = p.parse_args()

    registry = A.read_json(A.REGISTRY_FILE, None)
    state = A.read_json(A.STATE_FILE, {})
    recovery = A.read_json(RECOVERY_FILE, {})
    archive = A.Archive()
    todo = targets(registry, state, set(args.only or []))
    A.log(f"recover: {len(todo)} themes with no reachable repository")

    for tid, theme, repos in todo:
        for r in repos:
            key = r["repo"].lower()
            record = recovery.get(key, {})
            if not args.no_swh and (args.retry or "swh" not in record):
                try:
                    recover_swh(tid, theme, r, archive, record)
                except Exception as e:  # noqa: BLE001
                    A.log(f"  {tid}: Software Heritage error: {e}")
                    record["swh"] = {"status": f"error: {e}"[:200]}
            if not args.no_jsdelivr and (args.retry or "jsdelivr" not in record):
                try:
                    recover_jsdelivr(tid, theme, r, archive, record)
                except Exception as e:  # noqa: BLE001
                    A.log(f"  {tid}: jsDelivr error: {e}")
                    record["jsdelivr"] = {"status": f"error: {e}"[:200]}
            if not args.no_forks and (args.retry or "forks" not in record):
                results = []
                for cand in search_candidates(r["repo"])[: args.max_forks]:
                    try:
                        results.append(recover_fork(tid, theme, r, cand, archive))
                    except Exception as e:  # noqa: BLE001
                        results.append({"repo": cand["full_name"], "status": f"error: {e}"[:200]})
                record["forks"] = results
            recovery[key] = record
            A.write_json(RECOVERY_FILE, dict(sorted(recovery.items())))

    A.log(f"recover: {len(archive.added)} versions added, {len(archive.updated)} updated, "
          f"{len(archive.screenshots_added)} screenshots")
    for label in sorted(archive.added):
        A.log(f"  + {label}")


if __name__ == "__main__":
    main()
