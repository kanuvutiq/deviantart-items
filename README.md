# deviantart-items (seeder)

**Proposed ArchiveTeam project — not yet reviewed or accepted.** The
item-discovery half of a two-stage proposal to finally archive the vast
majority of DeviantArt that no ArchiveTeam effort has ever attempted — see
the companion [deviantart-grab](../../deviantart-grab) repo's README for why
this matters and why it may be a closing window. This repo is the
discovery/seeder half only.

ArchiveTeam ran a real `deviantart-grab` project in 2024, but it was scoped
specifically to rescuing the Groups feature ahead of a lossy migration
deadline — its item source was a curated list of known groups, not a
sitemap crawl, because that was all the job needed. "Not saved yet (Others)"
is still DeviantArt's listed status on ArchiveTeam's own wiki for everything
outside that. This repo is a new proposal for comprehensive, sitemap-driven
discovery of that "Others" category — the actual artwork, galleries, and
journals that make up the overwhelming majority of the site.

## What this does

Walks DeviantArt's own sitemaps (`robots.txt` → `sitemap-index.xml.gz` →
~9,600 child sitemaps → URLs) and emits item names in the `type:value` format
a warrior tracker hands out, one per line. Resumable (SQLite: children walked,
items emitted, deviation ids seen), rate-limited to `robots.txt`'s
`Crawl-delay: 1` with jitter, filterable by content kind
(`--only-kinds art,journal`), and supports `--order shuffle` so a partial run
samples representatively instead of prefix-biased.

A comprehensive sitemap walk is a fair description of "all of DeviantArt" —
the realistic alternative is recursive link-following, which is structurally
less complete. That it can't list deleted or private content isn't a
limitation worth qualifying: that is what "deleted" and "private" mean, for
any discovery method. Multi-image sub-images aren't server-rendered and can't
be enumerated this way (the download side emits a worklist for those
instead); the index is a rolling snapshot and goes stale, hence
`--rewalk-days`. Loading the emitted item file into a tracker is a
tracker-admin action — this tool writes a file, it does not POST to a tracker
(the add-item API is not public).

## Scale: a real estimate, not a guess

A 12-child stratified random sample (seed 20261127) of the sitemap
index's 9,588 children:

```
art 71.5%  gallery 6.6%  favourites 5.9%  profile-root/about/posts/shop
3.1% each  status-update 1.8%  poll 0.8%  journal 0.7%  + commission,
blog, tier, aboutus

urls/child: mean 41,073  median 50,000  min 8,698  max 50,000
```

**Estimate: ≈3.94×10⁸ URLs total, ≈2.82×10⁸ of them `/art/<slug>-<id>`
deviation pages** — close to DeviantArt's own ~2.4×10⁸ submission-id
estimate, the strongest available evidence the sitemaps enumerate
essentially all publicly listed deviations. Reproduce with
`python3 da_items.py --survey --children 12`; a larger `--children` value
tightens the estimate at the cost of a longer walk.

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

This hasn't gone through ArchiveTeam's review process yet — there is no
official channel for it. Open an issue here in the meantime.
