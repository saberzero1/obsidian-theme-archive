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
      "status": "listed",            // listed | delisted | removed
      "repo_gone": false,
      "modes": ["dark", "light"],
      "screenshot": "screenshot.png",  // in themes/<id>/, if any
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
assigned, even when the theme is renamed.

Registry entries with the same repository are one theme. Entries with
different repositories but the same name are also treated as one theme (a
transfer or a GitHub account rename), but only if the two repositories were
never listed at the same time. Two concurrently listed repositories are
distinct themes, even if one later takes over the other's old name. If two
themes would get the same slug, the later one gets the owner appended
(`<slug>-<owner>`).

### Versions

| Version directory | Meaning |
| --- | --- |
| `1.2.3` | The `version` from `manifest.json`. |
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

## How it works

`scripts/archive.py` uses only the Python standard library and git.

- `registry`: clones [obsidian-releases](https://github.com/obsidianmd/obsidian-releases)
  and reads every revision of `community-themes.json`,
  `community-css-themes.json` and `community-css-themes-removed.json` to list
  every theme that was ever available. It also reads the
  [community directory](https://community.obsidian.md/themes)'s feed (see
  below).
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

obsidian-releases is now a mirror of the community directory, updated every
couple of hours, and the directory will eventually replace it. `registry`
reads the directory's [themes feed](https://community.obsidian.md/themes/feed.xml),
which lists new themes and releases from roughly the last two days. For a
theme it hasn't seen, it reads the theme's directory page, which names its
GitHub repository. Themes that obsidian-releases doesn't list yet are added
to the registry (their repo entry has `"source": "directory"`), so they're
archived within the hour instead of after the next mirror. A theme that is
listed and removed again between two mirror runs is still archived.

Once obsidian-releases lists a theme, its entry there takes over. If the feed
starts after the newest item the previous run saw, the run warns that themes
listed in between may have been missed. That only happens if the workflow
was down for about two days. `--no-directory` skips the feed.

### Automation

`.github/workflows/archive.yml` runs daily (and on demand, optionally with
`full`). It checks out only metadata and `archive.json` files (a sparse,
blobless checkout), so it stays fast however large the archive grows. It then
commits whatever is new.

The default `GITHUB_TOKEN` allows 1,000 API requests per hour. That is plenty
for daily runs, which only touch repositories that changed. For full re-scans,
add a fine-grained personal access token with public read access as the
`ARCHIVE_TOKEN` secret. Repositories skipped because of the rate limit are
retried on the next run.
