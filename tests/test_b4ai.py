#!/usr/bin/env python3
"""Offline tests for the blockedforaireply.com ('b4ai') source. Synthetic data in a temp SLOP_BLOCK_DIR; no network, no X calls."""
import atexit, contextlib, io, json, os, shutil, sys, tempfile, urllib.error
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TMP = Path(tempfile.mkdtemp(prefix="slop-b4ai-test-"))
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("America/New_York"))
ok = 0
def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1

def cache(names_ids):
    return {"by_username": {n: i for n, i in names_ids}, "by_id": {i: n for n, i in names_ids}, "unresolved": []}

# ids: a1..a3 clankwall-only, l1..l3 levelsio+b4ai, b1..b2 b4ai-only (superset case), unresolved name 'newguy' b4ai-only
CK = [("ck1", "101"), ("ck2", "102"), ("ck3", "103")]
LV = [("lv1", "201"), ("lv2", "202"), ("lv3", "203")]
B4 = LV + [("b4only1", "301"), ("b4only2", "302")]
caches = {"clankwall": cache(CK), "levelsio": cache(LV), "b4ai": cache(B4)}
def lists(**over):
    d = {"clankwall": [n for n, _ in CK], "levelsio": [n for n, _ in LV], "b4ai": [n for n, _ in B4]}
    d.update(over)
    return d
def bb_with(ids, names=None):
    names = names or {}
    return {"ids": list(ids), "by_id": {i: {"username": names.get(i, "")} for i in ids}}
mb = {"members": [{"id": "999", "username": "users_own_block"}]}

# 1. config
check("b4ai in ORDER and SOURCES", "b4ai" in sync.ORDER and sync.SOURCES["b4ai"]["url"] == "https://blockedforaireply.com/api/usernames.txt")
check("b4ai has ids + removed exports", sync.SOURCES["b4ai"]["ids_url"].endswith("/api/ids.txt")
      and sync.SOURCES["b4ai"]["removed_url"].endswith("/api/removed-ids.txt"))
check("b4ai has its own files", sync.SOURCES["b4ai"]["file"] == "b4ai_usernames.txt" and sync.SOURCES["b4ai"]["cache"] == "b4ai_id_cache.json")

# 2. superset: b4ai-only accounts become pending, attributed to b4ai, no resolve needed (ids known)
c = sync.compute(lists(), {}, bb_with([]), caches, mb, NOW)
src = {k: [x["id"] for x in v] for k, v in c["pending"].items()}
check("pending attribution: ck/lv/b4ai", src == {"clankwall": ["101", "102", "103"], "levelsio": ["201", "202", "203"],
                                                  "b4ai": ["301", "302"]}, src)
check("b4ai pending carries source=b4ai", all(x["source"] == "b4ai" for x in c["pending"]["b4ai"]))
check("no username lookups when ids are known", c["resolve_new"] == [] and c["resolve"] == [], c["resolve"])

# 3. identical lists: b4ai adds nothing (an id already pending from levelsio is not processed twice)
same = lists(b4ai=[n for n, _ in LV])
c = sync.compute(same, {}, bb_with([]), caches, mb, NOW)
check("identical to levelsio: b4ai pending empty", c["pending"]["b4ai"] == [] and len(c["pending"]["levelsio"]) == 3)
check("union unchanged by identical b4ai", c["union_size"] == 6)

# 4. already bot-blocked / the user's own / held are not re-processed
c = sync.compute(lists(), {}, bb_with(["301"]), caches, mb, NOW)
check("bot-blocked b4ai account skipped", [x["id"] for x in c["pending"]["b4ai"]] == ["302"])
caches_my = dict(caches); caches_my["b4ai"] = cache(B4 + [("mine", "999")])
c = sync.compute(lists(b4ai=[n for n, _ in B4] + ["mine"]), {}, bb_with([]), caches_my, mb, NOW)
check("the user's own block (my_blocks) skipped", "999" not in {x["id"] for x in c["pending"]["b4ai"]})

# 5. username-only entries need resolving; once resolved (in the b4ai cache OR another cache) they are pending
c = sync.compute(lists(b4ai=[n for n, _ in B4] + ["newguy"]), {}, bb_with([]), caches, mb, NOW)
check("unknown b4ai name goes to resolve", c["resolve"] == ["newguy"] and c["resolve_new"] == ["newguy"], c["resolve"])
c2 = {**caches, "levelsio": cache(LV + [("newguy", "401")])}
c = sync.compute(lists(b4ai=[n for n, _ in B4] + ["newguy"]), {}, bb_with([]), c2, mb, NOW)
check("id resolved via another source's cache: no second lookup", c["resolve_new"] == [] and "401" in {x["id"] for x in c["pending"]["b4ai"]})

# 6. unblocks: only bot blocks, only when on NO current source
bot = ["101", "201", "301", "777", "888"]
names = {"101": "ck1", "201": "lv1", "301": "b4only1", "777": "gone1", "888": "gone2"}
# b4only1 dropped from b4ai (appeal) and on no other list -> unblocked; 201 dropped from b4ai but still on levelsio -> stays
c = sync.compute(lists(b4ai=[n for n, _ in B4 if n != "b4only1" and n != "lv1"]), {}, bb_with(bot, names), caches, mb, NOW)
ub = {u["id"] for u in c["unblock"]}
check("dropped from b4ai only: unblocked iff on no other source", "301" in ub and "201" not in ub and "101" not in ub, ub)
check("ids never on any list (bot blocks 777/888) also unblock (existing rule)", {"777", "888"} <= ub)
check("the user's own block never unblocked", "999" not in ub)
# an appeal-removed account that is on another source stays blocked
c = sync.compute(lists(b4ai=[], levelsio=[n for n, _ in LV]), {}, bb_with(["201"], {"201": "lv1"}), caches, mb, NOW)
check("empty b4ai list (list present) with 201 still on levelsio: no unblock", c["unblock"] == [])
# b4ai unavailable with no good copy -> have_all False -> no unblocks at all
c = sync.compute({"clankwall": [n for n, _ in CK], "levelsio": [n for n, _ in LV], "b4ai": None}, {}, bb_with(["777"], {"777": "gone"}),
                 caches, mb, NOW)
check("no good b4ai copy: unblocks suspended", c["have_all"] is False and c["unblock"] == [])

# 7. fetch_source with a mocked network: failure keeps last good copy; shrink guard; removed-ids corroboration
class Resp:
    def __init__(self, body, status=200, ctype="text/plain", etag='"e1"'):
        self.body, self.status = body, status
        self.headers = {"Content-Type": ctype, "ETag": etag}
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False
NET = {}
def fake_urlopen(req, timeout=0):
    r = NET[req.full_url]
    if isinstance(r, Exception):
        raise r
    return r
sync.urllib.request.urlopen = fake_urlopen
def http_text_stub(url, timeout=30):
    r = NET[url]
    if isinstance(r, Exception):
        raise r
    return r.body.decode()
sync.http_text = http_text_stub

names_big = [f"user{i}" for i in range(100)]
(TMP / "b4ai_usernames.txt").write_text("\n".join(names_big) + "\n")
cache_big = cache([(n, str(5000 + i)) for i, n in enumerate(names_big)])
sync.dump("b4ai_id_cache.json", cache_big)
U = sync.SOURCES["b4ai"]["url"]; R = sync.SOURCES["b4ai"]["removed_url"]

meta = {}
NET[U] = urllib.error.HTTPError(U, 404, "nf", {}, None)
got, info = sync.fetch_source("b4ai", meta)
check("404: last good copy kept, not fresh, fail streak counted", got == names_big and not info["fresh"] and info["held"]
      and meta["b4ai"]["fail_streak"] == 1, info)
NET[U] = Resp(b"<!doctype html><html>nope</html>", ctype="text/html")
got, info = sync.fetch_source("b4ai", meta)
check("HTML body: held", got == names_big and not info["fresh"] and meta["b4ai"]["fail_streak"] == 2, info)
NET[U] = OSError("boom")
got, info = sync.fetch_source("b4ai", meta)
check("network error: held", got == names_big and not info["fresh"] and meta["b4ai"]["fail_streak"] == 3, info)
check("failed fetch never rewrote the local copy", (TMP / "b4ai_usernames.txt").read_text().split() == names_big)

# 30% shrink, removed list does NOT cover the dropped ids -> held
small = names_big[:70]
NET[U] = Resp(("\n".join(small) + "\n").encode())
NET[R] = Resp(("\n".join(str(9000 + i) for i in range(60)) + "\n").encode())
got, info = sync.fetch_source("b4ai", meta)
check("shrink >20% not corroborated: last good copy kept", got == names_big and not info["fresh"] and "shrunk" in info["reason"], info)
# removed list covers the dropped ids (>=85%) -> accepted
dropped_ids = [str(5000 + i) for i in range(70, 100)]
NET[R] = Resp(("\n".join(dropped_ids + [str(9000 + i) for i in range(40)]) + "\n").encode())
got, info = sync.fetch_source("b4ai", meta)
check("shrink confirmed by b4ai removed-ids: accepted", got == small and info["fresh"] and "note" in info
      and "blockedforaireply.com" in info["note"], info)
check("accepted shrink recorded + local copy updated", meta["b4ai"]["last_shrink_accepted"]["to"] == 70
      and (TMP / "b4ai_usernames.txt").read_text().split() == small)

# 8. summary text lists all sizes and the new source
counts = {"clankwall": 785, "levelsio": 2416, "b4ai": 2416}
t = sync._sizes_line(counts, {"clankwall": 785, "levelsio": 2378}, 2379)
check("sizes line lists b4ai", "blockedforaireply.com 2,416" in t and "levelsio 2,416" in t and "Clankwall 785" in t, t)
check("sizes line handles old summary counts without b4ai", "was 785, 2,378, new" in t, t)
t = sync._sizes_line(counts, counts, 2379)
check("sizes line: no 'was' when unchanged", "was" not in t, t)
t = sync._still_line({"clankwall": 0, "levelsio": 16, "b4ai": 5})
check("still-to-block line names every source", "16 from levelsio's list" in t and "5 from blockedforaireply.com" in t and "0 from Clankwall" in t, t)
print(f"\nALL {ok} B4AI CHECKS PASSED")
