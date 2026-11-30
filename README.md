# deviantart-items (seeder, proposed)

**Unofficial.** Not an ArchiveTeam repository. The item-discovery half of a
two-stage proposal for archiving DeviantArt, matching ArchiveTeam's own
convention of separating item supply from the download pipeline (see e.g.
`ArchiveTeam/deviantart-items` vs `ArchiveTeam/deviantart-grab` for the
existing, official project). Companion repo:
[deviantart-grab](../../deviantart-grab) — the download/pipeline half.

## What this does

Walks DeviantArt's own sitemaps (`robots.txt` → `sitemap-index.xml.gz` →
~9,600 child sitemaps → URLs) and emits item names in the `type:value` format
a warrior tracker hands out, one per line. Resumable (SQLite: children walked,
items emitted, deviation ids seen), rate-limited to `robots.txt`'s
`Crawl-delay: 1` with jitter, filterable by content kind
(`--only-kinds art,journal`), and supports `--order shuffle` so a partial run
samples representatively instead of prefix-biased.

**Not "all of DeviantArt," and not claimed as such:** sitemaps list public,
currently-live content only. Deleted deviations are absent by construction;
private/gated/mature-filtered content is absent or partial; multi-image
sub-images are not server-rendered and cannot be enumerated this way; the
index goes stale over time. Loading the emitted item file into a tracker is a
tracker-admin action — this tool writes a file, it does not POST to a tracker
(the add-item API is not public).

## Usage

```
python3 da_items.py --out items.txt --sitemap-index https://www.deviantart.com/sitemap-index.xml.gz
```

Useful flags: `--only-kinds art,journal` / `--skip-kinds poll,commission`,
`--item-style url|id|user`, `--order shuffle --seed N`, `--limit N`,
`--rewalk-days N` / `--force` to re-walk a stale index, `--survey` to report
coverage without writing an item file.

## Tests

```
python3 tests/test_items.py          # offline
python3 tests/test_items.py --live   # + 2 real sitemap children, needs network
```

The *contract* test (item names this emits are consumable by the grab repo's
`ResolveItem`) needs `deviantart-grab` checked out as a sibling directory:

```
some-dir/
  deviantart-items/   (this repo)
  deviantart-grab/
```

Without it, that one check is skipped and the rest of the suite still runs.

## Other problems

This is an independent proposal, not an ArchiveTeam project — there is no
official channel for it. Open an issue here.
