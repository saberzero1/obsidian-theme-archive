#!/usr/bin/env python3
"""Archive every released version of every Obsidian community theme.

Subcommands
-----------
registry   Rebuild registry.json from the full git history of
           obsidianmd/obsidian-releases (every theme ever listed).
fetch      Archive theme versions from each theme's GitHub repository
           (git history + release assets) into themes/<id>/<version>/.
index      Regenerate THEMES.md, index.json and gallery/ from registry.json
           and themes/.
all        registry + fetch + index.

Only the Python standard library and the git CLI are required. Set
GITHUB_TOKEN (or GH_TOKEN) to raise the GitHub API rate limit used for
release lookups.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
THEMES_DIR = ROOT / "themes"
REGISTRY_FILE = ROOT / "registry.json"
STATE_FILE = ROOT / "state" / "repos.json"
INDEX_FILE = ROOT / "THEMES.md"
API_INDEX_FILE = ROOT / "index.json"
MISSING_DOC = ROOT / "MISSING.md"
MISSING_RELEASES_FILE = ROOT / "state" / "missing-releases.json"
ISSUES_URL = "https://github.com/saberzero1/obsidian-theme-archive/issues/new"
# sha256 of a stylesheet -> remote hosts it loads from (only non-empty lists).
# Lets CI fill index.json without checking out the CSS.
REMOTE_HOSTS_FILE = ROOT / "state" / "remote_hosts.json"
# GitHub's answer to "where does this repo live now?" for repos no longer
# listed: {repo: {"to": "owner/name" or null, "checked": date}}.
REDIRECTS_FILE = ROOT / "state" / "redirects.json"
REDIRECTS_RECHECK_DAYS = 30
GALLERY_DIR = ROOT / "gallery"
EXCLUDE_FILE = ROOT / "excluded.txt"

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".avif"}
SCREENSHOT_MAX_BYTES = 25 * 1024**2
# GitHub rejects any push containing a file over 100 MB. One such file would
# make every daily run fail on the same commit, so never write one.
FILE_MAX_BYTES = 95 * 1024**2

RELEASES_REPO = "https://github.com/obsidianmd/obsidian-releases.git"
LIST_FILES = ["community-themes.json", "community-css-themes.json"]
REMOVED_FILE = "community-css-themes-removed.json"

# The community directory, which obsidian-releases now mirrors every couple
# of hours (and will eventually replace). Its feed lists new themes and
# releases from about the last two days; each theme's page names its repo.
DIRECTORY = "https://community.obsidian.md"
DIRECTORY_FEED = f"{DIRECTORY}/themes/feed.xml"
# The canonical current theme list, in community-css-themes.json's format
# (it is what obsidian-releases mirrors). Regenerated hourly.
DIRECTORY_LIST = f"{DIRECTORY}/assets/community-themes.json"
DIRECTORY_FILE = ROOT / "state" / "directory.json"

CSS_FILES = ["theme.css", "obsidian.css"]
TRACKED_FILES = ["manifest.json", *CSS_FILES]

# Ranking when the same version is found in several places.
# vault: copies found in users' committed Obsidian vaults (import_vaults.py).
# jsdelivr: files cached by cdn.jsdelivr.net from a repository that is now gone.
# "branch" is a commit on a branch or tag other than the default branch:
# the author's own content, but not what Obsidian installed.
SOURCE_RANK = {"vault": 1, "quartz-themes": 2, "jsdelivr": 3, "branch": 4, "commit": 5, "release": 6}

USER_AGENT = "obsidian-theme-archive"
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "GIT_NO_LAZY_FETCH": "1"}

_print_lock = threading.Lock()


def log(*args):
    with _print_lock:
        print(*args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def git(*args, cwd=None, input=None, check=True, timeout=900) -> bytes:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=input,
        capture_output=True,
        env=GIT_ENV,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args[:3])} failed: {res.stderr.decode(errors='replace').strip()}"
        )
    return res.stdout


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    if path.exists() and path.read_text() == text:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def slugify(name: str) -> str:
    # "Rosé Pine" -> "rose-pine", "Olivier’s Theme" -> "oliviers-theme"
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "theme"


def safe_version(v: str) -> str | None:
    v = str(v).strip()
    if not v:
        return None
    v = re.sub(r"[^A-Za-z0-9._+-]", "_", v)
    if v in (".", ".."):
        return None
    return v


def load_excluded() -> set[str]:
    """Theme ids or owner/repo names (lowercase) whose authors asked to be removed."""
    try:
        lines = EXCLUDE_FILE.read_text().splitlines()
    except FileNotFoundError:
        return set()
    return {ln.split("#", 1)[0].strip().lower() for ln in lines} - {""}


def is_excluded(tid: str, theme: dict, excluded: set[str]) -> bool:
    return tid.lower() in excluded or any(r["repo"].lower() in excluded for r in theme["repos"])


def norm_repo(repo: str) -> str:
    repo = repo.strip().strip("/")
    repo = re.sub(r"^https?://github\.com/", "", repo)
    repo = re.sub(r"\.git$", "", repo)
    return repo


def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_json_bytes(data: bytes):
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


class BlobReader:
    """Reads objects from a repository through one `git cat-file --batch`."""

    def __init__(self, repo_dir):
        self.proc = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=repo_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=GIT_ENV,
        )

    def read(self, spec: str) -> bytes | None:
        self.proc.stdin.write(spec.encode() + b"\n")
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().decode().rstrip("\n")
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            return None
        _oid, _type, size = header.split(" ")
        data = self.proc.stdout.read(int(size))
        self.proc.stdout.read(1)
        return data

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()


def root_blobs(repo_dir, revs: list[str], names: list[str]) -> list[dict[str, str | None]]:
    """For each revision, map root-level file names to blob ids.

    Parses the root tree objects directly (trees are present in a blobless
    clone), so no blob is ever fetched just to learn its id.
    """
    if not revs:
        return []
    wanted = {n.encode(): n for n in names}
    reader = BlobReader(repo_dir)
    out = []
    try:
        for rev in revs:
            data = reader.read(f"{rev}^{{tree}}")
            found: dict[str, str | None] = dict.fromkeys(names)
            i = 0
            while data and i < len(data):
                sp = data.index(b" ", i)
                nul = data.index(b"\0", sp)
                mode, name = data[i:sp], data[sp + 1 : nul]
                oid = data[nul + 1 : nul + 21].hex()
                i = nul + 21
                if name in wanted and not mode.startswith(b"4") and mode != b"160000":
                    found[wanted[name]] = oid
            out.append(found)
    finally:
        reader.close()
    return out


def prefetch_blobs(repo_dir, oids) -> None:
    """Fetch many blobs in a single round trip into a blobless clone."""
    oids = sorted(set(o for o in oids if o))
    if not oids:
        return
    # Only ask for what is actually missing.
    out = git(
        "cat-file",
        "--batch-check=%(objectname)",
        "--buffer",
        cwd=repo_dir,
        input=("\n".join(oids) + "\n").encode(),
        check=False,
    )
    missing = [ln.split(" ")[0] for ln in out.decode().splitlines() if ln.endswith(" missing")]
    for i in range(0, len(missing), 2000):
        chunk = missing[i : i + 2000]
        git(
            "-c",
            "fetch.negotiationAlgorithm=noop",
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--filter=blob:none",
            "--stdin",
            "origin",
            cwd=repo_dir,
            input=("\n".join(chunk) + "\n").encode(),
        )


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------


class UnionFind:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def clone_releases(workdir: Path, existing: Path | None) -> Path:
    if existing:
        # Update branches explicitly: bare clones have no fetch refspec.
        git("fetch", "-q", "--update-head-ok", "origin", "+refs/heads/*:refs/heads/*", cwd=existing)
        return existing
    dest = workdir / "obsidian-releases"
    git("clone", "-q", "--bare", "--filter=blob:none", RELEASES_REPO, str(dest))
    return dest


def cmd_registry(args) -> None:
    if not args.no_directory:
        try:
            update_directory()
        except Exception as e:  # noqa: BLE001 - obsidian-releases alone still works
            warn(f"directory: feed not read: {e}")
    with tempfile.TemporaryDirectory(prefix="ota-registry-") as tmp:
        repo = clone_releases(Path(tmp), Path(args.releases_repo) if args.releases_repo else None)
        build_registry(repo)


def warn(msg: str) -> None:
    log(msg)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning::{msg}", flush=True)


def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_directory_feed(xml: bytes) -> list[dict]:
    """Items of the themes feed: {kind, id, version, name, author, date}."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime

    items = []
    for it in ET.fromstring(xml).findall("./channel/item"):
        parts = (it.findtext("guid") or "").split(":", 3)
        if len(parts) < 3 or parts[1] != "theme" or parts[0] not in ("entry", "release"):
            continue
        title = it.findtext("title") or ""
        name, _, author = title.rpartition(" by ")
        if not name:
            name, author = title, ""
        version = parts[3] if len(parts) > 3 else None
        if version and name.endswith(" " + version):
            name = name[: -len(version) - 1]
        try:
            date = iso(int(parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()))
        except (TypeError, ValueError):
            date = None
        items.append({"kind": parts[0], "id": parts[2], "version": version,
                      "name": name.strip(), "author": author.strip(), "date": date})
    return items


def directory_page(theme_id: str) -> dict | None:
    """{repo, images, previews} from a directory theme page, or None if the
    page is gone (the site answers a missing theme with HTTP 200 and a "Theme
    Not Found" page, so the status code alone says nothing).

    The page has a desktop gallery (variant "landscape") and optionally a
    mobile one ("portrait"): `previews` is {"desktop": [ids], "mobile": [ids]}
    in the author's order, each served re-encoded as WebP from
    /api/images/<id>. `images` is all of them, cover first."""
    try:
        html = http_get(f"{DIRECTORY}/themes/{urllib.parse.quote(theme_id)}").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    m = re.search(r'repoUrl\\?":\\?"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?\\?"', html)
    if not m:
        return None
    previews: dict[str, list[int]] = {}
    for g in re.finditer(r'imageIds\\?":\[([0-9,\s]*)\][^{}]*?variant\\?":\\?"(landscape|portrait)', html):
        kind = "desktop" if g.group(2) == "landscape" else "mobile"
        ids = [int(x) for x in g.group(1).split(",") if x.strip()]
        if ids and kind not in previews:
            previews[kind] = ids
    images = previews.get("desktop", []) + previews.get("mobile", [])
    return {"repo": m.group(1), "images": images, "previews": previews}


def update_directory_list(state: dict) -> None:
    """Read the directory's canonical theme list into state["list"]: every
    repo it has listed since we started reading it, {repo, name, author,
    modes, screenshot, legacy?, first_listed, delisted?}. Unlike
    obsidian-releases it has no history, so this is where the listing
    history continues. state["list_ok"] says whether this run read it; if
    not, build_registry falls back to obsidian-releases for what's listed.
    """
    try:
        data = json.loads(http_get(DIRECTORY_LIST))
        if not isinstance(data, list) or len(data) < 100:
            raise ValueError(f"unexpected content ({type(data).__name__}, {len(data)} entries)")
    except Exception as e:  # noqa: BLE001
        warn(f"directory: {DIRECTORY_LIST} not read, using obsidian-releases for the current list: {e}")
        state["list_ok"] = False
        return
    listing = state.setdefault("list", {})
    seen = set()
    now = now_iso()
    for e in data:
        if not isinstance(e, dict) or not e.get("repo") or not e.get("name"):
            continue
        repo = norm_repo(str(e["repo"]))
        key = repo.lower()
        seen.add(key)
        d = listing.setdefault(key, {"first_listed": now})
        d.update({
            "repo": repo,
            "name": str(e["name"]).strip(),
            "author": str(e.get("author") or ""),
            "modes": e["modes"] if isinstance(e.get("modes"), list) else [],
            "screenshot": str(e.get("screenshot") or "").strip().lstrip("/"),
        })
        if e.get("legacy"):
            d["legacy"] = True
        else:
            d.pop("legacy", None)
        if d.pop("delisted", None):
            log(f"directory: {d['name']} ({repo}) is listed again")
    for key, d in listing.items():
        if key not in seen and not d.get("delisted"):
            d["delisted"] = now
            log(f"directory: {d['name']} ({d['repo']}) was delisted")
    state["list"] = dict(sorted(listing.items()))
    state["list_ok"] = True


def update_directory() -> None:
    """Record themes the community directory lists that obsidian-releases
    doesn't (yet). Its mirror lags by a couple of hours, and it will be
    retired; build_registry merges these entries in.

    state/directory.json: {"feed": {"newest": date}, "ids": {directory id:
    repo} for the ids in the current feed}, "themes": {repo key: {repo, id,
    name, author, first_listed, images, gone?}}}. "ids" means each page is fetched
    once, not every hour.
    """
    state = read_json(DIRECTORY_FILE, {})
    state.setdefault("feed", {})
    ids = state.setdefault("ids", {})
    state.setdefault("themes", {})
    update_directory_list(state)
    items = parse_directory_feed(http_get(DIRECTORY_FEED))
    dates = [i["date"] for i in items if i["date"]]
    newest = state["feed"].get("newest")
    # Ids with feed items since the last run: fetch refreshes their previews.
    recent = {i["id"] for i in items if not newest or (i["date"] or "") > newest}
    state["recent"] = sorted(set(state.get("recent", [])) | recent)
    if newest and dates and min(dates) > newest:
        warn(f"directory: the feed now starts at {min(dates)}, after the last item seen ({newest});"
             " themes listed in between may have been missed")
    registry = read_json(REGISTRY_FILE, {"themes": {}})
    listed_repos = {
        r["repo"].lower() for t in registry["themes"].values() for r in t["repos"] if r.get("source") != "directory"
    } | {k for k, d in state.get("list", {}).items() if not d.get("delisted")}

    # Oldest first, so first_listed is the entry's own date where possible.
    for item in sorted(items, key=lambda i: i["date"] or ""):
        if item["id"] in ids:
            continue
        page = directory_page(item["id"])
        if not page:
            log(f"directory: no repository found for theme {item['id']} (retried next run)")
            continue
        repo = ids[item["id"]] = page["repo"]
        key = repo.lower()
        if key in listed_repos or key in state["themes"]:
            continue
        state["themes"][key] = {
            "repo": repo,
            "id": item["id"],
            "name": item["name"],
            "author": item["author"],
            "first_listed": item["date"],
            "images": page["images"],
        }
        log(f"directory: new theme {item['name']} ({repo})")

    # Themes only the directory knows: notice when they disappear again, and
    # keep their screenshots current.
    for key, t in state["themes"].items():
        if key in listed_repos or t.get("gone"):
            continue
        page = directory_page(t["id"])
        if page is None:
            t["gone"] = now_iso()
            log(f"directory: {t['name']} ({t['repo']}) is no longer listed")
        else:
            t["images"] = page["images"]
    if dates:
        state["feed"]["newest"] = max([*dates, newest or ""])
    in_feed = {i["id"] for i in items}
    state["ids"] = {k: v for k, v in sorted(ids.items()) if k in in_feed}
    state["themes"] = dict(sorted(state["themes"].items()))
    write_json(DIRECTORY_FILE, state)


def build_registry(repo: Path) -> None:
    files = [*LIST_FILES, REMOVED_FILE]
    commits = []
    for line in git(
        "log", "--reverse", "--format=%H %ct", "HEAD", "--", *files, cwd=repo
    ).decode().splitlines():
        h, ts = line.split()
        commits.append((h, int(ts)))
    log(f"registry: {len(commits)} commits touch the theme lists")

    trees = root_blobs(repo, [h for h, _ in commits], files)
    oids = [t[f] for t in trees for f in files]
    prefetch_blobs(repo, oids)

    reader = BlobReader(repo)
    cache: dict[str, object] = {}

    def load(oid):
        if oid not in cache:
            data = reader.read(oid)
            cache[oid] = parse_json_bytes(data) if data is not None else None
        return cache[oid]

    uf = UnionFind()
    entries: dict[str, dict] = {}  # repo key -> aggregated entry info
    names_seen: dict[str, str] = {}  # name key -> display name
    removed: dict[str, dict] = {}  # name key -> removal info
    last_commit_ts = 0
    head_repos: set[str] = set()
    listed_at: dict[str, set[int]] = {}  # repo key -> list revisions it appears in
    name_repos: dict[str, list[str]] = {}  # name key -> repo keys, first seen first

    for idx, (h, ts) in enumerate(commits):
        last_commit_ts = ts
        listed_now: set[str] = set()
        for f in files:
            oid = oids[idx * len(files) + files.index(f)]
            if not oid:
                continue
            data = load(oid)
            if not isinstance(data, list):
                continue
            for e in data:
                if not isinstance(e, dict) or not e.get("name"):
                    continue
                name = str(e["name"]).strip()
                nkey = "n:" + name.lower()
                if f == REMOVED_FILE:
                    # Keep the date the entry first appeared, so later edits
                    # to the removed list don't rewrite every entry.
                    prev = removed.get(nkey, {})
                    removed[nkey] = {
                        "reason": e.get("reason"),
                        "issue": e.get("issue"),
                        "date": prev.get("date", iso(ts)),
                    }
                    names_seen.setdefault(nkey, name)
                    continue
                if not e.get("repo"):
                    continue
                repo_name = norm_repo(str(e["repo"]))
                if "/" not in repo_name and e.get("author"):
                    # The 2020 list format kept the owner in `author`.
                    repo_name = f"{str(e['author']).strip().lstrip('@')}/{repo_name}"
                rkey = "r:" + repo_name.lower()
                uf.find(rkey)
                # Co-listing only counts within one file: the old and new list
                # files overlapped in 2020-2022 with differently spelled repos.
                listed_at.setdefault(rkey, set()).add((idx, f))
                if rkey not in name_repos.setdefault(nkey, []):
                    name_repos[nkey].append(rkey)
                names_seen[nkey] = name
                info = entries.setdefault(
                    rkey,
                    {
                        "repo": repo_name,
                        "names": [],
                        "authors": [],
                        "branches": [],
                        "first_listed": iso(ts),
                        "last_listed": iso(ts),
                        "modes": [],
                    },
                )
                info["repo"] = repo_name  # keep latest spelling
                info["last_listed"] = iso(ts)
                if name not in info["names"]:
                    info["names"].append(name)
                info["name"] = name  # the name on the latest list it is on
                author = e.get("author")
                if author and author not in info["authors"]:
                    info["authors"].append(author)
                branch = e.get("branch")
                if branch and branch not in info["branches"]:
                    info["branches"].append(branch)
                if isinstance(e.get("modes"), list):
                    info["modes"] = e["modes"]
                shot = str(e.get("screenshot") or "").strip().lstrip("/")
                if shot:
                    info["screenshot"] = shot
                listed_now.add(rkey)
        if listed_now:
            head_repos = listed_now
    reader.close()

    # The community directory's canonical list says what's listed now, when
    # this run could read it (obsidian-releases' last revision otherwise).
    # Its entries also carry the listing on past obsidian-releases.
    dstate = read_json(DIRECTORY_FILE, {})
    unlisted: dict[str, dict] = {}
    now_idx = (len(commits), "directory")
    if dstate.get("list_ok") and dstate.get("list"):
        head_repos = set()
        feed_seen = {k: d.get("first_listed") for k, d in dstate.get("themes", {}).items()}
        for key, d in dstate["list"].items():
            rkey = "r:" + key
            # The feed often sees a theme before the hourly list does.
            if feed_seen.get(key) and feed_seen[key] < d["first_listed"]:
                d = {**d, "first_listed": feed_seen[key]}
            nkey = "n:" + d["name"].lower()
            info = entries.get(rkey)
            if info is None:
                uf.find(rkey)
                info = entries[rkey] = {
                    "repo": d["repo"], "names": [], "authors": [], "branches": [],
                    "first_listed": d["first_listed"], "last_listed": d["first_listed"],
                    "modes": [], "source": "directory",
                }
                listed_at[rkey] = set()
            info["repo"] = d["repo"]
            if d["name"] not in info["names"]:
                info["names"].append(d["name"])
            info["name"] = d["name"]
            if d.get("author") and d["author"] not in info["authors"]:
                info["authors"].append(d["author"])
            info["first_listed"] = min(info["first_listed"], d["first_listed"])
            if rkey not in name_repos.setdefault(nkey, []):
                name_repos[nkey].append(rkey)
            names_seen[nkey] = d["name"]
            if d.get("delisted"):
                info["last_listed"] = max(info.get("last_listed") or "", d["delisted"])
                if not listed_at[rkey]:
                    listed_at[rkey] = {(len(commits), "directory-delisted:" + key)}
                continue
            info["modes"] = d.get("modes") or info.get("modes", [])
            if d.get("screenshot"):
                info["screenshot"] = d["screenshot"]
            head_repos.add(rkey)
    for rkey in head_repos:
        listed_at.setdefault(rkey, set()).add(now_idx)

    # Themes in the directory's feed but not (yet) on its list, which is
    # regenerated hourly. They count as listed alongside everything listed,
    # so a same-named listed theme is never merged with them.
    directory = dstate.get("themes", {})
    for key, d in directory.items():
        rkey = "r:" + key
        if rkey in entries:
            continue  # obsidian-releases has it; that history is richer
        uf.find(rkey)
        listed_at[rkey] = {now_idx} if not d.get("gone") else {(len(commits), "directory-gone:" + key)}
        nkey = "n:" + d["name"].lower()
        if rkey not in name_repos.setdefault(nkey, []):
            name_repos[nkey].append(rkey)
        names_seen.setdefault(nkey, d["name"])
        info = {
            "repo": d["repo"],
            "names": [d["name"]],
            "authors": [d["author"]] if d.get("author") else [],
            "branches": [],
            "first_listed": d["first_listed"] or now_iso(),
            "last_listed": d.get("gone") or d["first_listed"] or now_iso(),
            "modes": [],
            "source": "directory",
        }
        if d.get("images"):
            info["directory_images"] = d["images"]
        entries[rkey] = info
        if not d.get("gone"):
            head_repos.add(rkey)

    # Repos that share a name are the same theme (a rename, transfer or
    # account rename) only if they were never listed at the same time.
    # Two concurrently listed repos are distinct themes, even when one later
    # took over the other's old name.
    group_listed = {rkey: set(v) for rkey, v in listed_at.items()}
    for nkey, rkeys in name_repos.items():
        for a, b in zip(rkeys, rkeys[1:]):
            ra, rb = uf.find(a), uf.find(b)
            if ra == rb or group_listed[ra] & group_listed[rb]:
                continue
            uf.union(ra, rb)
            group_listed[ra] |= group_listed.pop(rb)

    # Themes submitted to the directory that never became installable (a
    # failed release scan, no matching release, or withdrawn before listing).
    # Never listed, so never merged with a listed theme by name.
    for key, d in dstate.get("submitted", {}).items():
        rkey = "r:" + key
        if rkey in entries:
            continue
        uf.find(rkey)
        listed_at[rkey] = {(len(commits), "submitted:" + key)}
        entries[rkey] = {
            "repo": d["repo"], "names": [d["name"]],
            "authors": [d["author"]] if d.get("author") else [], "branches": [],
            "first_listed": d["submitted"], "last_listed": d["submitted"],
            "modes": d.get("modes") or [], "source": "directory-submitted",
            **({"screenshot": d["screenshot"]} if d.get("screenshot") else {}),
        }
        unlisted[rkey] = d

    # A repo that GitHub redirects to another listed repo was renamed or
    # transferred: the same theme, even when both its name and repo changed.
    by_repo = {info["repo"].lower(): rkey for rkey, info in entries.items()}
    stale = [info["repo"] for rkey, info in entries.items() if rkey not in head_repos]
    for old, new in update_redirects(stale).items():
        a, b = by_repo.get(new.lower()), by_repo.get(old.lower())
        if a and b and a != b:
            uf.union(a, b)

    # Group repos into themes; attach each name to the repo that held it last.
    groups: dict[str, dict] = {}
    for rkey, info in entries.items():
        root = uf.find(rkey)
        g = groups.setdefault(root, {"repos": [], "names": []})
        g["repos"].append(info)
    for nkey, rkeys in name_repos.items():
        holder = max(rkeys, key=lambda k: max(i for i, _ in listed_at[k]))
        groups[uf.find(holder)]["names"].append(nkey)

    old = read_json(REGISTRY_FILE, {"themes": {}}).get("themes", {})
    old_by_key: dict[str, str] = {}
    for tid, t in old.items():
        for r in t.get("repos", []):
            old_by_key["r:" + r["repo"].lower()] = tid
        for n in t.get("names", []):
            old_by_key.setdefault("n:" + n.lower(), tid)

    themes: dict[str, dict] = {}
    pending = []
    themes_unlisted: list[dict] = []
    for root, g in groups.items():
        repos = sorted(g["repos"], key=lambda r: r["first_listed"])
        names: list[str] = []
        for r in repos:
            for n in r["names"]:
                if n not in names:
                    names.append(n)
        for nkey in g["names"]:
            if names_seen[nkey] not in names:
                names.append(names_seen[nkey])
        if not repos:
            # Only known from the removed list; nothing to fetch, but keep
            # a record if the removal issue points at a repo.
            continue
        latest = max(repos, key=lambda r: r["last_listed"])
        rem = None
        for n in names:
            if "n:" + n.lower() in removed:
                rem = removed["n:" + n.lower()]
        theme = {
            "name": latest.get("name") or latest["names"][-1],
            "names": names,
            "repos": repos,
            "listed": any("r:" + r["repo"].lower() in head_repos for r in repos),
            "first_listed": repos[0]["first_listed"],
            "last_listed": latest["last_listed"],
        }
        for r in repos:
            r.pop("name", None)  # only needed to pick the theme's name
        if rem and not theme["listed"]:
            theme["removed"] = rem
        if all("r:" + r["repo"].lower() in unlisted for r in repos):
            d = unlisted["r:" + repos[-1]["repo"].lower()]
            for r in repos:
                r.pop("first_listed", None)
                r.pop("last_listed", None)
            theme.pop("first_listed", None)
            theme.pop("last_listed", None)
            theme.pop("removed", None)
            theme["unlisted"] = {
                "submitted": d["submitted"],
                "directory_status": d["directory_status"],
                "why": d["why_unlisted"],
            }
            themes_unlisted.append(theme)
            continue
        # `last_listed` is only meaningful once something is delisted; for
        # listed entries it would change with every obsidian-releases commit.
        for r in repos:
            if "r:" + r["repo"].lower() in head_repos:
                r.pop("last_listed", None)
        if theme["listed"]:
            del theme["last_listed"]
        tid = None
        # Newest repo first: when themes merge, the current one keeps its id.
        for r in reversed(repos):
            tid = old_by_key.get("r:" + r["repo"].lower())
            if tid:
                break
        if not tid:
            for n in names:
                tid = old_by_key.get("n:" + n.lower())
                if tid:
                    break
        if tid and tid not in themes:
            themes[tid] = theme
        else:
            pending.append(theme)

    # Unlisted themes keep their id by repository only (never by name, which a
    # listed theme may share); the rest get ids after the listed ones.
    for theme in themes_unlisted:
        tid = next((old_by_key[k] for r in theme["repos"] if (k := "r:" + r["repo"].lower()) in old_by_key), None)
        if tid and tid not in themes:
            themes[tid] = theme
        else:
            pending.append(theme)

    # Assign ids to new themes: slug of the newest name, disambiguated by owner.
    for theme in sorted(pending, key=lambda t: t.get("first_listed") or t["unlisted"]["submitted"]):
        base = slugify(theme["name"])
        tid = base
        if tid in themes:
            owner = theme["repos"][-1]["repo"].split("/")[0].lower()
            tid = f"{base}-{slugify(owner)}"
            n = 2
            while tid in themes:
                tid = f"{base}-{slugify(owner)}-{n}"
                n += 1
        themes[tid] = theme

    # Removed-list entries without any listed repo.
    orphan_removed = {
        names_seen[k]: v
        for k, v in removed.items()
        if not any(names_seen[k] in t["names"] for t in themes.values())
    }

    registry = {
        "source": "https://github.com/obsidianmd/obsidian-releases",
        "directory": DIRECTORY_FEED,
        "generated_from_commit": commits[-1][0] if commits else None,
        "generated_from_date": iso(last_commit_ts) if commits else None,
        "themes": dict(sorted(themes.items())),
        "removed_without_repo": dict(sorted(orphan_removed.items())),
    }
    write_json(REGISTRY_FILE, registry)
    listed = sum(1 for t in themes.values() if t["listed"])
    log(f"registry: {len(themes)} themes ({listed} currently listed)")
    move_merged_themes(old, themes)


def update_redirects(repos: list[str]) -> dict[str, str]:
    """{old repo: current owner/name} for the given repos that GitHub now
    redirects elsewhere. Lookups are cached in state/redirects.json and
    repeated every REDIRECTS_RECHECK_DAYS; without a token only the cache is
    used, since GitHub's GraphQL API needs one."""
    cache: dict[str, dict] = read_json(REDIRECTS_FILE, {})
    today = datetime.now(timezone.utc).date()
    def due(repo):
        c = cache.get(repo.lower())
        return not c or (today - date.fromisoformat(c["checked"])).days >= REDIRECTS_RECHECK_DAYS
    todo = sorted({r for r in repos if due(r)}, key=str.lower)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if todo and not token:
        log(f"redirects: {len(todo)} repos not checked (set GITHUB_TOKEN)")
        todo = []
    for i in range(0, len(todo), 50):
        chunk = todo[i:i + 50]
        fields = " ".join(
            f"r{j}: repository(owner: {json.dumps(r.split('/')[0])}, name: {json.dumps(r.split('/')[1])}) {{ nameWithOwner }}"
            for j, r in enumerate(chunk)
        )
        req = urllib.request.Request(
            "https://api.github.com/graphql",
            data=json.dumps({"query": "{" + fields + "}"}).encode(),
            headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read())
        except Exception as e:  # noqa: BLE001 - the cache still answers
            warn(f"redirects: lookup failed: {e}")
            break
        data = body.get("data")
        if data is None:
            warn(f"redirects: lookup failed: {str(body.get('errors'))[:300]}")
            break
        for j, r in enumerate(chunk):
            found = data.get(f"r{j}")
            to = found["nameWithOwner"] if found else None  # null: repo is gone
            cache[r.lower()] = {"to": to if to and to.lower() != r.lower() else None, "checked": today.isoformat()}
    if todo:
        write_json(REDIRECTS_FILE, dict(sorted(cache.items())))
    return {k: v["to"] for k, v in cache.items() if v.get("to")}


def move_merged_themes(old: dict, themes: dict) -> None:
    """Move the archived versions of themes that were merged into another
    (their id is gone and all their repos now belong to one theme) to that
    theme. Uses `git mv --sparse`, so it works in CI's sparse checkout too.
    Where both have a version, the copy the archive ranks higher stays."""
    by_repo = {r["repo"].lower(): tid for tid, t in themes.items() for r in t["repos"]}
    for old_tid, t in sorted(old.items()):
        if old_tid in themes or not (THEMES_DIR / old_tid).exists():
            continue
        targets = {by_repo.get(r["repo"].lower()) for r in t.get("repos", [])}
        if len(targets) != 1 or None in targets:
            continue
        new_tid = targets.pop()
        tracked = git("ls-files", "-z", f"themes/{old_tid}", cwd=ROOT).decode().split("\0")
        versions = sorted({p.split("/")[2] for p in tracked if p.count("/") == 3 and p.endswith("/archive.json")})
        moved = dropped = 0
        for version in versions:
            src, dst = THEMES_DIR / old_tid / version, THEMES_DIR / new_tid / version
            mine = read_json(src / "archive.json", {})
            theirs = read_json(dst / "archive.json", None)
            if theirs is not None:
                if not Archive().should_write(theirs, mine.get("source", {}), {}) or mine.get("files") == theirs.get("files"):
                    git("rm", "-rq", "--sparse", f"themes/{old_tid}/{version}", cwd=ROOT)
                    dropped += 1
                    continue
                git("rm", "-rq", "--sparse", f"themes/{new_tid}/{version}", cwd=ROOT)
            dst.parent.mkdir(parents=True, exist_ok=True)
            git("mv", "--sparse", f"themes/{old_tid}/{version}", f"themes/{new_tid}/{version}", cwd=ROOT)
            mine["theme"] = new_tid
            write_json(dst / "archive.json", mine)
            moved += 1
        # Its screenshot and previews belong to the old listing; the current
        # theme has its own (the repo is the same).
        if git("ls-files", f"themes/{old_tid}", cwd=ROOT).strip():
            git("rm", "-rq", "--sparse", f"themes/{old_tid}", cwd=ROOT)
        shutil.rmtree(THEMES_DIR / old_tid, ignore_errors=True)
        dstate = read_json(DIRECTORY_FILE, None)
        if dstate and dstate.get("pages", {}).pop(old_tid, None):
            write_json(DIRECTORY_FILE, dstate)
        log(f"registry: merged {old_tid} into {new_tid} ({moved} versions moved, {dropped} already there)")


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------


class GitHub:
    def __init__(self):
        self.token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self.lock = threading.Lock()
        self.exhausted_until = 0.0

    def _request(self, url, accept="application/vnd.github+json", api=True):
        headers = {"User-Agent": USER_AGENT, "Accept": accept}
        if api and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    return resp.status, resp.headers, resp.read()
            except urllib.error.HTTPError as e:
                if e.code in (403, 429) and api:
                    reset = e.headers.get("x-ratelimit-reset")
                    remaining = e.headers.get("x-ratelimit-remaining")
                    if remaining == "0" and reset:
                        with self.lock:
                            self.exhausted_until = float(reset)
                        raise RateLimited(float(reset)) from e
                    retry = int(e.headers.get("retry-after") or 30)
                    time.sleep(min(retry, 120))
                    continue
                if e.code >= 500:
                    time.sleep(2**attempt)
                    continue
                return e.code, e.headers, b""
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(2**attempt)
        raise RuntimeError(f"request failed repeatedly: {url}")

    def releases(self, repo: str) -> list[dict] | None:
        if time.time() < self.exhausted_until:
            raise RateLimited(self.exhausted_until)
        out = []
        url = f"https://api.github.com/repos/{repo}/releases?per_page=100"
        while url:
            status, headers, body = self._request(url)
            if status == 404:
                return None
            if status != 200:
                raise RuntimeError(f"releases {repo}: HTTP {status}")
            out.extend(json.loads(body))
            url = None
            for part in (headers.get("link") or "").split(","):
                m = re.search(r'<([^>]+)>;\s*rel="next"', part)
                if m:
                    url = m.group(1)
        return out

    def download(self, url: str) -> bytes | None:
        status, _h, body = self._request(url, accept="application/octet-stream", api=False)
        return body if status == 200 else None


class RateLimited(Exception):
    def __init__(self, reset):
        super().__init__(f"GitHub API rate limit exhausted until {iso(int(reset))}")
        self.reset = reset


class Archive:
    """Writes versions to themes/<id>/<version>/, respecting source ranking."""

    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.lock = threading.Lock()
        self.added: list[str] = []
        self.updated: list[str] = []
        self.removed: list[str] = []
        self.screenshots_added: list[str] = []
        self.screenshots_updated: list[str] = []
        self.previews_updated: list[str] = []
        # Things a maintainer should know about, for the run summary.
        self.events: dict[str, list[str]] = {
            "error": [],
            "newly_unavailable": [],
            "deferred": [],
            "oversized": [],
        }

    def event(self, kind: str, text: str) -> None:
        with self.lock:
            self.events[kind].append(text)

    def existing(self, tid: str, version: str) -> dict | None:
        return read_json(THEMES_DIR / tid / version / "archive.json", None)

    def known_hashes(self, tid: str) -> set[str]:
        hashes = set()
        d = THEMES_DIR / tid
        if not d.exists():
            return hashes
        for meta in d.glob("*/archive.json"):
            m = read_json(meta, {})
            hashes.update(m.get("files", {}).values())
        return hashes

    def should_write(self, current: dict | None, source: dict, files: dict[str, bytes]) -> bool:
        if current is None:
            return True
        cur_src = current.get("source", {})
        cur_rank = SOURCE_RANK.get(cur_src.get("type"), 0)
        new_rank = SOURCE_RANK[source["type"]]
        new_hashes = {k: sha256(v) for k, v in files.items()}
        if current.get("files") == new_hashes:
            return False
        if new_rank > cur_rank:
            return True
        if new_rank < cur_rank:
            return False
        # Same kind of source: a later commit carrying the same version is
        # the more complete state of that version. Releases are immutable
        # snapshots; keep the first one seen.
        if source["type"] in ("commit", "branch"):
            return source.get("date", "") > cur_src.get("date", "")
        if source["type"] == "vault":
            # The copy shared by more vaults is the more trustworthy one.
            return source.get("copies", 0) > cur_src.get("copies", 0)
        if source["type"] == "release":
            # Releases are immutable, so normally the first one seen stays. But a
            # release tagged with this version beats one that only claimed it
            # through an un-bumped manifest.json.
            version = current.get("version", "")
            return tag_version(source.get("tag", "")) == version != tag_version(cur_src.get("tag", ""))
        return False

    def store(self, tid: str, version: str, source: dict, files: dict[str, bytes], force: bool = False) -> bool:
        skipped = {k: len(v) for k, v in files.items() if len(v) > FILE_MAX_BYTES}
        if skipped:
            files = {k: v for k, v in files.items() if k not in skipped}
        if not any(f in files for f in CSS_FILES):
            for k, size in skipped.items():
                self.event("oversized", f"{tid}/{version}/{k} ({size / 1024**2:.0f} MB) not archived")
            return False
        version_dir = THEMES_DIR / tid / version
        with self.lock:
            current = self.existing(tid, version)
            if force and current and current.get("files") != {k: sha256(v) for k, v in files.items()}:
                pass
            elif not self.should_write(current, source, files):
                return False
            label = f"{tid}/{version}"
            (self.updated if current else self.added).append(label)
            if self.dry_run:
                return True
            for f in (current or {}).get("files", {}):
                if f not in files:
                    # Tracked so CI (sparse checkout) can `git rm` it.
                    self.removed.append(f"themes/{tid}/{version}/{f}")
            if version_dir.exists():
                for f in TRACKED_FILES:
                    (version_dir / f).unlink(missing_ok=True)
            version_dir.mkdir(parents=True, exist_ok=True)
            for name, data in files.items():
                (version_dir / name).write_bytes(data)
            meta = {
                "theme": tid,
                "version": version,
                "source": source,
                "files": {k: sha256(v) for k, v in sorted(files.items())},
                "archived_at": (current or {}).get("archived_at") or now_iso(),
            }
            if skipped:
                meta["skipped_files"] = skipped
            if current:
                meta["updated_at"] = now_iso()
            write_json(version_dir / "archive.json", meta)
        for k, size in skipped.items():
            self.event("oversized", f"{tid}/{version}/{k} ({size / 1024**2:.0f} MB) not archived")
        return True


def image_ext(path: str, data: bytes) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_TYPES:
        return ".jpg" if ext == ".jpeg" else ext
    sniff = [
        (b"\x89PNG", ".png"),
        (b"\xff\xd8\xff", ".jpg"),
        (b"GIF8", ".gif"),
        (b"RIFF", ".webp"),
    ]
    for magic, e in sniff:
        if data.startswith(magic):
            return e
    if b"<svg" in data[:2048]:
        return ".svg"
    return None


def store_screenshot(
    archive: "Archive", tid: str, repo: str, path: str, data: bytes, extra: dict | None = None
) -> bool:
    """Keep only the latest screenshot per theme: themes/<id>/screenshot.<ext>."""
    ext = image_ext(path, data)
    if not ext:
        return False
    theme_dir = THEMES_DIR / tid
    meta_file = theme_dir / "screenshot.json"
    with archive.lock:
        current = read_json(meta_file, None)
        digest = sha256(data)
        if current and current.get("sha256") == digest:
            return False
        (archive.screenshots_updated if current else archive.screenshots_added).append(tid)
        if archive.dry_run:
            return True
        if current and current.get("file") != f"screenshot{ext}":
            old = theme_dir / current["file"]
            old.unlink(missing_ok=True)
            archive.removed.append(f"themes/{tid}/{current['file']}")
        theme_dir.mkdir(parents=True, exist_ok=True)
        (theme_dir / f"screenshot{ext}").write_bytes(data)
        write_json(
            meta_file,
            {
                "file": f"screenshot{ext}",
                "repo": repo,
                "path": path,
                "url": f"https://github.com/{repo}/blob/HEAD/{path}",
                "sha256": digest,
                "archived_at": now_iso(),
                **(extra or {}),
            },
        )
        return True


def archive_screenshot(tid: str, repo: str, path: str, st: dict, gh: "GitHub", archive: "Archive") -> None:
    """Download the screenshot Obsidian's theme browser shows (default branch)."""
    from urllib.parse import quote

    url = f"https://raw.githubusercontent.com/{repo}/HEAD/{quote(path)}"
    data = gh.download(url)
    if data is None:
        st["screenshot"] = {"path": path, "missing": True}
        return
    if len(data) > SCREENSHOT_MAX_BYTES:
        st["screenshot"] = {"path": path, "too_large": len(data)}
        log(f"  {tid}: screenshot {path} is {len(data) >> 20} MB, skipped")
        return
    if store_screenshot(archive, tid, repo, path, data):
        log(f"  {tid}: screenshot updated from {repo}")
    st["screenshot"] = {"path": path, "sha256": sha256(data)}


def archive_directory_screenshot(
    tid: str, repo: str, images: list[int], st: dict, archive: "Archive", full: bool
) -> None:
    """For themes only the community directory lists: its cover image (the
    first one the author uploaded). The others are recorded, not stored; one
    screenshot per theme. Images are only re-downloaded when the cover's id
    changes (the directory gives a new id to a new upload)."""
    path = f"api/images/{images[0]}"
    if not full and st.get("screenshot", {}).get("path") == path:
        return
    url = f"{DIRECTORY}/{path}"
    data = http_get(url)
    if len(data) > SCREENSHOT_MAX_BYTES:
        st["screenshot"] = {"path": path, "too_large": len(data)}
        return
    extra = {
        "url": url,
        "source": "directory",
        "directory_images": [f"{DIRECTORY}/api/images/{i}" for i in images],
    }
    if store_screenshot(archive, tid, repo, path, data, extra):
        log(f"  {tid}: screenshot updated from the community directory")
    st["screenshot"] = {"path": path, "sha256": sha256(data)}


PREVIEW_KINDS = ("desktop", "mobile")
PREVIEWS_FULL_PASS_HOURS = 24


def store_previews(archive: "Archive", tid: str, page_id: str, previews: dict[str, list[int]]) -> bool:
    """Keep the directory's current preview images for a theme in
    themes/<id>/previews/<image id>.webp, listed in previews.json. The
    directory gives each upload a new id, so an unchanged id is an unchanged
    image and only new ids are downloaded. Images no longer on the page are
    removed: like the screenshot, only the latest set is kept."""
    theme_dir = THEMES_DIR / tid
    meta_file = theme_dir / "previews.json"
    current = read_json(meta_file, None) or {}
    have = {e["id"]: e for k in PREVIEW_KINDS for e in current.get(k, [])}
    if not previews:
        return False  # the author removed them all, or the page is odd: keep what we have
    meta = {"page": f"{DIRECTORY}/themes/{page_id}"}
    for kind in PREVIEW_KINDS:
        entries = []
        for image_id in previews.get(kind, []):
            e = have.get(image_id)
            if not e:
                url = f"{DIRECTORY}/api/images/{image_id}"
                data = http_get(url)
                ext = image_ext("", data)
                if not ext or len(data) > SCREENSHOT_MAX_BYTES:
                    continue
                e = {"id": image_id, "file": f"previews/{image_id}{ext}", "url": url,
                     "sha256": sha256(data), "bytes": len(data)}
                if not archive.dry_run:
                    (theme_dir / "previews").mkdir(parents=True, exist_ok=True)
                    (theme_dir / e["file"]).write_bytes(data)
            entries.append(e)
        if entries:
            meta[kind] = entries
    if {k: v for k, v in meta.items() if k != "page"} == {k: v for k, v in current.items() if k in PREVIEW_KINDS} \
            and current.get("page") == meta["page"]:
        return False
    keep = {e["file"] for k in PREVIEW_KINDS for e in meta.get(k, [])}
    with archive.lock:
        for e in have.values():
            if e["file"] not in keep:
                if not archive.dry_run:
                    (theme_dir / e["file"]).unlink(missing_ok=True)
                archive.removed.append(f"themes/{tid}/{e['file']}")
        archive.previews_updated.append(tid)
    if not archive.dry_run:
        write_json(meta_file, meta)
    return True


def directory_api(path: str):
    """GET /api/v1/<path> as JSON; None when the directory doesn't have it."""
    try:
        data = json.loads(http_get(f"{DIRECTORY}/api/v1/{path}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return None if isinstance(data, dict) and data.get("error") else data


def directory_theme_ids() -> list[str]:
    """Every theme the directory currently lists (its list API, 50 a page)."""
    ids, page = [], 1
    while True:
        data = directory_api(f"themes?page={page}&sort=alphabetical")
        if not data:
            break
        ids += [e["id"] for e in data.get("entries", [])]
        if not data.get("has_more"):
            break
        page += 1
    return list(dict.fromkeys(ids))


def directory_theme_repo(dir_id: str) -> str | None:
    """A directory theme's GitHub repo: from its release asset URLs, else
    (themes that predate releases) from its page."""
    data = directory_api(f"themes/{urllib.parse.quote(dir_id)}/versions") or {}
    for v in data.get("versions", []):
        for asset in v.get("assets", {}).values():
            m = re.match(r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/releases/", asset.get("url", ""))
            if m:
                return m.group(1)
    page = directory_page(dir_id)
    return page["repo"] if page else None


def directory_previews(dir_id: str) -> dict[str, list[int]] | None:
    """{"desktop": [image ids], "mobile": [...]} from the theme's detail API."""
    data = directory_api(f"themes/{urllib.parse.quote(dir_id)}")
    if not data:
        return None
    out = {}
    for kind in PREVIEW_KINDS:
        ids = [int(u.rsplit("/", 1)[1]) for u in (data.get("screenshots") or {}).get(kind, [])
               if re.search(r"/api/images/\d+$", u)]
        if ids:
            out[kind] = ids
    return out


def archive_previews(selected: list, archive: "Archive", full: bool, partial: bool, jobs: int = 4) -> None:
    """Directory preview images for the selected themes. Once a day, a full
    pass covers every theme the directory lists; other runs only refresh
    themes with new items in its feed (state/directory.json "recent").

    Directory ids are matched to archive themes by repository, once per id
    ("pages": {theme id: directory id}), since the two ids can differ.
    """
    dstate = read_json(DIRECTORY_FILE, {})
    pages: dict[str, str] = dstate.get("pages", {})
    last = dstate.get("previews_checked")
    due = full or not last or (
        datetime.now(timezone.utc) - datetime.fromisoformat(last.replace("Z", "+00:00"))
    ).total_seconds() > PREVIEWS_FULL_PASS_HOURS * 3600
    themes = dict(selected)
    repo_tid = {r["repo"].lower(): tid for tid, t in selected for r in t["repos"]}
    by_dir = {d: t for t, d in pages.items()}
    feed_ids = dstate.get("ids", {})
    for dir_id, repo in feed_ids.items():
        if repo.lower() in repo_tid:
            by_dir.setdefault(dir_id, repo_tid[repo.lower()])

    if partial:  # --only / --limit: just these themes, under their known or own id
        dir_ids = list(dict.fromkeys(pages.get(t) or t for t in themes))
    else:
        dir_ids = directory_theme_ids() if due else list(dstate.get("recent", []))
    unknown = [d for d in dir_ids if d not in by_dir]

    def resolve(dir_id):
        repo = directory_theme_repo(dir_id)
        return dir_id, repo_tid.get(repo.lower()) if repo else None

    unmatched = []
    with cf.ThreadPoolExecutor(max_workers=jobs) as pool:
        for dir_id, tid in pool.map(resolve, unknown):
            if tid and tid not in pages:
                by_dir[dir_id] = tid
            else:
                unmatched.append(dir_id)
    todo = [(d, by_dir[d]) for d in dir_ids if d in by_dir and by_dir[d] in themes]

    def work(item):
        dir_id, tid = item
        return dir_id, tid, directory_previews(dir_id)

    found = 0
    with cf.ThreadPoolExecutor(max_workers=jobs) as pool:
        for fut in cf.as_completed([pool.submit(work, item) for item in todo]):
            try:
                dir_id, tid, previews = fut.result()
            except Exception as e:  # noqa: BLE001
                archive.event("error", f"directory previews: {str(e)[:300]}")
                continue
            if previews is None:
                continue
            pages[tid] = dir_id
            found += 1
            try:
                if store_previews(archive, tid, dir_id, previews):
                    log(f"  {tid}: previews updated from the community directory")
            except Exception as e:  # noqa: BLE001
                archive.event("error", f"{tid}: previews: {str(e)[:300]}")
    log(f"previews: {found} themes checked" + (f" (full pass of {len(dir_ids)} directory themes)" if due else ""))
    if unmatched and due and not partial:
        log(f"previews: {len(unmatched)} directory themes not matched to the registry: {', '.join(unmatched[:20])}")
    if archive.dry_run:
        return
    dstate = read_json(DIRECTORY_FILE, {})
    dstate["pages"] = dict(sorted(pages.items()))
    dstate["recent"] = []
    if due and not partial:  # a pass over --only themes doesn't count
        dstate["previews_checked"] = now_iso()
    write_json(DIRECTORY_FILE, dstate)


def manifest_version(data: bytes | None) -> str | None:
    if data is None:
        return None
    m = parse_json_bytes(data)
    if isinstance(m, dict) and m.get("version") is not None:
        return safe_version(str(m["version"]))
    return None


def archive_repo_git(
    repo_dir: Path,
    tid: str,
    repo: str,
    branches: list[str],
    archive: Archive,
    revs: list[str] | None = None,
    source_extra: dict | None = None,
    allow=None,
    source_type: str = "commit",
    accept=None,
) -> int:
    """Archive one snapshot per manifest version (plus legacy obsidian.css states).

    `revs` overrides the revisions to walk (default: HEAD plus `branches`),
    `allow(commit, ts, people)` filters commits, where `people` is
    (author name, author email, committer name, committer email); it is used
    when recovering from forks. `source_extra` is merged into each version's
    source. With source_type "branch", commits are walked with --source, each
    version records the ref it was found through, and no legacy snapshots are
    kept (Obsidian only installed the default branch). `accept(version,
    manifest, ref)` filters versions in that mode.
    """
    branch_mode = source_type == "branch"
    if revs is None:
        revs = ["HEAD"]
        for b in branches:
            if git("rev-parse", "--verify", "-q", f"refs/heads/{b}", cwd=repo_dir, check=False).strip():
                revs.append(f"refs/heads/{b}")
    fmt = "%H%x00%ct%x00%an%x00%ae%x00%cn%x00%ce" + ("%x00%S" if branch_mode else "")
    log_out = git(
        "log", f"--format={fmt}", *(["--source"] if branch_mode else []), "--no-renames", *revs,
        "--", *TRACKED_FILES,
        cwd=repo_dir, check=False,
    ).decode("utf-8", "replace")
    commits = []
    ref_of: dict[str, str] = {}
    for line in log_out.splitlines():
        h, ts, *people = line.split("\0")
        if branch_mode:
            ref_of[h] = people.pop()
        if allow is None or allow(h, int(ts), tuple(people)):
            commits.append((h, int(ts)))
    if not commits:
        return 0

    trees = root_blobs(repo_dir, [h for h, _ in commits], TRACKED_FILES)
    per_commit = {h: t for (h, _), t in zip(commits, trees)}

    # Pass 1: manifests -> versions.
    prefetch_blobs(repo_dir, [o["manifest.json"] for o in per_commit.values()])
    reader = BlobReader(repo_dir)
    manifest_cache: dict[str, str | None] = {}
    chosen: dict[str, tuple[str, int]] = {}  # version -> (commit, ts) newest
    # Before manifest.json existed, Obsidian installed whatever was on the
    # default branch. Keep the last state of each day for those periods.
    legacy: dict[str, tuple[str, int]] = {}  # "legacy-YYYYMMDD" -> (commit, ts) newest
    for h, ts in commits:
        o = per_commit[h]
        if not (o["theme.css"] or o["obsidian.css"]):
            continue
        moid = o["manifest.json"]
        if moid:
            if moid not in manifest_cache:
                manifest_cache[moid] = manifest_version(reader.read(moid))
            v = manifest_cache[moid]
            if v and accept and not accept(v, reader.read(moid), ref_of.get(h, "")):
                continue
            if v and (v not in chosen or ts > chosen[v][1]):
                chosen[v] = (h, ts)
        elif not branch_mode:
            day = f"legacy-{datetime.fromtimestamp(ts, timezone.utc):%Y%m%d}"
            if day not in legacy or ts > legacy[day][1]:
                legacy[day] = (h, ts)

    # Pass 2: fetch the CSS for the chosen commits.
    selected = list(chosen.items()) + list(legacy.items())
    prefetch_blobs(
        repo_dir,
        [per_commit[h][f] for _, (h, _) in selected for f in TRACKED_FILES],
    )
    count = 0
    # Branch versions whose CSS is already archived under another version
    # string ("2.2" vs "2.2.0") add nothing.
    known = archive.known_hashes(tid) if branch_mode else set()
    for version, (h, ts) in selected:
        files = {}
        for f in TRACKED_FILES:
            oid = per_commit[h][f]
            if oid:
                data = reader.read(oid)
                if data is not None:
                    files[f] = data
        if branch_mode and not (THEMES_DIR / tid / version).exists():
            if any(sha256(files[f]) in known for f in CSS_FILES if f in files):
                continue
        source = {"type": source_type, "repo": repo, "commit": h, "date": iso(ts), **(source_extra or {})}
        if branch_mode:
            source["ref"] = ref_of[h]
        if archive.store(tid, version, source, files):
            count += 1
    reader.close()
    return count


def archive_repo_branches(
    repo_dir: Path, tid: str, repo: str, branches: list[str], names: list[str], archive: Archive
) -> int:
    """Versions that exist only on other branches or tags (never on the default
    or listed branches): an old major version's branch, history that was later
    rewritten but is still tagged, and the like. Ranked below default-branch
    commits, so they only fill gaps.

    The manifest must name the theme (one of its registered names). A version
    found only on a branch, not a tag, must also be older than the newest
    version from the default branch or a release: newer ones are unreleased
    work in progress (feature and agent branches), older ones a superseded
    release line.
    """
    wanted = {slugify(n) for n in names}
    ceiling = None
    for meta in (THEMES_DIR / tid).glob("*/archive.json"):
        m = read_json(meta, {})
        if m.get("source", {}).get("type") in ("commit", "release") and not m["version"].startswith("legacy-"):
            k = version_key(m["version"])
            if ceiling is None or k > ceiling:
                ceiling = k

    def accept(version: str, manifest: bytes | None, ref: str) -> bool:
        m = parse_json_bytes(manifest) if manifest else None
        if not isinstance(m, dict) or slugify(str(m.get("name", ""))) not in wanted:
            return False
        if ref.startswith("refs/tags/"):
            return True
        return ceiling is not None and version_key(version) < ceiling

    main = ["HEAD", *(f"refs/heads/{b}" for b in branches)]
    main = [r for r in main if git("rev-parse", "--verify", "-q", r, cwd=repo_dir, check=False).strip()]
    main_ids = {git("rev-parse", r, cwd=repo_dir).decode().strip() for r in main}
    out = git("for-each-ref", "--format=%(refname)%00%(objectname)%00%(*objectname)",
              "refs/heads", "refs/tags", cwd=repo_dir).decode("utf-8", "replace")
    others = []
    for line in out.splitlines():
        ref, oid, peeled = line.split("\0")
        if (peeled or oid) not in main_ids:
            others.append(ref)
    if not others:
        return 0
    return archive_repo_git(
        repo_dir, tid, repo, [], archive,
        revs=[*others, "--not", *main], source_type="branch", accept=accept,
    )


def archive_repo_releases(repo_dir: Path, tid: str, repo: str, gh: GitHub, archive: Archive) -> int:
    releases = gh.releases(repo)
    if not releases:
        return 0
    reader = BlobReader(repo_dir)
    count = 0
    candidates = []
    for rel in sorted(releases, key=lambda r: r.get("published_at") or r.get("created_at") or ""):
        if rel.get("draft"):
            continue
        assets = {a["name"]: a for a in rel.get("assets", []) if a.get("name") in TRACKED_FILES}
        if not any(f in assets for f in CSS_FILES):
            continue
        files = {}
        for name, asset in assets.items():
            data = gh.download(asset["browser_download_url"])
            if data is not None:
                files[name] = data
        tag = rel.get("tag_name") or ""
        if "manifest.json" not in files and tag:
            # Obsidian falls back to the manifest in the repository.
            oid = root_blobs(repo_dir, [f"refs/tags/{tag}"], ["manifest.json"])[0]["manifest.json"]
            if oid:
                prefetch_blobs(repo_dir, [oid])
                data = reader.read(oid)
                if data is not None:
                    files["manifest.json"] = data
        version = manifest_version(files.get("manifest.json")) or safe_version(tag)
        if not version:
            continue
        candidates.append((version, tag, rel, files))
    reader.close()

    # Authors sometimes publish several releases without bumping manifest.json,
    # so they'd all claim one version. The release tagged with that version
    # (else the oldest) keeps it; the others are stored under their own tag.
    by_version: dict[str, list] = {}
    for c in candidates:
        by_version.setdefault(c[0], []).append(c)
    for version, group in by_version.items():
        keeper = next((c for c in group if tag_version(c[1]) == version), group[0])
        for c in group:
            _, tag, rel, files = c
            name = version
            source = {
                "type": "release",
                "repo": repo,
                "tag": tag,
                "release": rel.get("html_url"),
                "date": rel.get("published_at") or rel.get("created_at"),
            }
            force = False
            if c is not keeper:
                name = tag_version(tag)
                if not name or name == version or name in by_version:
                    continue
                source["manifest_version"] = version
            else:
                # Correct an earlier run that let another release of this group
                # take the version.
                cur = (archive.existing(tid, version) or {}).get("source", {})
                force = (cur.get("type") == "release" and cur.get("repo", "").lower() == repo.lower()
                         and cur.get("tag") != tag and any(o[1] == cur.get("tag") for o in group))
            if archive.store(tid, name, source, files, force=force):
                count += 1
    return count


def tag_version(tag: str) -> str | None:
    """A release tag as a version ("v1.2.0" -> "1.2.0"), or None if it isn't one."""
    t = re.sub(r"^[vV]\.?(?=\d)", "", tag or "")
    return safe_version(t) if re.fullmatch(r"\d+(\.\d+)+([-+][0-9A-Za-z.-]+)?", t) else None


def refs_hash(ls_remote: bytes) -> str:
    """Hash of a repository's refs, so unchanged repos can be skipped.
    Pull request refs are left out: the archive never reads them, and they
    change whenever someone opens or updates a PR."""
    lines = [ln for ln in ls_remote.splitlines() if b"\trefs/pull/" not in ln]
    return sha256(b"\n".join(sorted(lines)))


def ls_remote_hash(url: str) -> str | None:
    res = subprocess.run(
        ["git", "ls-remote", url], capture_output=True, env=GIT_ENV, timeout=120
    )
    if res.returncode != 0:
        return None
    return refs_hash(res.stdout)


def head_ref(repo_dir, branches: list[str]) -> str:
    """The branch Obsidian installs from: the listed branch if it exists, else HEAD."""
    for b in reversed(branches or []):
        if git("rev-parse", "--verify", "-q", f"refs/heads/{b}", cwd=repo_dir, check=False).strip():
            return f"refs/heads/{b}"
    return "HEAD"


def head_files(repo_dir, branches: list[str]) -> dict | None:
    """What the installed branch holds now: {"manifest_version", "css", "css_sha256"}.

    Stored per repo in state/repos.json as "head", so `index` can name the
    version Obsidian installs (`latest`) without another request, and keeps
    naming it after the repository is gone.
    """
    blobs = root_blobs(repo_dir, [head_ref(repo_dir, branches)], TRACKED_FILES)[0]
    css = next((f for f in CSS_FILES if blobs.get(f)), None)
    wanted = [blobs.get("manifest.json"), blobs.get(css) if css else None]
    prefetch_blobs(repo_dir, wanted)
    reader = BlobReader(repo_dir)
    try:
        manifest = reader.read(blobs["manifest.json"]) if blobs.get("manifest.json") else None
        css_data = reader.read(blobs[css]) if css else None
    finally:
        reader.close()
    out: dict = {}
    version = manifest_version(manifest)
    if version:
        out["manifest_version"] = version
    if css_data is not None:
        out["css"] = css
        out["css_sha256"] = sha256(css_data)
    return out or None


def process_theme(tid: str, theme: dict, state: dict, gh: GitHub, archive: Archive, full: bool) -> dict:
    results = {}
    seen_refs: dict[str, str] = {}
    refreshed: set[str] = set()
    # Newest repo first so redirects resolve to the current name.
    # (currently listed repos have no last_listed and sort first)
    for r in sorted(theme["repos"], key=lambda r: r.get("last_listed", "9999"), reverse=True):
        repo = r["repo"]
        key = repo.lower()
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo):
            continue  # malformed registry entry (e.g. a display name as owner)
        st = dict(state.get(key, {}))
        url = f"https://github.com/{repo}.git"
        try:
            refs = ls_remote_hash(url)
        except subprocess.TimeoutExpired:
            refs = None
        if refs is None:
            if st.get("status") != "unavailable":
                archive.event("newly_unavailable", f"{tid}: {repo}")
            st["status"] = "unavailable"
            st.setdefault("unavailable_since", now_iso())
            results[key] = st
            log(f"  {tid}: {repo} unavailable")
            continue
        st.pop("unavailable_since", None)
        if refs in seen_refs:
            # Same repository under an old name (GitHub redirect).
            st.update(status="ok", refs=refs, alias_of=seen_refs[refs])
            results[key] = st
            continue
        seen_refs[refs] = repo
        st.pop("alias_of", None)
        if not full and st.get("refs") == refs and st.get("status") == "ok":
            results[key] = st
            continue
        with tempfile.TemporaryDirectory(prefix="ota-") as tmp:
            repo_dir = Path(tmp) / "repo.git"
            try:
                git("clone", "-q", "--bare", "--filter=blob:none", url, str(repo_dir), timeout=1800)
                head = head_files(repo_dir, r.get("branches", []))
                n_git = archive_repo_git(repo_dir, tid, repo, r.get("branches", []), archive)
                n_rel = archive_repo_releases(repo_dir, tid, repo, gh, archive)
                # After the releases, which set the newest released version.
                n_git += archive_repo_branches(
                    repo_dir, tid, repo, r.get("branches", []), theme.get("names") or [theme["name"]], archive
                )
            except RateLimited as e:
                log(f"  {tid}: {repo} deferred ({e})")
                archive.event("deferred", f"{tid}: {repo}")
                st["status"] = "pending"
                results[key] = st
                continue
            except Exception as e:  # noqa: BLE001 - keep going with other repos
                log(f"  {tid}: {repo} failed: {e}")
                archive.event("error", f"{tid}: {repo}: {str(e)[:300]}")
                st["status"] = "error"
                st["error"] = str(e)[:500]
                results[key] = st
                continue
        st.pop("error", None)
        st["status"] = "ok"
        st["refs"] = refs
        if head:
            st["head"] = head
        else:
            st.pop("head", None)
        st.pop("archived_at", None)  # the old name for checked_at
        st["checked_at"] = now_iso()
        results[key] = st
        refreshed.add(key)
        if n_git or n_rel:
            log(f"  {tid}: {repo} +{n_git} from git, +{n_rel} from releases")

    # Latest screenshot, from the newest reachable repo that names one.
    for r in sorted(theme["repos"], key=lambda r: r.get("last_listed", "9999"), reverse=True):
        key = r["repo"].lower()
        st = results.get(key)
        if not st or st.get("status") != "ok" or st.get("alias_of"):
            continue
        if not r.get("screenshot"):
            if r.get("directory_images"):
                try:
                    archive_directory_screenshot(tid, r["repo"], r["directory_images"], st, archive, full)
                except Exception as e:  # noqa: BLE001
                    log(f"  {tid}: directory screenshot failed: {e}")
                    archive.event("error", f"{tid}: directory screenshot: {str(e)[:300]}")
                break
            continue
        known = st.get("screenshot", {})
        if full or key in refreshed or known.get("path") != r["screenshot"]:
            try:
                archive_screenshot(tid, r["repo"], r["screenshot"], st, gh, archive)
            except Exception as e:  # noqa: BLE001
                log(f"  {tid}: screenshot failed: {e}")
                archive.event("error", f"{tid}: screenshot: {str(e)[:300]}")
        break
    return results


def cmd_fetch(args) -> None:
    registry = read_json(REGISTRY_FILE, None)
    if not registry:
        sys.exit("registry.json missing; run `archive.py registry` first")
    state = read_json(STATE_FILE, {})
    themes = registry["themes"]
    excluded = load_excluded()
    selected = [(t, v) for t, v in themes.items() if not is_excluded(t, v, excluded)]
    if args.only:
        wanted = set(args.only)
        selected = [(t, v) for t, v in selected if t in wanted or any(r["repo"] in wanted for r in v["repos"])]
    if args.limit:
        selected = selected[: args.limit]

    gh = GitHub()
    archive = Archive(dry_run=args.dry_run)
    state_lock = threading.Lock()
    done = 0
    started = time.time()

    def work(item):
        tid, theme = item
        return process_theme(tid, theme, state, gh, archive, args.full)

    with cf.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(work, item): item[0] for item in selected}
        for fut in cf.as_completed(futures):
            res = fut.result()
            with state_lock:
                state.update(res)
                done += 1
                if done % 25 == 0 or done == len(selected):
                    log(f"[{done}/{len(selected)}] {time.time() - started:.0f}s elapsed")
                    if not args.dry_run:
                        write_json(STATE_FILE, dict(sorted(state.items())))
            if args.max_minutes and time.time() - started > args.max_minutes * 60:
                log("time budget reached; cancelling remaining work")
                for f in futures:
                    f.cancel()
                break

    if not args.dry_run:
        write_json(STATE_FILE, dict(sorted(state.items())))
    if not args.no_previews and not (args.max_minutes and time.time() - started > args.max_minutes * 60):
        try:
            archive_previews(selected, archive, args.full, partial=bool(args.only or args.limit))
        except Exception as e:  # noqa: BLE001 - previews are optional
            archive.event("error", f"directory previews: {str(e)[:300]}")
    summary = {
        "added": sorted(archive.added),
        "updated": sorted(archive.updated),
        "removed_files": sorted(archive.removed),
        "screenshots_added": sorted(archive.screenshots_added),
        "screenshots_updated": sorted(archive.screenshots_updated),
        "previews_updated": sorted(archive.previews_updated),
        "events": {k: sorted(v) for k, v in archive.events.items()},
    }
    write_step_summary(summary, state, len(selected))
    log(
        f"fetch: {len(archive.added)} versions added, {len(archive.updated)} updated; "
        f"{len(archive.screenshots_added)} screenshots added, {len(archive.screenshots_updated)} updated; "
        f"previews updated for {len(archive.previews_updated)} themes"
    )
    if args.summary:
        Path(args.summary).write_text(json.dumps(summary, indent=2) + "\n")


def write_step_summary(summary: dict, state: dict, scanned: int) -> None:
    """Report the run in the GitHub Actions UI (no-op outside Actions)."""
    events = summary["events"]
    in_actions = bool(os.environ.get("GITHUB_ACTIONS"))
    titles = {
        "error": "Failed",
        "newly_unavailable": "Repository newly unreachable",
        "deferred": "Deferred (API rate limit)",
        "oversized": "File over GitHub's size limit",
    }
    if in_actions:
        # Annotations show up on the run page itself.
        for kind in ("error", "oversized", "newly_unavailable"):
            for text in events[kind]:
                level = "error" if kind == "error" else "warning"
                print(f"::{level} title={titles[kind]}::{text}", flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    statuses: dict[str, int] = {}
    for v in state.values():
        statuses[v.get("status", "?")] = statuses.get(v.get("status", "?"), 0) + 1
    shots = len(summary["screenshots_added"]) + len(summary["screenshots_updated"])
    lines = [
        "## Theme archive run",
        "",
        f"Scanned {scanned} themes: **{len(summary['added'])}** new versions, "
        f"**{len(summary['updated'])}** updated, **{shots}** screenshots.",
        "",
        "Repositories: " + ", ".join(f"{n} {k}" for k, n in sorted(statuses.items())) + ".",
        "",
    ]
    for kind, items in events.items():
        if not items:
            continue
        lines += [f"### {titles[kind]} ({len(items)})", ""]
        lines += [f"- {t}" for t in items[:100]]
        if len(items) > 100:
            lines.append(f"- … and {len(items) - 100} more")
        lines.append("")
    if summary["added"]:
        lines += ["<details><summary>New versions</summary>", ""]
        lines += [f"- {v}" for v in summary["added"][:300]]
        lines += ["", "</details>", ""]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------------
# index
# --------------------------------------------------------------------------


def version_key(v: str):
    # legacy-*/quartz-* snapshots predate manifest versions; sort them first.
    group = 0 if re.match(r"(legacy|quartz)-", v) else 1
    parts = re.split(r"[.\-+_]", re.sub(r"^[vV](?=\d)", "", v))
    return [group] + [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts]


def theme_previews(tid: str) -> dict | None:
    """{"desktop": [file, ...], "mobile": [...]} relative to themes/<id>/."""
    meta = read_json(THEMES_DIR / tid / "previews.json", None)
    if not meta:
        return None
    out = {k: [e["file"] for e in meta[k]] for k in PREVIEW_KINDS if meta.get(k)}
    return out or None


def theme_screenshot(tid: str) -> str | None:
    meta = read_json(THEMES_DIR / tid / "screenshot.json", None)
    return meta["file"] if meta else None


def cmd_index(_args=None) -> None:
    registry = read_json(REGISTRY_FILE, {"themes": {}})
    state = read_json(STATE_FILE, {})
    rows = []
    total_versions = 0
    counts = {k: dict.fromkeys(STATUSES, 0) for k in ("themes", "versions")}
    excluded = load_excluded()
    for tid, t in registry["themes"].items():
        if is_excluded(tid, t, excluded):
            continue
        d = THEMES_DIR / tid
        versions = sorted((p.name for p in d.iterdir() if (p / "archive.json").is_file()), key=lambda n: (version_key(n), n)) if d.exists() else []
        total_versions += len(versions)
        repo = t["repos"][-1]["repo"]
        status = theme_status(t)
        counts["themes"][status] += 1
        counts["versions"][status] += len(versions)
        if state.get(repo.lower(), {}).get("status") == "unavailable":
            status += ", repo gone"
        latest = versions[-1] if versions else "—"
        name = t["name"].replace("|", "\\|")
        shot = theme_screenshot(tid)
        preview = f"[view](themes/{tid}/{shot})" if shot else ""
        rows.append(
            f"| [{name}](themes/{tid}) | [{repo}](https://github.com/{repo}) | {len(versions)} | {latest} | {status} | {preview} |"
        )
    lines = [
        "# Archived themes",
        "",
        f"{len(rows)} themes, {total_versions} archived versions. "
        "Browse by look in the [gallery](gallery/README.md). Generated by `scripts/archive.py index`.",
        "",
        "| Theme | Repository | Versions | Latest | Status | Screenshot |",
        "| --- | --- | ---: | --- | --- | --- |",
        *rows,
        "",
    ]
    INDEX_FILE.write_text("\n".join(lines))
    write_gallery(registry)
    for c in counts.values():
        c["total"] = sum(c.values())
    write_api_index(registry, state, counts)
    write_readme_counts(counts)
    write_missing(registry, state, excluded)
    log(f"index: wrote {INDEX_FILE.name}, {API_INDEX_FILE.name}, {GALLERY_DIR.name}/, {MISSING_DOC.name} and the README counts")


def write_missing(registry: dict, state: dict, excluded: set[str]) -> None:
    """MISSING.md: themes with no archived version, and known releases that
    no source has (state/missing-releases.json), for people who might have a
    copy installed. Versions archived since drop out on the next run."""
    known = read_json(MISSING_RELEASES_FILE, {}).get("themes", {})

    def cell(text) -> str:
        return str(text).replace("|", "\\|")

    def archived(tid: str) -> tuple[set[str], set[str]]:
        names, hashes = set(), set()
        for meta in (THEMES_DIR / tid).glob("*/archive.json"):
            names.add(meta.parent.name)
            hashes.update(read_json(meta, {}).get("files", {}).values())
        return names, hashes

    def still_missing(tid: str) -> list[dict]:
        names, hashes = archived(tid)
        out = []
        for r in known.get(tid, {}).get("releases", []):
            v = safe_version(re.sub(r"^[vV]\.?(?=\d)", "", r["version"]))
            css = [f["sha256"] for n, f in r.get("files", {}).items() if n in CSS_FILES and f.get("sha256")]
            if v in names or any(h in hashes for h in css):
                continue
            out.append(r)
        return out

    def status(t: dict, repo: str) -> str:
        if t.get("unlisted"):
            text = "submitted, never listed"
        elif t["listed"]:
            text = "listed"
        else:
            text = f"listed {t['first_listed'][:7]} to {t['last_listed'][:7]}" if t.get("first_listed") else "delisted"
        if state.get(repo.lower(), {}).get("status") == "unavailable":
            text += ", repo gone"
        return text

    def versions_cell(rels: list[dict]) -> str:
        return ", ".join(r["version"] for r in rels) if rels else "unknown"

    empty, partial, release_rows = [], [], []
    for tid, t in sorted(registry["themes"].items(), key=lambda kv: kv[1]["name"].lower()):
        if is_excluded(tid, t, excluded):
            continue
        rels = still_missing(tid)
        has_any = bool(archived(tid)[0])
        repo = t["repos"][-1]["repo"]
        # Nothing to look for: everything known is archived, or the theme never
        # had a version anywhere and its repository is still there to check.
        if not rels and (has_any or state.get(repo.lower(), {}).get("status") != "unavailable"):
            continue
        authors = ", ".join(t["repos"][-1].get("authors") or []) or "—"
        row = f"| {cell(t['name'])} | {cell(authors)} | [{repo}](https://github.com/{repo}) | {status(t, repo)} | {cell(versions_cell(rels))} |"
        (partial if has_any else empty).append(row)
        for r in rels:
            css = next(((n, f["sha256"]) for n, f in r.get("files", {}).items() if n in CSS_FILES and f.get("sha256")), None)
            digest = f"`{css[1][:16]}`" if css else "—"
            release_rows.append(f"| {cell(t['name'])} | {cell(r['version'])} | {r['published'][:10]} | {digest} |")

    header = "| Theme | Author | Repository | Status | Missing versions |\n| --- | --- | --- | --- | --- |"
    lines = [
        "# Missing themes and versions",
        "",
        "These themes and versions once existed, but the archive has no copy of them: the repository",
        "is gone, or the release was deleted. If you have one installed, you can help.",
        "",
        "## How to help",
        "",
        "1. Look in your vault for `.obsidian/themes/<theme name>/`. The folder is named after the theme.",
        "2. Its `manifest.json` says which version you have. Any version is useful, not only the ones listed.",
        f"3. [Open an issue]({ISSUES_URL}) naming the theme, and attach `theme.css` and `manifest.json`",
        "   (zip the folder: GitHub doesn't accept `.css` attachments).",
        "",
        "The last table gives the start of each release's sha256, as GitHub recorded it, so a copy can be",
        "checked: `sha256sum theme.css` (Linux), `shasum -a 256 theme.css` (macOS) or",
        "`Get-FileHash theme.css` (Windows PowerShell). A copy that doesn't match is still worth sending.",
        "",
        f"## Themes with no copy at all ({len(empty)})",
        "",
        header,
        *empty,
        "",
        f"## Archived themes with missing versions ({len(partial)})",
        "",
        header,
        *partial,
        "",
        f"## Missing releases ({len(release_rows)})",
        "",
        "| Theme | Version | Released | theme.css sha256 starts with |",
        "| --- | --- | --- | --- |",
        *release_rows,
        "",
        "Generated by `scripts/archive.py index` from `registry.json` and",
        "[`state/missing-releases.json`](state/missing-releases.json).",
        "",
    ]
    text = "\n".join(lines)
    if not MISSING_DOC.exists() or MISSING_DOC.read_text() != text:
        MISSING_DOC.write_text(text)


STATUSES = ("listed", "delisted", "removed", "unlisted")
README_FILE = ROOT / "README.md"
COUNTS_START = "<!-- counts: generated by `scripts/archive.py index` -->"
COUNTS_END = "<!-- /counts -->"


def write_readme_counts(counts: dict) -> None:
    """Rewrite the table between the counts markers in README.md."""
    labels = {
        "listed": "Listed in Obsidian",
        "delisted": "Delisted",
        "removed": "Removed (with an official reason)",
        "unlisted": "Submitted, never listed",
    }
    rows = [f"| {labels[k]} | {counts['themes'][k]:,} | {counts['versions'][k]:,} |" for k in STATUSES]
    block = "\n".join([
        COUNTS_START,
        "| | Themes | Versions |",
        "| --- | ---: | ---: |",
        *rows,
        f"| **Total** | **{counts['themes']['total']:,}** | **{counts['versions']['total']:,}** |",
        COUNTS_END,
    ])
    text = README_FILE.read_text()
    start, end = text.find(COUNTS_START), text.find(COUNTS_END)
    if start < 0 or end < start:
        warn("index: README.md has no counts markers; counts not written")
        return
    new = text[:start] + block + text[end + len(COUNTS_END):]
    if new != text:
        README_FILE.write_text(new)


def theme_status(t: dict) -> str:
    if t["listed"]:
        return "listed"
    if t.get("unlisted"):
        return "unlisted"  # submitted to the directory, never installable
    return "removed" if t.get("removed") else "delisted"


REMOTE_REF = re.compile(
    rb"""(?:url\(\s*['"]?|@import\s+(?:url\()?\s*['"]?)\s*((?:https?:)?//[a-z0-9.-]+)""",
    re.IGNORECASE,
)


CSS_COMMENT = re.compile(rb"/\*.*?\*/", re.DOTALL)


def remote_hosts(css: bytes) -> list[str]:
    """Hosts a stylesheet loads files from via url(...) or @import.

    Comments are skipped: they often hold example or credit URLs (and Style
    Settings blocks) that are never loaded.
    """
    hosts = set()
    for m in REMOTE_REF.finditer(CSS_COMMENT.sub(b"", css)):
        host = m.group(1).split(b"//", 1)[1].decode("ascii").lower().strip(".")
        if host:
            hosts.add(host)
    return sorted(hosts)


def installed_version(d: Path, repo: str, head: dict | None) -> str | None:
    """The version dir holding what Obsidian installs from `repo` right now.

    Obsidian reads manifest.json on the installed branch, downloads the
    release tagged with exactly that version, and falls back to the branch's
    own files when there is no such release. `head` is that branch as the
    last fetch saw it (state/repos.json).
    """
    if not head:
        return None
    version = head.get("manifest_version")
    metas = [(p.parent.name, read_json(p, {})) for p in d.glob("*/archive.json")]
    same_repo = lambda m: m.get("source", {}).get("repo", "").lower() == repo.lower()
    if version:
        for name, m in metas:
            src = m.get("source", {})
            if src.get("type") == "release" and same_repo(m) and src.get("tag") == version:
                return name
    css, sha = head.get("css"), head.get("css_sha256")
    if sha:
        matches = [(name, m) for name, m in metas if m.get("files", {}).get(css) == sha]
        if matches:
            def rank(item):
                name, m = item
                src = m.get("source", {})
                return (name == version, same_repo(m), src.get("type") == "commit", src.get("date", ""))
            return max(matches, key=rank)[0]
    if version and any(name == version for name, _ in metas):
        return version
    return None


def version_entry(vdir: Path, hosts_cache: dict | None = None) -> dict | None:
    """One version's row in index.json, from its archive.json and manifest.json.

    remote_hosts is computed from the CSS when it's on disk and cached by
    sha256 in hosts_cache; otherwise (CI's sparse checkout) the cache is used.
    """
    meta = read_json(vdir / "archive.json", None)
    if not meta:
        return None
    files = meta.get("files", {})
    css = next((f for f in CSS_FILES if f in files), None)
    if not css:
        return None
    entry: dict = {"version": vdir.name, "css": css, "manifest": "manifest.json" in files}
    if entry["manifest"]:
        try:
            manifest = json.loads((vdir / "manifest.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            manifest = None
        if isinstance(manifest, dict) and isinstance(manifest.get("minAppVersion"), str):
            entry["min_app_version"] = manifest["minAppVersion"]
    if hosts_cache is not None:
        sha = files[css]
        path = vdir / css
        if path.exists():
            hosts = remote_hosts(path.read_bytes())
            if hosts:
                hosts_cache[sha] = hosts
            else:
                hosts_cache.pop(sha, None)
        else:
            hosts = hosts_cache.get(sha)
        if hosts:
            entry["remote_hosts"] = hosts
        hosts_cache.setdefault("__used__", set()).add(sha)
    source = meta.get("source", {})
    if source.get("type"):
        entry["source"] = source["type"]
    if source.get("repo"):
        entry["repo"] = source["repo"]
    if source.get("date"):
        entry["date"] = source["date"]
    return entry


def write_api_index(registry: dict, state: dict, counts: dict | None = None) -> None:
    """index.json: a compact, machine-readable list of every theme and version.

    Consumers (such as the Wayback Themes Obsidian plugin) can't list a
    repository this large through the GitHub API, so this file is the single
    entry point. Files are fetched from themes/<id>/<version>/ by name.
    Bump "schema" on breaking changes.
    """
    excluded = load_excluded()
    hosts_cache = read_json(REMOTE_HOSTS_FILE, {})
    themes = {}
    for tid, t in registry["themes"].items():
        if is_excluded(tid, t, excluded):
            continue
        d = THEMES_DIR / tid
        if not d.exists():
            continue
        versions = []
        for vdir in sorted((p for p in d.iterdir() if (p / "archive.json").is_file()), key=lambda p: (version_key(p.name), p.name)):
            entry = version_entry(vdir, hosts_cache)
            if entry:
                versions.append(entry)
        if not versions:
            continue
        latest_repo = t["repos"][-1]
        repo = latest_repo["repo"]
        authors = latest_repo.get("authors") or []
        latest = installed_version(d, repo, state.get(repo.lower(), {}).get("head"))
        theme = {
            "name": t["name"],
            "names": t["names"] if len(t["names"]) > 1 else None,
            "author": authors[-1] if authors else repo.split("/")[0],
            "repo": repo,
            "repos": [r["repo"] for r in t["repos"]],
            "status": theme_status(t),
            "repo_gone": state.get(repo.lower(), {}).get("status") == "unavailable",
            "modes": latest_repo.get("modes") or [],
            "screenshot": theme_screenshot(tid),
            "previews": theme_previews(tid),
            "unlisted": {k: t["unlisted"][k] for k in ("submitted", "why")} if t.get("unlisted") else None,
            "first_listed": t.get("first_listed"),
            "last_listed": t.get("last_listed"),
            "latest": latest if any(v["version"] == latest for v in versions) else None,
            "versions": versions,
        }
        themes[tid] = {k: v for k, v in theme.items() if v is not None}
    used = hosts_cache.pop("__used__", set())
    hosts_cache = {k: hosts_cache[k] for k in sorted(hosts_cache) if k in used}
    text = json.dumps(hosts_cache, indent=0, sort_keys=True) + "\n"
    if not REMOTE_HOSTS_FILE.exists() or REMOTE_HOSTS_FILE.read_text() != text:
        REMOTE_HOSTS_FILE.write_text(text)
    data = {
        "schema": 1,
        "generated_from_date": registry.get("generated_from_date"),
        **({"counts": counts} if counts else {}),
        "themes": themes,
    }
    text = format_api_index(data)
    if not API_INDEX_FILE.exists() or API_INDEX_FILE.read_text() != text:
        API_INDEX_FILE.write_text(text)


def format_api_index(data: dict) -> str:
    """index.json with one line per theme field and per version, so a commit's
    diff shows only what changed while staying close to compact in size."""

    def dump(value) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def block(items: list[str], indent: str) -> str:
        return ",\n".join(indent + item for item in items)

    def theme(t: dict) -> str:
        fields = []
        for key, value in t.items():
            if key == "versions" and value:
                rows = block([dump(v) for v in value], "   ")
                fields.append(f'{dump(key)}:[\n{rows}\n  ]')
            else:
                fields.append(f"{dump(key)}:{dump(value)}")
        return "{\n" + block(fields, "  ") + "\n }"

    top = []
    for key, value in data.items():
        if key == "themes":
            rows = block([f"{dump(tid)}:{theme(t)}" for tid, t in value.items()], " ")
            top.append(f'{dump(key)}:{{\n{rows}\n}}' if value else f"{dump(key)}:{{}}")
        else:
            top.append(f"{dump(key)}:{dump(value)}")
    return "{\n" + ",\n".join(top) + "\n}\n"


def write_gallery(registry: dict, per_row: int = 3) -> None:
    """gallery/<letter>.md: screenshot grids, one page per first letter."""
    pages: dict[str, list[tuple[str, dict, str]]] = {}
    excluded = load_excluded()
    for tid, t in registry["themes"].items():
        if is_excluded(tid, t, excluded):
            continue
        shot = theme_screenshot(tid)
        if not shot:
            continue
        first = t["name"].strip()[:1].upper()
        key = first if first.isalpha() and first.isascii() else "0-9"
        pages.setdefault(key, []).append((tid, t, shot))

    GALLERY_DIR.mkdir(exist_ok=True)
    keys = sorted(pages, key=lambda k: (k != "0-9", k))
    nav = " · ".join(f"[{k}]({k}.md)" for k in keys)
    wanted = {f"{k}.md" for k in keys} | {"README.md"}
    for old in GALLERY_DIR.glob("*.md"):
        if old.name not in wanted:
            old.unlink()

    total = sum(len(v) for v in pages.values())
    readme = [
        "# Theme gallery",
        "",
        f"The latest screenshot of {total} themes, as shown in Obsidian's theme browser. "
        "Pick a letter, or see [THEMES.md](../THEMES.md) for the full list.",
        "",
        nav,
        "",
    ]
    (GALLERY_DIR / "README.md").write_text("\n".join(readme))

    for k in keys:
        items = sorted(pages[k], key=lambda x: x[1]["name"].lower())
        lines = [f"# Themes: {k}", "", f"[All letters](README.md) · {nav}", "", "<table>"]
        for i in range(0, len(items), per_row):
            lines.append("<tr>")
            for tid, t, shot in items[i : i + per_row]:
                name = html_escape(t["name"])
                status = "" if t["listed"] else " <sub>(no longer listed)</sub>"
                lines.append(
                    f'<td width="33%" valign="top"><a href="../themes/{tid}">'
                    f'<img src="../themes/{tid}/{shot}" alt="{name}" width="100%" loading="lazy"></a>'
                    f'<br><a href="../themes/{tid}"><b>{name}</b></a>{status}</td>'
                )
            lines.append("</tr>")
        lines += ["</table>", ""]
        (GALLERY_DIR / f"{k}.md").write_text("\n".join(lines))


def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# --------------------------------------------------------------------------


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_registry_args(sp):
        sp.add_argument("--releases-repo", help="existing clone of obsidian-releases to reuse")
        sp.add_argument("--no-directory", action="store_true", help="don't read the community directory feed")

    def add_fetch_args(sp):
        sp.add_argument("--jobs", type=int, default=8)
        sp.add_argument("--full", action="store_true", help="re-scan repos even if their refs did not change")
        sp.add_argument("--only", nargs="+", help="theme ids or owner/repo to process")
        sp.add_argument("--limit", type=int)
        sp.add_argument("--dry-run", action="store_true")
        sp.add_argument("--no-previews", action="store_true", help="skip the community directory's preview images")
        sp.add_argument("--max-minutes", type=float, help="stop scheduling new work after this many minutes")
        sp.add_argument("--summary", help="write a JSON summary of changes to this file")

    add_registry_args(sub.add_parser("registry", help="rebuild registry.json"))
    add_fetch_args(sub.add_parser("fetch", help="archive versions from theme repositories"))
    sub.add_parser("index", help="regenerate THEMES.md, index.json and gallery/")
    sp = sub.add_parser("all", help="registry + fetch + index")
    add_registry_args(sp)
    add_fetch_args(sp)

    args = p.parse_args()
    if args.cmd == "registry":
        cmd_registry(args)
    elif args.cmd == "fetch":
        cmd_fetch(args)
    elif args.cmd == "index":
        cmd_index(args)
    elif args.cmd == "all":
        cmd_registry(args)
        cmd_fetch(args)
        cmd_index(args)


if __name__ == "__main__":
    main()
