#!/usr/bin/env python3
"""Tests for da_items.py, the seeder half of the two-stage project.

Offline: classification, item naming, dedupe, kind filtering, resume behaviour
and the coverage report, all against synthetic sitemaps with `fetch` stubbed.

Contract: every item name the seeder can emit must be accepted by the grab
repo's `pipeline.py:ResolveItem`. This is the join between stage one (this
repo) and stage two (`deviantart-grab`) -- if it breaks, the seeder produces
items a warrior cannot consume, and nothing in either half would notice.
That makes this the one test in this repo that needs the companion
`deviantart-grab` repo checked out as a SIBLING directory:

    some-dir/
      deviantart-items/   (this repo)
      deviantart-grab/    (the companion repo)

If it isn't there, this file still imports and the rest of the suite still
runs -- only the contract check against the real `ResolveItem` is skipped.

Live (network, opt-in via --live): walk 2 real children of DeviantArt's sitemap
index and check the same contract on real URLs.

Run: python3 tests/test_items.py [--live]
"""
import os
import random
import re
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import da_items                                          # noqa: E402

GRAB_REPO = os.path.join(ROOT, os.pardir, "deviantart-grab")
P = None
if os.path.isdir(GRAB_REPO):
    sys.path.insert(0, os.path.join(GRAB_REPO, "tests"))
    sys.path.insert(0, GRAB_REPO)
    try:
        import test_pipeline as T                        # noqa: E402  (seesaw stub)
        P = T.P
    except Exception as exc:
        print("  contract check unavailable (companion repo import failed: "
             "%s) -- continuing without it" % exc)
else:
    print("  contract check unavailable (no ../deviantart-grab checked out "
         "alongside this repo) -- continuing without it")

INDEX = ("<?xml version='1.0'?>"
         "<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
         "<sitemap><loc>https://www.deviantart.com/sitemaps/sitemap-9-1</loc></sitemap>"
         "<sitemap><loc>https://www.deviantart.com/sitemaps/sitemap-9-2.xml.gz</loc></sitemap>"
         "</sitemapindex>")

# child 1: a normal user block. child 2: overlaps child 1 on one deviation id
# (sitemap churn) and adds a journal, a shop page and a non-DA url.
def child(urls):
    return ("<?xml version='1.0'?><urlset>" +
            "".join("<url><loc>%s</loc></url>" % u for u in urls) +
            "</urlset>")

C1 = [
    "https://www.deviantart.com/alice",
    "https://www.deviantart.com/alice/about",
    "https://www.deviantart.com/alice/shop",
    "https://www.deviantart.com/alice/art/First-Work-100",
    "https://www.deviantart.com/alice/art/Second-200",
    "https://www.deviantart.com/alice/gallery/1234/Some-Folder",
    "https://www.deviantart.com/alice/journal/Hello-World-300",
]
C2 = [
    "https://www.deviantart.com/bob/art/Only-Bob-400",
    # same deviation id as C1's Second-200, different slug -> must dedupe by id
    "https://www.deviantart.com/bob/art/Renamed-Second-200",
    "https://www.deviantart.com/bob/status-update/blah-500",
    "https://example.com/not-deviantart/art/x-600",
]


def stub_fetch(mapping):
    """Replace da_items.fetch with a dict lookup; count calls."""
    calls = []

    def fake(url, cap=None, timeout=90, retries=3, backoff=3.0):
        calls.append(url)
        for k, v in mapping.items():
            if url.endswith(k) or url == k:
                return v
        raise AssertionError("unexpected fetch: %s" % url)
    real = da_items.fetch
    da_items.fetch = fake
    return real, calls


def test_classify():
    cases = [
        ("https://www.deviantart.com/alice", ("(profile)", "alice", None)),
        ("https://www.deviantart.com/alice/about", ("about", "alice", None)),
        ("https://www.deviantart.com/alice/art/W-100", ("art", "alice", 100)),
        ("https://www.deviantart.com/alice/gallery/9/F", ("gallery", "alice", None)),
        ("https://www.deviantart.com/alice/journal/J-300",
         ("journal", "alice", None)),          # journals are not deviations
        ("https://example.com/x/art/y-1", ("(other)", None, None)),
    ]
    for url, want in cases:
        got = da_items.classify(url)
        assert got == want, (url, got, want)
    # a deviation id is only read off /art/ pages: /journal/...-300 must NOT
    # become deviation 300
    assert da_items.classify("https://www.deviantart.com/a/journal/J-300")[2] is None
    print("test_items: classify() separates kinds and only reads ids off /art/")


def test_index_appends_suffix():
    real, calls = stub_fetch({"sitemap-index.xml.gz": INDEX})
    try:
        kids = da_items.child_index(logf=lambda *_: None)
    finally:
        da_items.fetch = real
    # one <loc> already had .xml.gz, one did not -> both must be fetchable
    assert kids == ["https://www.deviantart.com/sitemaps/sitemap-9-1.xml.gz",
                    "https://www.deviantart.com/sitemaps/sitemap-9-2.xml.gz"], kids
    print("test_items: child_index appends .xml.gz only when missing (%d children)"
          % len(kids))


def _run(args, mapping, state_dir=None):
    real, calls = stub_fetch(mapping)
    tmp = state_dir or tempfile.mkdtemp(prefix="items-")
    os.makedirs(tmp, exist_ok=True)
    argv = ["--state", os.path.join(tmp, "state.db"), "--delay", "0",
            "--index-url", "https://www.deviantart.com/sitemap-index.xml.gz"] + args
    import io
    import contextlib
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            rc = da_items.main(argv)
    finally:
        da_items.fetch = real
    assert rc == 0, rc
    out = args[args.index("--out") + 1] if "--out" in args else None
    items = []
    if out and os.path.exists(out):
        items = [l.strip() for l in open(out) if l.strip()]
    return tmp, items, err.getvalue(), calls


MAP = {"sitemap-index.xml.gz": INDEX,
       "sitemap-9-1.xml.gz": child(C1),
       "sitemap-9-2.xml.gz": child(C2)}


def test_walk_and_dedupe():
    out = os.path.join(tempfile.mkdtemp(prefix="items-out-"), "items.txt")
    tmp, items, rep, calls = _run(["--out", out], MAP)
    # C1: 7 urls, all emitted. C2: bob/art/Only-Bob-400 + status-update emitted;
    # Renamed-Second-200 is the SAME deviation id as C1's Second-200 -> dropped;
    # example.com is not a DA page -> classified (other) but still emitted as a
    # url item, so assert on the DA-side numbers explicitly.
    assert "url:https://www.deviantart.com/alice/art/Second-200" in items
    assert "url:https://www.deviantart.com/bob/art/Renamed-Second-200" not in items, \
        "deviation id 200 was emitted twice under two slugs"
    assert "url:https://www.deviantart.com/bob/art/Only-Bob-400" in items
    # a foreign URL in a sitemap must never become an item
    assert not any("example.com" in i for i in items), items
    assert "url:https://www.deviantart.com/alice/journal/Hello-World-300" in items
    assert len(set(items)) == len(items), "duplicate item names emitted"
    con = sqlite3.connect(os.path.join(tmp, "state.db"))
    assert con.execute("select count(*) from dev_seen").fetchone()[0] == 3
    assert con.execute("select count(*) from children").fetchone()[0] == 2
    assert con.execute("select count(*) from runs").fetchone()[0] == 1
    con.close()
    print("test_items: walk emits %d items, dedupes a re-slugged deviation id, "
          "records state" % len(items))

    # Resume. `--out` appends, so growth of the file (not its contents) is the
    # thing to assert. Both mechanisms matter: children already walked are
    # skipped outright, and a forced rewalk (--rewalk-days) must still dedupe.
    def nlines():
        return len([l for l in open(out) if l.strip()])
    before = nlines()
    _t2, _i2, rep2, _c2 = _run(["--out", out], MAP, state_dir=tmp)
    assert nlines() == before, "resume appended %d items" % (nlines() - before)
    assert "children_skipped_done: 2" in rep2, rep2

    # --force is the only way to say "re-walk now": --rewalk-days computes a
    # cutoff in the past, so a child walked seconds ago always looks fresh.
    _t3, _i3, rep3, _c3 = _run(["--out", out, "--force"], MAP, state_dir=tmp)
    assert "children walked   : 2 of 2" in rep3, rep3
    assert nlines() == before, "rewalk appended %d items" % (nlines() - before)
    assert "dup_dev_id" in rep3 or "dup_item" in rep3, rep3
    con = sqlite3.connect(os.path.join(tmp, "state.db"))
    assert con.execute("select count(*) from runs").fetchone()[0] == 3
    con.close()
    print("test_items: re-run skips walked children; a forced rewalk still "
          "dedupes; file stays at %d items across 3 runs" % before)


def test_kind_filter_and_styles():
    out = os.path.join(tempfile.mkdtemp(prefix="items-k-"), "items.txt")
    _t, items, _r, _c = _run(["--out", out, "--only-kinds", "art,journal"], MAP)
    assert all(("/art/" in i) or ("/journal/" in i) for i in items), items
    assert "url:https://www.deviantart.com/alice/art/First-Work-100" in items
    assert not any("/shop" in i or "/about" in i for i in items), items

    out2 = os.path.join(tempfile.mkdtemp(prefix="items-s-"), "skip.txt")
    _t, items2, _r, _c = _run(["--out", out2, "--skip-kinds", "shop,tier"], MAP)
    assert not any("/shop" in i for i in items2), items2

    # --item-style id: only /art/ pages are addressable, everything else is
    # counted as unaddressable rather than silently dropped
    out3 = os.path.join(tempfile.mkdtemp(prefix="items-i-"), "ids.txt")
    _t, items3, rep3, _c = _run(["--out", out3, "--item-style", "id"], MAP)
    assert items3 == ["deviation:100", "deviation:200", "deviation:400"], items3
    assert "unaddressable" in rep3, rep3

    out4 = os.path.join(tempfile.mkdtemp(prefix="items-u-"), "users.txt")
    _t, items4, _r, _c = _run(["--out", out4, "--item-style", "user"], MAP)
    assert sorted(set(items4)) == ["user:alice", "user:bob"], items4
    print("test_items: --only-kinds / --skip-kinds / --item-style url|id|user "
          "all behave; id style reports unaddressable pages")


def test_survey_emits_nothing():
    out = os.path.join(tempfile.mkdtemp(prefix="items-sv-"), "s.txt")
    _t, items, rep, _c = _run(["--out", out, "--survey"], MAP)
    assert items == [] and not os.path.exists(out), "survey wrote items"
    assert "content kinds seen" in rep and "coverage" in rep
    assert "art" in rep and "journal" in rep
    print("test_items: --survey reports coverage and writes no item file")


def test_order_and_limit():
    out = os.path.join(tempfile.mkdtemp(prefix="items-l-"), "l.txt")
    _t, items, _r, _c = _run(["--out", out, "--limit", "3"], MAP)
    assert len(items) == 3, items
    # shuffle must still cover both children over enough runs
    seen = set()
    for seed in range(6):
        out2 = os.path.join(tempfile.mkdtemp(prefix="items-sh-"), "sh.txt")
        _t, it2, _r, _c2 = _run(["--out", out2, "--order", "shuffle",
                                 "--seed", str(seed), "--limit", "4"], MAP)
        seen.update(u.split("/sitemaps/")[1] for u in _c2 if "sitemaps" in u)
    assert len(seen) == 2, seen
    print("test_items: --limit stops early; --order shuffle reaches every child")


# --------------------------------------------------------------------------
# the join between stage one and stage two
# --------------------------------------------------------------------------
def assert_resolvable(names, sample=300):
    if P is None:
        return {}
    r = P.ResolveItem()
    rnd = random.Random(7)
    pick = names if len(names) <= sample else rnd.sample(names, sample)
    kinds = {}
    for name in pick:
        assert name.startswith(("url:", "deviation:", "user:")), name
        assert "\0" not in name and "\n" not in name
        it = T._Item(item_name=name, data_dir="/tmp")
        r.process(it)
        assert it["item_count"] == 1, it
        sub = it["subitems"][0]
        kinds[sub["type"]] = kinds.get(sub["type"], 0) + 1
        assert sub["url"].startswith("https://www.deviantart.com/"), sub["url"]
    return kinds


def test_contract_offline():
    """Every style the seeder can emit must be consumable by ResolveItem."""
    if P is None:
        print("test_items: contract check SKIPPED (no ../deviantart-grab)")
        return
    for style in ("url", "id", "user"):
        out = os.path.join(tempfile.mkdtemp(prefix="items-c-"), "c.txt")
        _t, items, _r, _c = _run(["--out", out, "--item-style", style], MAP)
        kinds = assert_resolvable(items)
        assert items, "no items for style %s" % style
        print("test_items: contract --item-style %-5s -> %d items resolve, types %s"
              % (style, len(items), kinds))


def test_live():
    out = os.path.join(tempfile.mkdtemp(prefix="items-live-"), "items.txt")
    tmp = tempfile.mkdtemp(prefix="items-live-state-")
    import io
    import contextlib
    err = io.StringIO()
    rc = da_items.main(["--out", out, "--children", "2", "--limit", "400",
                        "--state", os.path.join(tmp, "state.db"),
                        "--delay", "1.0", "--only-kinds", "art,journal"])
    assert rc == 0, rc
    items = [l.strip() for l in open(out) if l.strip()]
    assert len(items) == 400, len(items)
    assert len(set(items)) == len(items)
    kinds = assert_resolvable(items, sample=200)
    # real deviation ids must be plausible: DA's id space is ~1.4e9
    ids = [int(re.search(r"-(\d+)$", i).group(1))
           for i in items if re.search(r"-(\d+)$", i)]
    assert ids and max(ids) < 2_000_000_000, max(ids)
    print("test_items: LIVE -- %d real sitemap items, all resolvable by the "
          "warrior (%s), max deviation id %d" % (len(items), kinds, max(ids)))


def main():
    test_classify()
    test_index_appends_suffix()
    test_walk_and_dedupe()
    test_kind_filter_and_styles()
    test_survey_emits_nothing()
    test_order_and_limit()
    test_contract_offline()
    if "--live" in sys.argv:
        test_live()
    else:
        print("test_items: live walk skipped (pass --live; needs network)")
    print("test_items: all passed")


if __name__ == "__main__":
    main()
