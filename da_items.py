#!/usr/bin/env python3
"""da_items.py - the seeder half of a two-stage ArchiveTeam project.

ArchiveTeam projects are two-stage. From `ArchiveTeam/deviantart-items`:

    "The `group` items are sequential and are queued directly as given in this
    repository. Other items are discovered while crawling, not listed here, and
    are directly queued back to the tracker during crawling."

`warrior/pipeline.py` is stage two: it consumes items a tracker hands it. This
is stage one, which the project was missing -- without it a warrior drains
whatever the tracker holds and then stops, and nothing ever refills the queue.

Discovery vector: DeviantArt's own sitemaps, which are public and enormous.
`robots.txt` -> `sitemap-index.xml.gz` -> 9,588 child sitemaps -> ~3.9e8 URLs.
Measured on a 12-child stratified random sample (seed 20261127):

    art 71.5%  gallery 6.6%  favourites 5.9%  profile-root/about/posts/shop
    3.1% each  status-update 1.8%  poll 0.8%  journal 0.7%  + commission,
    blog, tier, aboutus

    urls/child: mean 41,073  median 50,000  min 8,698  max 50,000
    => ~3.94e8 URLs total, ~2.82e8 of them `/art/<slug>-<id>` deviation pages

~2.82e8 is close to DeviantArt's own ~2.4e8 submission-id estimate, which is the
strongest available evidence that the sitemaps enumerate essentially all
publicly listed deviations. Children are partitioned by user with zero overlap
across a sampled pair, so a user's pages live in exactly one child.

WHAT THIS IS NOT: a complete inventory of DeviantArt. Sitemaps list public,
currently-live content that the site chooses to expose to crawlers. Deleted
deviations, private/gated content, and anything withheld from the sitemap are
absent by construction, and multi-image sub-images are not server-rendered so
they cannot be enumerated here at all (`dacore.multi_image_worklist` emits a
worklist instead). The index is also a rolling snapshot, so a one-shot walk goes
stale -- hence `--rewalk-days`.

Item names are emitted in the format `warrior/pipeline.py:ResolveItem` accepts,
so the two halves are guaranteed to agree (tested by tests/test_items.py):

    url:https://www.deviantart.com/<user>/art/<slug>-<id>   (default)
    deviation:<id>                                          (--item-style id)
    user:<name>                                             (--item-style user)

The default is the canonical sitemap URL rather than a synthesized
`/d/<base36>` short link, because the URL is known-good -- it came from
DeviantArt -- whereas the short-link form has not been verified to resolve.

Examples:
  # survey only: walk 12 children, report coverage, emit nothing
  python3 da_items.py --survey --children 12

  # produce an item list from a bounded walk (resumable)
  python3 da_items.py --children 50 --out items/items.txt

  # everything, shuffled so a partial run is representative rather than prefix-y
  python3 da_items.py --order shuffle --out items/items.txt

  # only deviations and journals
  python3 da_items.py --only-kinds art,journal --out items/items.txt

  # re-walk children last seen more than 7 days ago
  python3 da_items.py --rewalk-days 7 --out items/items.txt

State lives in `items/state.db` (SQLite): which children were walked and when,
and every item already emitted, so re-runs are cheap and never duplicate.
"""
from __future__ import annotations

import argparse
import collections
import os
import random
import re
import sqlite3
import sys
import time
import urllib.request
import zlib

class DAError(Exception):
    """Raised for an unrecoverable fetch/parse problem.

    The only thing this module ever needed from the companion `deviantart-grab`
    repo's `dacore.py` was this one exception class; duplicated here instead of
    importing it so this repo -- the item-discovery half -- stays runnable on
    its own, producing a plain item-name list any downstream tool can consume.
    """


USER_AGENT = ("Mozilla/5.0 (X11; Linux i686; rv:124.0) Gecko/20100101 "
              "Firefox/124.0")
INDEX_URL = "https://www.deviantart.com/sitemap-index.xml.gz"
# robots.txt declares Crawl-delay: 1; honour it by default.
DEFAULT_DELAY = 1.0
LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.S)
# https://www.deviantart.com/<user>[/<section>[...]]
PAGE_RE = re.compile(r"^https?://www\.deviantart\.com/([^/?#]+)(?:/([^?#]*))?$")
DEV_ID_RE = re.compile(r"-(\d+)$")
# sections that are per-user chrome rather than content
USER_SECTIONS = {"about", "posts", "shop", "gallery", "favourites", "aboutus"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
def init_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None)   # explicit commits
    con.execute("pragma journal_mode=wal")
    con.execute("pragma synchronous=normal")
    con.execute("create table if not exists children("
                "loc text primary key, walked_at real, urls integer, "
                "items integer, error text)")
    con.execute("create table if not exists items("
                "item_name text primary key, dev_id integer, kind text, "
                "added_at real)")
    # Dedupe by deviation id needs its own indexed table: a `select 1 from
    # items where dev_id=?` per URL is a full table scan, and at ~50k urls per
    # child that is O(n^2) -- measured 476s for 3 children before this existed.
    con.execute("create table if not exists dev_seen("
                "dev_id integer primary key)")
    con.execute("create table if not exists runs("
                "ts real, children_walked integer, urls integer, "
                "items integer, argv text)")
    con.commit()
    return con


# --------------------------------------------------------------------------
# fetching: streamed, because a child is ~6 MB and there are 9,588 of them
# --------------------------------------------------------------------------
def _decompress_stream(fh, cap=None):
    """Gunzip a response incrementally. Returns decoded text.

    Streaming keeps memory flat and lets `head_users()` stop after a few KB.
    """
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    parts, got = [], 0
    while True:
        chunk = fh.read(65536)
        if not chunk:
            break
        got += len(chunk)
        try:
            parts.append(d.decompress(chunk).decode("utf-8", "replace"))
        except zlib.error:
            break
        if cap is not None and got >= cap:
            break
    try:
        parts.append(d.flush().decode("utf-8", "replace"))
    except Exception:
        pass
    return "".join(parts)


def fetch(url, cap=None, timeout=90, retries=3, backoff=3.0):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as fh:
                return _decompress_stream(fh, cap=cap)
        except Exception as exc:                      # noqa: BLE001
            last = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))
    raise DAError("fetch failed for %s: %s: %s"
                        % (url, type(last).__name__, last))


def child_index(index_url=INDEX_URL, logf=log):
    """The 9,588 child sitemap URLs.

    The index's `<loc>` values currently include the `.xml.gz` suffix. An
    earlier revision of this project recorded that they omitted it, so append it
    only when missing rather than trusting either behaviour.
    """
    xml = fetch(index_url)
    if "<sitemapindex" not in xml:
        raise DAError("index does not look like a sitemapindex")
    out = []
    for loc in LOC_RE.findall(xml):
        loc = loc.strip()
        if not loc:
            continue
        if not loc.endswith(".xml.gz") and not loc.endswith(".xml"):
            loc += ".xml.gz"
        out.append(loc)
    logf("index: %d child sitemaps" % len(out))
    return out


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------
def classify(url):
    """(kind, user, dev_id) for one sitemap URL.

    `kind` is the first path segment after the username, or "(profile)" for a
    bare user root. dev_id is the trailing `-<digits>` for `/art/` pages, else
    None.
    """
    m = PAGE_RE.match(url)
    if not m:
        return ("(other)", None, None)
    user, rest = m.group(1), (m.group(2) or "").strip("/")
    if not rest:
        return ("(profile)", user, None)
    seg = rest.split("/")[0].lower()
    dev_id = None
    if seg == "art":
        d = DEV_ID_RE.search(url)
        if d:
            dev_id = int(d.group(1))
    return (seg, user, dev_id)


def head_users(url, want=3, cap=65536):
    """First few usernames of a child, reading only ~32-64 KB of it."""
    txt = fetch(url, cap=cap)
    out = []
    for m in re.finditer(r"<loc>\s*https://www\.deviantart\.com/([^/<\s]+)", txt):
        out.append(m.group(1).lower())
        if len(out) >= want:
            break
    return out


# --------------------------------------------------------------------------
# item naming
# --------------------------------------------------------------------------
def item_name(url, kind, user, dev_id, style="url"):
    """An item string that warrior/pipeline.py's ResolveItem will accept."""
    if style == "id":
        if dev_id is None:
            return None                     # not addressable by deviation id
        return "deviation:%d" % dev_id
    if style == "user":
        if not user:
            return None
        return "user:%s" % user
    return "url:%s" % url


# --------------------------------------------------------------------------
# the walk
# --------------------------------------------------------------------------
def walk(con, children, args, out_fh, logf=log):
    only = set(k.strip().lower() for k in args.only_kinds.split(",")) \
        if args.only_kinds else None
    skip = set(k.strip().lower() for k in args.skip_kinds.split(",")) \
        if args.skip_kinds else set()

    stats = collections.Counter()
    kinds = collections.Counter()
    per_kind_items = collections.Counter()
    users = set()
    dev_ids = set()
    walked = emitted = 0
    cutoff = time.time() - args.rewalk_days * 86400 if args.rewalk_days else None
    # --force re-walks everything regardless of state. Items are still deduped
    # by the state DB, so this refreshes coverage numbers and picks up URLs that
    # appeared in a child since it was last walked, without duplicating output.
    # --rewalk-days alone cannot express "now": its cutoff is always in the past.
    if args.force:
        cutoff = float("inf")

    for n, loc in enumerate(children, 1):
        if args.children and walked >= args.children:
            break
        row = con.execute("select walked_at from children where loc=?",
                          (loc,)).fetchone()
        if row and row[0] and cutoff is None:
            stats["children_skipped_done"] += 1
            continue
        if row and row[0] and cutoff is not None and cutoff != float("inf") \
                and row[0] >= cutoff:
            stats["children_skipped_fresh"] += 1
            continue

        if args.delay:
            time.sleep(args.delay + random.random() * args.jitter)
        try:
            xml = fetch(loc)
        except Exception as exc:                            # noqa: BLE001
            con.execute("insert or replace into children values (?,?,?,?,?)",
                        (loc, time.time(), 0, 0, "%s: %s"
                         % (type(exc).__name__, exc)))
            con.commit()
            stats["children_failed"] += 1
            logf("  FAIL %s: %s" % (loc.rsplit("/", 1)[-1], exc))
            continue

        locs = LOC_RE.findall(xml)
        walked += 1
        n_items = 0
        for u in locs:
            u = u.strip()
            if not u:
                continue
            kind, user, dev_id = classify(u)
            kinds[kind] += 1
            stats["urls"] += 1
            if kind == "(other)":
                # Not a deviantart.com page. DA's own sitemap should never
                # contain one, but emitting it would hand a warrior an item
                # ResolveItem turns into a foreign URL -- skip and count it.
                stats["non_da"] += 1
                continue
            if user:
                users.add(user)
            if dev_id is not None:
                dev_ids.add(dev_id)
            if only and kind not in only:
                stats["filtered_kind"] += 1
                continue
            if kind in skip:
                stats["filtered_kind"] += 1
                continue
            name = item_name(u, kind, user, dev_id, args.item_style)
            if not name:
                stats["unaddressable"] += 1
                continue
            # Both dedupe rules are enforced by a primary key + INSERT OR
            # IGNORE, so they are O(log n) and race-free across re-runs.
            if args.unique_deviations and dev_id is not None:
                cur = con.execute("insert or ignore into dev_seen values (?)",
                                  (dev_id,))
                if cur.rowcount == 0:
                    stats["dup_dev_id"] += 1
                    continue
            cur = con.execute("insert or ignore into items values (?,?,?,?)",
                              (name, dev_id, kind, time.time()))
            if cur.rowcount == 0:
                stats["dup_item"] += 1
                continue
            if out_fh:
                out_fh.write(name + "\n")
            emitted += 1
            n_items += 1
            per_kind_items[kind] += 1
            if args.limit and emitted >= args.limit:
                break

        con.execute("insert or replace into children values (?,?,?,?,?)",
                    (loc, time.time(), len(locs), n_items, None))
        con.commit()
        if out_fh:
            out_fh.flush()
        logf("  child %d/%d %s: %d urls, %d items"
             % (walked, args.children or len(children),
                loc.rsplit("/", 1)[-1], len(locs), n_items))
        if args.limit and emitted >= args.limit:
            logf("  reached --limit %d" % args.limit)
            break

    stats["children_walked"] = walked
    stats["items"] = emitted
    stats["distinct_users"] = len(users)
    stats["distinct_dev_ids"] = len(dev_ids)
    return stats, kinds, per_kind_items


def report(stats, kinds, per_kind_items, children_total, logf=log):
    urls = stats["urls"]
    logf("")
    logf("=== coverage ===")
    logf("children walked   : %d of %d in the index" %
         (stats["children_walked"], children_total))
    for k in ("children_skipped_done", "children_skipped_fresh",
              "children_failed"):
        if stats[k]:
            logf("  %-18s: %d" % (k, stats[k]))
    logf("urls seen         : %d" % urls)
    logf("distinct users    : %d" % stats["distinct_users"])
    logf("distinct dev ids  : %d" % stats["distinct_dev_ids"])
    logf("items emitted     : %d" % stats["items"])
    for k in ("dup_item", "dup_dev_id", "filtered_kind", "unaddressable",
              "non_da"):
        if stats[k]:
            logf("  %-18s: %d" % (k, stats[k]))
    if stats["children_walked"]:
        f = children_total / float(stats["children_walked"])
        logf("")
        logf("extrapolated over all %d children (sample x %.1f):"
             % (children_total, f))
        logf("  urls      ~ %.3e" % (urls * f))
        logf("  dev pages ~ %.3e" % (stats["distinct_dev_ids"] * f))
        logf("  NOTE: this is an estimate from %d children; a full walk reports"
             % stats["children_walked"])
        logf("        the real number and needs no extrapolation.")
    logf("")
    logf("content kinds seen (urls / items emitted):")
    for k, v in kinds.most_common():
        logf("  %-16s %8d  %5.1f%%   items %d"
             % (k, v, 100.0 * v / max(1, urls), per_kind_items[k]))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="append item names here (omit to only survey)")
    ap.add_argument("--state", default=os.path.join("items", "state.db"))
    ap.add_argument("--index-url", default=INDEX_URL)
    ap.add_argument("--children", type=int, default=0,
                    help="walk at most this many children (0 = all)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after emitting this many items (0 = no cap)")
    ap.add_argument("--only-kinds", default=None,
                    help="comma list, e.g. art,journal (default: everything)")
    ap.add_argument("--skip-kinds", default=None,
                    help="comma list of kinds to drop, e.g. shop,tier")
    ap.add_argument("--item-style", choices=("url", "id", "user"),
                    default="url")
    ap.add_argument("--unique-deviations", action="store_true", default=True,
                    help="one item per deviation id (default on)")
    ap.add_argument("--no-unique-deviations", dest="unique_deviations",
                    action="store_false")
    ap.add_argument("--order", choices=("index", "shuffle"), default="index")
    ap.add_argument("--seed", type=int, default=20261127)
    ap.add_argument("--rewalk-days", type=float, default=0,
                    help="re-walk children last seen more than N days ago")
    ap.add_argument("--force", action="store_true",
                    help="re-walk every child regardless of state (items are "
                         "still deduped, so nothing is emitted twice)")
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                    help="seconds between child fetches (robots Crawl-delay: 1)")
    ap.add_argument("--jitter", type=float, default=0.5)
    ap.add_argument("--survey", action="store_true",
                    help="walk and report coverage but emit no items")
    ap.add_argument("--head-probe", type=int, default=0, metavar="N",
                    help="print the first usernames of N children and exit "
                         "(cheap: ~32 KB each)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    logf = (lambda *a: None) if args.quiet else log

    if args.head_probe:
        kids = child_index(args.index_url, logf)
        step = max(1, len(kids) // args.head_probe)
        for i in range(0, len(kids), step):
            try:
                us = head_users(kids[i])
                logf("child[%5d] %-28s first users: %s"
                     % (i, kids[i].rsplit("/", 1)[-1], ", ".join(us)))
            except Exception as exc:                        # noqa: BLE001
                logf("child[%5d] FAIL %s" % (i, exc))
        return 0

    kids = child_index(args.index_url, logf)
    if args.order == "shuffle":
        random.Random(args.seed).shuffle(kids)

    con = init_db(args.state)
    out_fh = None
    if args.out and not args.survey:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".",
                    exist_ok=True)
        out_fh = open(args.out, "a", encoding="utf-8")
    try:
        stats, kinds, per_kind = walk(con, kids, args, out_fh, logf)
    finally:
        if out_fh:
            out_fh.close()
    con.execute("insert into runs values (?,?,?,?,?)",
                (time.time(), stats["children_walked"], stats["urls"],
                 stats["items"], " ".join(sys.argv[1:])))
    con.commit()
    report(stats, kinds, per_kind, len(kids), logf)
    if args.out and not args.survey:
        total = con.execute("select count(*) from items").fetchone()[0]
        logf("")
        logf("wrote %s (%d items in state.db overall)" % (args.out, total))
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
