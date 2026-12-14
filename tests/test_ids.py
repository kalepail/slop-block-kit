#!/usr/bin/env python3
"""Offline tests: source-published ids as primary key, username->id remaps, Clankwall ndjson ids,
mirror ETag sharing (levelsio/b4ai), removed.json reasons (display only). Synthetic data; no network, no X."""
import atexit, json, os, shutil, sys, tempfile, urllib.error
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TMP = Path(tempfile.mkdtemp(prefix="slop-ids-test-"))
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa

NOW = datetime(2026, 12, 9, 8, 7, tzinfo=ZoneInfo("America/New_York"))
ok = 0
def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1

def cache(pairs):
    return {"by_username": {n: i for n, i in pairs}, "by_id": {i: n for n, i in pairs}, "unresolved": []}
def bb_with(ids, names=None):
    names = names or {}
    return {"ids": list(ids), "by_id": {i: {"username": names.get(i, "")} for i in ids}}
def site(maps):
    return {k: {"by_username": v} for k, v in maps.items()}

mb = {"members": [{"id": "999", "username": "users_own"}]}

# ---------- 1. remap: seemamalang-style ----------
# cache says seemamalang -> OLD; Clankwall now publishes seemamalang -> NEW. OLD is bot-blocked, NEW is not.
lists = {"clankwall": ["seemamalang", "ck2"], "levelsio": ["lv1"], "b4ai": ["lv1"]}
caches = {"clankwall": cache([("seemamalang", "OLD"), ("ck2", "102")]), "levelsio": cache([("lv1", "201")]),
          "b4ai": cache([("lv1", "201")])}
st = site({"clankwall": {"seemamalang": "NEW", "ck2": "102"}, "levelsio": {"lv1": "201"}, "b4ai": {"lv1": "201"}})
c = sync.compute(lists, {}, bb_with(["OLD", "102", "201"], {"OLD": "seemamalang"}), caches, mb, NOW, site=st, reasons={})
pend = [(x["id"], x.get("remap_from")) for x in c["pending"]["clankwall"]]
check("remap: new published id queued for blocking", pend == [("NEW", ["OLD"])], pend)
ub = [(u["id"], u.get("remap_username_now_id")) for u in c["unblock"]]
check("remap: old id on no source -> normal unblock", ub == [("OLD", ["NEW"])], ub)
check("remap reported", c["remaps"] and c["remaps"][0]["new_id"] == "NEW" and c["remaps"][0]["old_ids"] == ["OLD"], c["remaps"])

# old id still listed by another source (under another name) -> stays blocked
st2 = site({"clankwall": {"seemamalang": "NEW", "ck2": "102"}, "levelsio": {"lv1": "201", "oldname": "OLD"},
            "b4ai": {"lv1": "201"}})
lists2 = {**lists, "levelsio": ["lv1", "oldname"], "b4ai": ["lv1", "oldname"]}
c = sync.compute(lists2, {}, bb_with(["OLD"], {"OLD": "seemamalang"}), caches, mb, NOW, site=st2, reasons={})
check("remap: old id still listed elsewhere -> not unblocked", c["unblock"] == [], c["unblock"])

# no published ids at all -> old behaviour: recorded username still listed protects the id
c = sync.compute(lists, {}, bb_with(["OLD"], {"OLD": "seemamalang"}), caches, mb, NOW, site={}, reasons={})
check("no site ids: username-still-listed protection kept", c["unblock"] == []
      and "NEW" not in {x["id"] for x in c["pending"]["clankwall"]}, (c["unblock"], c["pending"]))

# the user's own block is never unblocked, even as a remap old id
mb_old = {"members": [{"id": "OLD", "username": "seemamalang"}]}
c = sync.compute(lists, {}, bb_with([]), caches, mb_old, NOW, site=st, reasons={})
check("the user's own block never in unblock", all(u["id"] != "OLD" for u in c["unblock"]))
check("the user's own block never queued to block (same id)", all(x["id"] != "OLD" for k in sync.ORDER for x in c["pending"][k]))

# held suspended keeps hold: a held id from the site is not queued
state_held = {"skipped_blocks": [{"user_id": "NEW", "username": "seemamalang", "reason": "suspended", "held": True}]}
c = sync.compute(lists, state_held, bb_with([]), caches, mb, NOW, site=st, reasons={})
check("held suspended id not queued for block", all(x["id"] != "NEW" for k in sync.ORDER for x in c["pending"][k]))

# ---------- 2. Clankwall ids from ndjson fill names X lookups couldn't resolve ----------
lists = {"clankwall": ["susp1", "nf1", "ck2"], "levelsio": ["lv1"], "b4ai": ["lv1"]}
caches = {"clankwall": {"by_username": {"ck2": "102"}, "unresolved": ["susp1", "nf1"],
                        "unresolved_notes": {"susp1": "suspended", "nf1": "not_found"}},
          "levelsio": cache([("lv1", "201")]), "b4ai": cache([("lv1", "201")])}
c = sync.compute(lists, {}, bb_with([]), caches, mb, NOW, site={}, reasons={})
check("without site ids: unresolved clankwall names not pending",
      not ({"701", "702"} & {x["id"] for x in c["pending"]["clankwall"]}) and set(c["resolve"]) >= {"susp1", "nf1"},
      (c["pending"]["clankwall"], c["resolve"]))
st = site({"clankwall": {"susp1": "701", "nf1": "702", "ck2": "102"}})
c = sync.compute(lists, {}, bb_with([]), caches, mb, NOW, site=st, reasons={})
check("with Clankwall ndjson ids: those names become pending",
      sorted(x["id"] for x in c["pending"]["clankwall"]) == ["102", "701", "702"], c["pending"]["clankwall"])
check("with site ids: no username lookups needed for them", c["resolve_new"] == [], c["resolve_new"])

# ---------- 3. removed reasons are display only ----------
reasons = {"OLD": "appeal"}
c1 = sync.compute(lists={"clankwall": ["seemamalang", "ck2"], "levelsio": ["lv1"], "b4ai": ["lv1"]}, state={},
                  bb=bb_with(["OLD"], {"OLD": "seemamalang"}), caches={"clankwall": cache([("seemamalang", "OLD"), ("ck2", "102")]),
                  "levelsio": cache([("lv1", "201")]), "b4ai": cache([("lv1", "201")])}, mb=mb, now=NOW, site=st2, reasons={})
# (old id listed elsewhere -> kept) ; now old id on no source with reason appeal
stm = site({"clankwall": {"seemamalang": "NEW", "ck2": "102"}})
ca = {"clankwall": cache([("seemamalang", "OLD"), ("ck2", "102")]), "levelsio": cache([("lv1", "201")]), "b4ai": cache([("lv1", "201")])}
li = {"clankwall": ["seemamalang", "ck2"], "levelsio": ["lv1"], "b4ai": ["lv1"]}
a = sync.compute(li, {}, bb_with(["OLD"], {"OLD": "seemamalang"}), ca, mb, NOW, site=stm, reasons={})
b = sync.compute(li, {}, bb_with(["OLD"], {"OLD": "seemamalang"}), ca, mb, NOW, site=stm, reasons=reasons)
check("removed reason attached to unblock (display)", b["unblock"][0].get("removed_reason") == "appeal", b["unblock"])
check("removed reason does not change the unblock decision", [u["id"] for u in a["unblock"]] == [u["id"] for u in b["unblock"]])
check("reasons_breakdown text", sync.reasons_breakdown(["1", "2", "3"], {"1": "appeal", "2": "request", "3": "request"})
      == "appeal 1, request 2")

# ---------- 4. network-level: ndjson parsing, fallback, mirror ETag ----------
class Resp:
    def __init__(self, body, status=200, ctype="text/plain", etag=None):
        self.body, self.status = body, status
        self.headers = {"Content-Type": ctype}
        if etag:
            self.headers["ETag"] = etag
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False

NET, CALLS = {}, []
def fake_urlopen(req, timeout=0):
    inm = req.get_header("If-none-match")
    CALLS.append((req.full_url, inm))
    r = NET.get(req.full_url)
    if isinstance(r, Exception):
        raise r
    if isinstance(r, dict):   # etag-aware resource
        if inm and inm == r["etag"]:
            raise urllib.error.HTTPError(req.full_url, 304, "nm", {"ETag": r["etag"]}, None)
        return Resp(r["body"], ctype=r.get("ctype", "text/plain"), etag=r["etag"])
    return r
sync.urllib.request.urlopen = fake_urlopen

nd = b'{"id":"701","username":"susp1"}\n{"id":"702","username":"nf1"}\n{"id":"102","username":"ck2"}\n'
check("ndjson parser", sync.parse_site_ids_ndjson(nd) == {"susp1": "701", "nf1": "702", "ck2": "102"})
check("ndjson parser rejects html", sync.parse_site_ids_ndjson(b"<html>nope</html>") is None)

CWJ = sync.SOURCES["clankwall"]["ids_ndjson_url"]
NET[CWJ] = Resp(nd, ctype="application/x-ndjson")
m, info = sync.fetch_site_ids("clankwall", ["susp1", "nf1", "ck2"], None, {})
check("clankwall site ids from ndjson saved", m == {"susp1": "701", "nf1": "702", "ck2": "102"} and info["fresh"]
      and sync.site_id_map(sync.load_site_ids(), "clankwall") == m, info)
NET[CWJ] = urllib.error.HTTPError(CWJ, 503, "x", {}, None)
m, info = sync.fetch_site_ids("clankwall", ["susp1", "nf1", "ck2"], None, {})
check("clankwall ndjson fails: last good site ids kept", m == {"susp1": "701", "nf1": "702", "ck2": "102"}
      and info.get("stale") and not info["fresh"], info)
NET[CWJ] = Resp(b'{"id":"701","username":"susp1"}\n', ctype="application/x-ndjson")
m, info = sync.fetch_site_ids("clankwall", ["susp1", "nf1", "ck2"], None, {})
check("clankwall ndjson truncated (low coverage): last good kept", len(m) == 3 and not info["fresh"], info)

# mirror: b4ai usernames list asks with levelsio's current ETag
LVU = sync.SOURCES["levelsio"]["url"]; B4U = sync.SOURCES["b4ai"]["url"]
body = b"lv1\nlv2\nlv3\n"
NET[LVU] = {"body": body, "etag": '"L1"'}
NET[B4U] = {"body": body, "etag": '"L1"'}
meta = {}
names_lv, info_lv = sync.fetch_source("levelsio", meta)
CALLS.clear()
names_b4, info_b4 = sync.fetch_source("b4ai", meta, mirror={"key": "levelsio", "etag": info_lv.get("etag"),
                                                             "body": info_lv.get("body")})
check("mirror: b4ai sent If-None-Match = levelsio's ETag", CALLS == [(B4U, '"L1"')], CALLS)
check("mirror: 304 -> b4ai uses levelsio body, fresh, shared_from", names_b4 == ["lv1", "lv2", "lv3"] and info_b4["fresh"]
      and info_b4.get("shared_from") == "levelsio", info_b4)
check("mirror: b4ai local copy written", (TMP / "b4ai_usernames.txt").read_text().split() == ["lv1", "lv2", "lv3"])
# divergence: b4ai has a different ETag -> 200 with its own body
NET[B4U] = {"body": b"lv1\nlv2\nb4x\n", "etag": '"B9"'}
names_b4, info_b4 = sync.fetch_source("b4ai", meta, mirror={"key": "levelsio", "etag": '"L1"', "body": body})
check("mirror: diverged b4ai returns its own list", names_b4 == ["lv1", "lv2", "b4x"] and not info_b4.get("shared_from"), info_b4)
# b4ai error while mirroring -> last good kept
NET[B4U] = urllib.error.HTTPError(B4U, 500, "x", {}, None)
names_b4, info_b4 = sync.fetch_source("b4ai", meta, mirror={"key": "levelsio", "etag": '"L1"', "body": body})
check("mirror: b4ai 500 keeps last good copy", names_b4 == ["lv1", "lv2", "b4x"] and not info_b4["fresh"], info_b4)

# ids.txt mirror through seed capture
LVI = sync.SOURCES["levelsio"]["ids_url"]; B4I = sync.SOURCES["b4ai"]["ids_url"]
NET[LVI] = {"body": b"201\n202\n203\n", "etag": '"I1"'}
NET[B4I] = {"body": b"201\n202\n203\n", "etag": '"I1"'}
cap = {}
caches2 = {"levelsio": cache([]), "b4ai": cache([])}
sync.seed_ids_from_site("levelsio", ["lv1", "lv2", "lv3"], caches2, capture=cap)
CALLS.clear()
sync.seed_ids_from_site("b4ai", ["lv1", "lv2", "lv3"], caches2, capture=cap)
check("ids.txt mirror: b4ai seed got 304 and reused levelsio ids", CALLS == [(B4I, '"I1"')]
      and sync.cache_map(caches2["b4ai"]) == {"lv1": "201", "lv2": "202", "lv3": "203"}, (CALLS, caches2["b4ai"]))
CALLS.clear()
m, info = sync.fetch_site_ids("levelsio", ["lv1", "lv2", "lv3"], ["lv1", "lv2", "lv3"], {}, mirror_cache=cap)
m2, info2 = sync.fetch_site_ids("b4ai", ["lv1", "lv2", "lv3"], ["lv1", "lv2", "lv3"], {}, mirror_cache=cap)
check("ids.txt: site ids reuse the seed download (no new requests)", CALLS == [], CALLS)
check("ids.txt: both logical sources have site ids", m == {"lv1": "201", "lv2": "202", "lv3": "203"} and m2 == m, (m, m2))

# removed.json reasons
RJ = sync.SOURCES["levelsio"]["removed_json_url"]
rj = {"updated_at": "x", "total": 60, "accounts": [{"id": str(1000 + i), "username": f"u{i}", "reason": "appeal" if i < 10 else "request"}
                                                   for i in range(60)]}
NET[RJ] = Resp(json.dumps(rj).encode(), ctype="application/json")
r = sync.fetch_removed_reasons()
check("removed.json reasons loaded", len(r) == 60 and r["1000"] == "appeal" and r["1059"] == "request")
NET[RJ] = urllib.error.HTTPError(RJ, 500, "x", {}, None)
NET[sync.SOURCES["b4ai"]["removed_json_url"]] = urllib.error.HTTPError(RJ, 500, "x", {}, None)
r = sync.fetch_removed_reasons()
check("removed.json fails: last good reasons kept", len(r) == 60)

print(f"\nALL {ok} IDS CHECKS PASSED")
