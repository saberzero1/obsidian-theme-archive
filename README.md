# Obsidian Theme Archive

An archive of every released version of every Obsidian community theme. Themes
disappear when repositories are deleted, renamed or rewritten, or when they are
removed from the community list after Obsidian's requirements change. This
repository keeps a copy.

See [THEMES.md](THEMES.md) for the full list, or browse the
[gallery](gallery/README.md) if you remember what a theme looked like but not
its name.

## Licensing and removal

The themes in `themes/` belong to their authors and are distributed under
each theme's own license. See the repository linked in each version's
`archive.json`. Some themes were published without a license; they're kept
for preservation and reference only, and no rights to them are granted.
The [LICENSE](LICENSE) in this repository covers only the archive tooling
(`scripts/`, the workflow) and the generated index files, not the themes or
screenshots.

If you're a theme author and want your theme removed from this archive,
please open an issue naming the theme. It will be deleted from `themes/` and
listed in [`excluded.txt`](excluded.txt), which keeps future runs from
archiving it again.

## Layout

```
themes/<theme-id>/<version>/
  theme.css        # and/or obsidian.css (pre-0.16 themes), as published
  manifest.json    # when the theme had one at that version
  archive.json     # provenance: source repo, commit or release, sha256 of each file
themes/<theme-id>/screenshot.<ext>   # latest preview image (not versioned)
themes/<theme-id>/screenshot.json    # where it came from
themes/<theme-id>/previews/<id>.webp # the community directory's preview images
themes/<theme-id>/previews.json      # their order, desktop and mobile
gallery/           # screenshot grids, one page per letter (generated)
index.json         # machine-readable list of every theme and version (generated)
registry.json      # every theme ever listed in obsidian-releases, with its names and repos
state/repos.json   # per-repository bookkeeping for incremental runs
state/directory.json  # themes seen in the community directory's feed
```

Files are stored byte-for-byte; `.gitattributes` disables line-ending
conversion so the hashes in `archive.json` stay valid.

### index.json

`index.json` is for tools that browse or install from the archive, such as
the [Wayback Themes](https://github.com/saberzero1/wayback-themes) Obsidian
plugin. The repository is far too large to list through the GitHub API, so
this one file describes everything; individual files are then fetched from
`themes/<id>/<version>/` by name.

```jsonc
{
  "schema": 1,                       // bumped on breaking changes
  "generated_from_date": "…",        // registry date
  "themes": {
    "<theme-id>": {
      "name": "…",
      "names": ["…"],                // every name the theme was listed under, oldest first; only present when it was renamed
      "author": "…",
      "repo": "owner/name",          // latest repository
      "repos": ["…"],                // every repository, oldest first
      "status": "listed",            // listed | delisted | removed | unlisted
      "unlisted": {"submitted": "…", "why": "…"},  // only for unlisted themes (see below)
      "repo_gone": false,
      "modes": ["dark", "light"],
      "screenshot": "screenshot.png",  // in themes/<id>/, if any
      "previews": {                    // the directory's preview images, if any
        "desktop": ["previews/17300.webp", "…"],  // in themes/<id>/, author's order
        "mobile": ["previews/17301.webp"]         // only when the author added some
      },
      "first_listed": "…", "last_listed": "…",
      "versions": [                  // oldest first, same order as THEMES.md
        {
          "version": "1.2.3",
          "css": "theme.css",        // or obsidian.css (pre-0.16)
          "manifest": true,          // whether manifest.json was archived
          "min_app_version": "1.0.0",
          "remote_hosts": ["…"],     // hosts the stylesheet loads files from (fonts, images), outside comments; only present when it does
          "source": "release",       // release | commit | branch | jsdelivr | quartz-themes | vault
          "date": "…"
        }
      ]
    }
  }
}
```

Optional fields are omitted when unknown. Each version's `archive.json` has
the sha256 of its files, for verifying downloads.

### Theme ids

A theme id is the slug of the theme's name, with accents folded and
punctuation dropped (`Rosé Pine` → `rose-pine`). An id never changes once
assigned, even when the theme is renamed, except when two themes turn out
to be one (see redirects below).

Registry entries with the same repository are one theme. Entries with
different repositories but the same name are also treated as one theme (a
transfer or a GitHub account rename), but only if the two repositories were
never listed at the same time. Two concurrently listed repositories are
distinct themes, even if one later takes over the other's old name. If two
themes would get the same slug, the later one gets the owner appended
(`<slug>-<owner>`).

A repository that is no longer listed but that GitHub redirects to another
repository in the registry was renamed or transferred, so it joins that
repository's theme even when the name changed too (`Roam` became
`Obsidian Boom`). The lookups are cached in `state/redirects.json` and
repeated monthly. When this merges two themes, the newer one keeps its id,
the older one's versions move into it (an identical version is kept once),
and the older id is dropped.

### Versions

| Version directory | Meaning |
| --- | --- |
| `1.2.3` | The `version` from `manifest.json`. When several releases carry the same manifest version (the author didn't bump it), the release tagged with that version keeps it, or else the oldest; the others are stored under their tag, and their `archive.json` records the `manifest_version` they claimed. |
| `legacy-YYYYMMDD` | Before the theme had a `manifest.json`, Obsidian installed whatever was on the default branch. These are the last state of each day. |
| `quartz-<hash>` | An unversioned snapshot imported from quartz-themes that matches nothing else in the archive. |
| `jsdelivr-<hash>` | An unversioned file jsDelivr cached from a deleted repository's default branch. |
| `vault-<hash>` | An unversioned pre-0.16 theme file found in a vault, kept only for themes whose repositories are gone. |

When a version appears in more than one place, sources rank like this:

1. **GitHub release assets** (`theme.css`, `manifest.json` attached to the
   release). Modern Obsidian installs these.
2. **Git history**: the last commit on the default branch whose
   `manifest.json` carried that version.
3. **Other branches and tags** (source `branch`, with the `ref`): versions
   that never reached the current default branch, such as an old major
   version's branch after a new one became the default, or tags left over
   from history that was later rewritten. Pre-manifest snapshots aren't taken
   from them, since Obsidian only installed the default branch.
4. **jsDelivr's cache** of a deleted repository.
5. **quartz-themes imports**, used only to fill gaps.
6. **Copies found in public Obsidian vaults**, used only to fill gaps.

Nothing is deleted from the archive when a theme or its repository disappears.

### Screenshots

Each theme's preview image is the `screenshot` file its registry entry names,
taken from the repository's default branch. That's the same image Obsidian's
theme browser shows. Only the latest one is kept, replaced when it changes.
It's re-downloaded only when the repository changes or the registry points to a
different file. Images over 25 MB are skipped.

Themes that only the community directory lists so far have no screenshot path
in the registry. For those, the screenshot is the directory's cover image: the
first one the author uploaded, as the directory serves it (WebP, at most
1600 pixels wide). If there are more, `screenshot.json` lists their URLs in
`directory_images`, but only the cover is stored. Once obsidian-releases
lists the theme, the repository's own screenshot replaces it.

### Previews

The community directory shows up to five desktop and five mobile preview
images per theme, uploaded by the author. They're stored in
`themes/<id>/previews/`, named by the directory's image id, with
`previews.json` listing them in order as `desktop` and `mobile`. They're the
directory's own re-encoded copies (WebP, at most 1600 pixels wide, usually
10–150 KB), much lighter than the original screenshot, which is still kept
as well. `index.json` lists them for tools like Wayback Themes.

Like the screenshot, only the current set is kept. The directory gives every
upload a new id, so only new ids are downloaded, and images the author
removed are deleted. They're read from the directory's API (`/api/v1/themes/<id>`, whose
`screenshots` lists the desktop and mobile images). Every listed theme is
checked once a day; in between, only themes with new items in the feed are.
Directory ids are matched to this archive's themes by repository (from the
API's release asset URLs, or the theme page), since the two can differ
(`ros-pine-moon` there is `rose-pine-moon` here). Previews of themes that
have since left the directory are kept, which for a few lost themes is the
only image left. `--no-previews` skips the step.

## How it works

`scripts/archive.py` uses only the Python standard library and git.

- `registry`: clones [obsidian-releases](https://github.com/obsidianmd/obsidian-releases)
  and reads every revision of `community-themes.json`,
  `community-css-themes.json` and `community-css-themes-removed.json` to list
  every theme that was ever available. What's listed *now* comes from the
  [community directory](https://community.obsidian.md/themes)'s own list
  (see below), with obsidian-releases as the fallback.
- `fetch`: for each theme repository, runs `git ls-remote` and skips the repo
  if its refs are unchanged since the last run. Otherwise it makes a blobless
  clone, fetches only the `manifest.json` and CSS blobs it needs in bulk, and
  downloads release assets through the GitHub API.
- `index`: regenerates `THEMES.md`, `index.json` and `gallery/`.
- `all`: runs all three.

```sh
export GITHUB_TOKEN=$(gh auth token)   # recommended: raises the API limit
python3 scripts/archive.py all
python3 scripts/archive.py fetch --only minimal kepano/flexoki-obsidian
python3 scripts/archive.py fetch --full   # re-scan every repo
```

### Recovering lost themes

`scripts/recover.py` targets themes whose repositories are all gone. It tries
three sources:

- **Software Heritage**, which archives public GitHub repositories. With
  `SWH_TOKEN` set (a free account's API token), it walks the repository's full
  history through the API. Without a token it falls back to Software
  Heritage's vault download, and failing that, to the latest archived state.
- **jsDelivr.** cdn.jsdelivr.net keeps serving files it once cached from a
  GitHub repository, for the default branch and for tags like `@1.0.1`,
  after the repository is deleted. Tagged files are the repository's own
  content, so they rank just below the repository itself.
- **Surviving forks.** When a repository is deleted, GitHub turns its forks
  into ordinary repositories, so candidates are found by name and checked by
  content. Only commits authored or committed by the original owner are used,
  never the fork owner's own changes.

Recovered versions follow the same one-snapshot-per-version rules. Their
`archive.json` source records `recovered_from` (`software-heritage` or
`github-fork`, with the fork's name). Attempts are logged in
`state/recovery.json`; re-runs skip repositories that were already tried
unless you pass `--retry`.

```sh
export GITHUB_TOKEN=$(gh auth token) SWH_TOKEN="$(cat ~/.config/swh/token)"
python3 scripts/recover.py
```

### Submitted but never listed

Some themes were submitted to the community directory but never became
installable, so they never appeared in any theme list. These are archived
too, with status `unlisted` and an `unlisted` record in the registry saying
when they were submitted and why they weren't listed:

- the release scan reported errors: a manifest name that didn't match the
  listing, a missing screenshot or release file, a stylesheet over 5 MB, or
  remote resources,
- no release matched the version in `manifest.json`,
- or the submission was archived before it was ever listed (by its author,
  or automatically when the repository disappeared).

They come from a copy of the directory's database (13 October 2026), which
is kept in `state/directory.json` under `submitted`. Drafts that were never
submitted are not included, and neither are entries banned as unapproved
copies of someone else's theme. Unlisted themes are never merged with a
listed theme that has the same name; one with a clashing id gets the owner
appended.

### Known missing releases

A copy of the community directory's database (13 October 2026) lists every
release it had ingested: version, tag, commit and the sha256 of each release
file. Matching it against the archive found releases the archive lacked:

- Releases the author later deleted, from repositories that still exist.
  GitHub still served most of them, either as the release files themselves
  or as the commit by its hash.
- Releases from repositories that are gone, recovered from Software Heritage
  by commit hash, which finds commits wherever they were archived.

Recovered versions record `found_via` in their `archive.json`, and
`release_digest_verified` when the file matches the digest the directory
recorded. Releases that no source has yet are listed in
[`state/missing-releases.json`](state/missing-releases.json) with their tags,
commits and digests, so a copy found later can be checked against them.

### Copies in public vaults

Many people push their vault, `.obsidian/` included, to GitHub. Quartz sites
often keep it nested, under `content/.obsidian`. Obsidian stores installed
themes there byte-for-byte, so a vault's history can hold versions that exist
nowhere else.

```sh
python3 scripts/import_vaults.py discover   # search GitHub for vaults (slow, resumable)
python3 scripts/import_vaults.py import     # walk their histories and fill gaps
```

`discover` searches theme manifests by name, which works at any folder depth
(code search's `path:` qualifier only matches from the repository root). For
themes whose repositories are gone, it also searches for legacy
`themes/<Name>.css` files. `import` walks each vault's default-branch history.
It accepts a copy only if its manifest names a registered theme and its author
matches that theme (registry authors, repository owners, or the author in an
upstream manifest already archived). It stores only versions that aren't
archived yet, preferring the copy found in the most vaults. Each version's
`archive.json` lists the vaults and commits it came from. Known vaults are
tracked in `state/vaults.json`, along with versions rejected after a manual check
(its `rejected` map), which `import` never stores again.

`scripts/import_quartz_themes.py [path]` is a one-off import of the raw theme
snapshots in the quartz-themes repository's history and theme cache.

### The community directory

The [community directory](https://community.obsidian.md/themes) is now the
canonical source of the theme list. obsidian-releases mirrors it every couple
of hours, and will eventually be retired. `registry` reads from the directory
first:

- **[community-themes.json](https://community.obsidian.md/assets/community-themes.json)**
  is the directory's current theme list, in the same format as
  obsidian-releases' `community-css-themes.json`, regenerated hourly. It
  decides what's listed now, and supplies names, authors, modes and screenshot
  paths. It has no history, so `state/directory.json` keeps every repository it
  has ever listed, with the date it was first seen and the date it was
  delisted; that's where the listing history continues once obsidian-releases
  stops. If the file can't be read, the run warns and uses obsidian-releases'
  latest revision instead.
- **The [themes feed](https://community.obsidian.md/themes/feed.xml)** lists
  new themes and releases from roughly the last two days, and is updated
  sooner than the list. For a theme in neither list, the theme's directory page
  names its GitHub repository, and the theme is added straight away (its repo
  entry has `"source": "directory"`). A theme listed and removed again within
  the hour is still archived. If the feed starts after the newest item the
  previous run saw, the run warns that themes listed in between may have been
  missed, which only happens if the workflow was down for about two days.
- **obsidian-releases' git history** still provides everything before the
  directory: every theme ever listed since 2020, renames, and removals.

`--no-directory` skips the directory entirely.

### Automation

`.github/workflows/archive.yml` runs hourly (and on demand, optionally with
`full`). It checks out only metadata and `archive.json` files (a sparse,
blobless checkout), so it stays fast however large the archive grows. It then
commits whatever is new.

The default `GITHUB_TOKEN` allows 1,000 API requests per hour. That is plenty
for these runs, which only touch repositories that changed. For full re-scans,
add a fine-grained personal access token with public read access as the
`ARCHIVE_TOKEN` secret. Repositories skipped because of the rate limit are
retried on the next run.
