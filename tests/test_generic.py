#!/usr/bin/env python3
"""Offline tests for what makes the kit generic: config.json, toggleable sources, init + my_blocks seeding, watch lists,
timezone, and the safety rules that depend on them. Synthetic data, no network, no X calls."""
import atexit, contextlib, io, json, os, re, shutil, sys, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fixture  # noqa
_TEMP_DIRS = []
atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in _TEMP_DIRS])
def _mkd(prefix):
    p = Path(tempfile.mkdtemp(prefix=prefix))
    _TEMP_DIRS.append(p)
    return p
TMP = _mkd("slop-generic-test-")
fixture.build(TMP)
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
os.environ.pop("SLOP_MODE", None)
import sync  # noqa

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 9, 8, 7, tzinfo=ET)
ok = 0
def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1

def use(d, **cfg):
    """Point the kit at data dir d, optionally rewriting config.json first."""
    sync.DIR = Path(d)
    if cfg:
        p = Path(d) / "config.json"
        c = json.loads(p.read_text()) if p.exists() else {}
        c.update(cfg)
        p.write_text(json.dumps(c))
    sync.configure()

def run(*args):
    buf, old = io.StringIO(), sys.argv
    sys.argv = ["sync.py", *args]
    try:
        with contextlib.redirect_stdout(buf):
            sync.main()
    finally:
        sys.argv = old
    return buf.getvalue().strip()

def run_exit(*args):
    try:
        return 0, run(*args)
    except SystemExit as e:
        return e.code, ""

def cache(pairs):
    return {"by_username": dict(pairs), "by_id": {i: n for n, i in pairs}, "unresolved": []}
def bb_with(recs):
    return {"ids": list(recs), "by_id": {i: dict(r) for i, r in recs.items()}}

check("fixture cap policy matches sync.CAP_POLICY", fixture.CAP_POLICY == sync.CAP_POLICY)

# ---------- 1. config.json ----------
check("fixture config loaded: user id, tz, two sources", sync.ME_ID == "42" and sync.TZ.key == "America/New_York"
      and sync.ORDER == ("clankwall", "b4ai"))
empty = _mkd("slop-empty-")
use(empty)
check("no config.json: defaults (all sources, daily, no user id)", sync.ORDER == sync.ALL_SOURCES and sync.ME_ID == ""
      and sync.mode_of() == "daily" and sync.CONFIG["watch_lists"] == [])
code, out = run_exit("plan")
check("plan refuses to run without x_user_id (exit 2, no network)", code == 2 and out == "")
(empty / "config.json").write_text(json.dumps({
    "x_user_id": "not-a-number", "timezone": "Nowhere/Land", "schedule_mode": "hourly", "sources": "yes",
    "watch_lists": ["123", {"id": 456, "label": "L"}, {"id": "abc"}, "123", None]}))
use(empty)
check("bad config values fall back safely", sync.ME_ID == "" and sync.CONFIG["schedule_mode"] == "daily"
      and sync.ORDER == sync.ALL_SOURCES and [w["id"] for w in sync.CONFIG["watch_lists"]] == ["123", "456"], sync.CONFIG)
check("bad timezone falls back to a valid zone", isinstance(sync.TZ, ZoneInfo))
(empty / "config.json").write_text("{not json")
use(empty)
code, _ = run_exit("plan")
check("corrupt config.json: plan refuses", code == 2 and "unreadable" in (sync.config_problem()))
(empty / "config.json").write_text(json.dumps({"x_user_id": "42", "sources": {"clankwall": False, "b4ai": False}}))
use(empty)
check("no sources enabled: plan refuses", run_exit("plan")[0] == 2 and "no sources" in sync.config_problem())
d = sync.compute({}, {}, bb_with({"9": {"username": "x"}}), {}, {"members": []}, NOW)
check("no sources: never any unblock", d["unblock"] == [] and d["have_all"] is False)
# legacy levelsio config and CLI alias compatibility
(empty / "config.json").write_text(json.dumps({"x_user_id": "42", "sources": {"clankwall": True, "levelsio": True, "b4ai": False}}))
use(empty)
check("legacy levelsio=true,b4ai=false keeps b4ai enabled", sync.ORDER == ("clankwall", "b4ai"), sync.ORDER)
(empty / "config.json").write_text(json.dumps({"x_user_id": "42", "sources": {"clankwall": True, "levelsio": False, "b4ai": False}}))
use(empty)
check("legacy levelsio=false,b4ai=false disables b4ai", sync.ORDER == ("clankwall",), sync.ORDER)
run("config", "--sources", "clankwall,levelsio")
use(empty)
check("CLI --sources clankwall,levelsio aliases cleanly to clankwall+b4ai", sync.ORDER == ("clankwall", "b4ai"), sync.ORDER)

# ---------- 2. toggleable sources ----------
use(TMP, sources={"clankwall": True, "b4ai": False})
check("only clankwall enabled", sync.ORDER == ("clankwall",))
st, bb, caches, mb = sync.load_all()
check("load_all loads only enabled sources", list(caches) == ["clankwall"])
fetched = []
def fake_fetch(key, meta, mirror=None):
    fetched.append(key)
    names = sync.read_names(key)
    return names, {"fresh": True, "held": False, "reason": "ok", "count": len(names or [])}
sync.fetch_source = fake_fetch
sync.seed_ids_from_site = lambda *a, **k: 0
sync.http_get = lambda *a, **k: (0, {}, None)
sync.now_et = lambda: NOW
# make some of every source pending
bbd = json.loads((TMP / "blocked_by_bot.json").read_text())
for i in ("1000", "1001", "2000", "2001"):
    bbd["ids"].remove(i); bbd["by_id"].pop(i)
(TMP / "blocked_by_bot.json").write_text(json.dumps(bbd))
p = json.loads(run("plan"))
check("plan only fetches enabled sources", fetched == ["clankwall"] and list(p["sources"]) == ["clankwall"], (fetched, p["sources"]))
check("plan blocks only from enabled sources", {b["id"] for b in p["block"]} == {"1000", "1001"} and p["x_user_id"] == "42", p["block"])
# disabled-source blocks stay blocked even though no enabled list has them
st, bb, caches, mb = sync.load_all()
lists = {"clankwall": sync.read_names("clankwall")}
bb_x = bb_with({"2000": {"username": "lv_user0", "sources": ["levelsio"]},
                "2001": {"username": "lv_user1", "source_list": "levelsio_blocked_for_ai_reply"},
                "1000": {"username": "ck_user0", "sources": ["clankwall"]},
                "88": {"username": "legacy_no_sources"},
                "89": {"username": "multi", "sources": ["levelsio", "clankwall"]}})
c = sync.compute(lists, st, bb_x, caches, mb, NOW)
ub = {u["id"] for u in c["unblock"]}
check("blocked via legacy levelsio (now-disabled b4ai): stays blocked", "2000" not in ub and "2001" not in ub, ub)
check("blocked via an enabled source and still listed: stays", "1000" not in ub)
check("legacy record without sources stays blocked when any source is disabled", "88" not in ub, ub)
check("multi-source record with a disabled source stays blocked", "89" not in ub, ub)
c = sync.compute({"clankwall": None}, st, bb_x, caches, mb, NOW)
check("enabled source without a good copy: no unblocks", c["unblock"] == [] and c["have_all"] is False)
use(TMP, sources={"clankwall": True, "b4ai": True})
check("clankwall + b4ai", sync.ORDER == ("clankwall", "b4ai"))
t = sync._still_line({"clankwall": 3, "b4ai": 1})
check("still-to-block line for two sources", t == "Still to block: 3 from Clankwall and 1 from Blocked for AI Reply.", t)
use(TMP, sources={"clankwall": False, "b4ai": True})
check("still-to-block line for one source", sync._still_line({"b4ai": 2}) == "Still to block: 2 from Blocked for AI Reply.")
use(TMP, sources={"clankwall": True, "b4ai": True})

# ---------- 3. the user's own accounts are never touched ----------
lists3 = {"clankwall": ["me_acct", "ck1"], "b4ai": ["lv1", "lv_mine"]}
caches3 = {"clankwall": cache([("me_acct", "42"), ("ck1", "101")]), "b4ai": cache([("lv1", "201"), ("lv_mine", "7777")])}
mb3 = {"members": [{"id": "7777", "username": "lv_mine"}]}
c = sync.compute(lists3, {}, bb_with({}), caches3, mb3, NOW)
queued = {x["id"] for k in sync.ORDER for x in c["pending"][k]}
check("own X id and seeded existing blocks are never queued for blocking", queued == {"101", "201"}, queued)
c = sync.compute({"clankwall": ["ck1"], "b4ai": ["lv1"]}, {}, bb_with({"42": {"username": "me"}, "7777": {"username": "lv_mine"}}),
                 caches3, mb3, NOW)
check("own id and personal block are never unblocked even if present in blocked_by_bot",
      all(u["id"] not in ("42", "7777") for u in c["unblock"]), c["unblock"])
# no seeded blocks (my_blocks empty): only blocked_by_bot is eligible for unblock
c = sync.compute({"clankwall": ["ck1"], "b4ai": ["lv1"]}, {}, bb_with({"555": {"username": "was_listed"}}),
                 caches3, {"members": []}, NOW)
check("empty my_blocks: unblock candidates are exactly blocked_by_bot ids", [u["id"] for u in c["unblock"]] == ["555"], c["unblock"])

# ---------- 4. init ----------
fresh = _mkd("slop-init-") / "nested" / "data"
use(fresh)
out = json.loads(run("init", "--x-user-id", "42", "--timezone", "America/Chicago"))
check("init creates dir, config and empty state files", out["ok"] and (fresh / "config.json").exists()
      and json.loads((fresh / "blocked_by_bot.json").read_text())["ids"] == []
      and json.loads((fresh / "blocked_by_bot.json").read_text())["by_id"] == {}
      and json.loads((fresh / "blocked_by_bot.json").read_text()).get("x_user_id") == "42"
      and json.loads((fresh / "state.json").read_text()).get("x_user_id") == "42" and out["needs"] is None, out)
check("init without a file: my_blocks starts empty", json.loads((fresh / "my_blocks.json").read_text())["members"] == [] and out["my_blocks"] == 0)
check("init wrote the config the kit reads", sync.ME_ID == "42" and sync.TZ.key == "America/Chicago" and sync.ORDER == sync.ALL_SOURCES)
f1 = fresh / "b1.txt"; f1.write_text("111\n222 bob\n\n# c\n42\nabc\n")
f2 = fresh / "b2.json"; f2.write_text(json.dumps({"data": [{"id": "333", "username": "carl"}, {"id": "111", "username": "dup"}], "meta": {"next_token": "x"}}))
f3 = fresh / "b3.json"; f3.write_text(json.dumps({"content": [{"type": "text", "text": json.dumps({"data": [{"id": "444", "username": "dee"}]})}]}))
f4 = fresh / "b4.json"; f4.write_text(json.dumps(["555", 666, {"id": "777"}]))
for f in (f1, f2, f3, f4):
    run("init", "--my-blocks", str(f))
mem = {m["id"]: m["username"] for m in json.loads((fresh / "my_blocks.json").read_text())["members"]}
check("my_blocks seeded from txt / data[] / MCP-wrapped / id list", set(mem) == {"111", "222", "333", "444", "555", "666", "777"}, mem)
check("own id and junk lines are not seeded; usernames kept", "42" not in mem and mem["222"] == "bob" and mem["333"] == "carl")
n = len(mem)
run("init", "--my-blocks", str(f1))
check("re-running init is idempotent", len(json.loads((fresh / "my_blocks.json").read_text())["members"]) == n)
bbf = {"ids": ["9"], "by_id": {"9": {"username": "z"}}}
(fresh / "blocked_by_bot.json").write_text(json.dumps(bbf))
(fresh / "state.json").write_text(json.dumps({"cap": 30}))
run("init")
check("re-running init never overwrites blocked_by_bot, state or my_blocks",
      json.loads((fresh / "blocked_by_bot.json").read_text()) == bbf and json.loads((fresh / "state.json").read_text()) == {"cap": 30}
      and len(json.loads((fresh / "my_blocks.json").read_text())["members"]) == n)
check("init --my-blocks with a missing file exits", run_exit("init", "--my-blocks", str(fresh / "nope"))[0] not in (0, None))
run("init", "--sources", "levelsio,b4ai", "--mode", "allday", "--watch-list", "123:Some list")
check("init flags update config (deduping legacy levelsio alias)", sync.ORDER == ("b4ai",) and sync.mode_of() == "allday"
      and sync.CONFIG["watch_lists"] == [{"id": "123", "label": "Some list"}], sync.CONFIG)
check("bad flag values exit", run_exit("config", "--mode", "weekly")[0] not in (0, None)
      and run_exit("config", "--x-user-id", "abc")[0] not in (0, None) and run_exit("config", "--sources", "nope")[0] not in (0, None))
check("config prints without writing", json.loads(run("config"))["x_user_id"] == "42")
run("config", "--sources", "all", "--clear-watch-lists", "--mode", "daily")
check("config --sources all / --clear-watch-lists", sync.ORDER == sync.ALL_SOURCES and sync.CONFIG["watch_lists"] == [])
check("init saves the box timezone when none given", bool(json.loads((fresh / "config.json").read_text())["timezone"]))

# ---------- 5. watch-only lists ----------
use(TMP)
st = {}
sync.CONFIG["watch_lists"] = [{"id": "900", "label": "Watched list"}]
check("watch due when never checked", sync.watch_due_ids({}, NOW) == ["900"])
check("watch not due right after a check", sync.watch_due_ids({"watch_lists": {"900": {"last_checked_at": sync.iso(NOW)}}}, NOW) == [])
n1 = sync.record_watch(st, {"lists": {"900": {"members": 1000}}}, sync.iso(NOW))
check("first reading: recorded, no note", n1 == [] and st["watch_lists"]["900"]["members"] == 1000)
n2 = sync.record_watch(st, {"lists": {"900": {"members": 1010}}}, sync.iso(NOW))
check("small move: no note", n2 == [])
n3 = sync.record_watch(st, {"lists": {"900": {"members": 1200}}}, sync.iso(NOW))
check("big move: one note naming the list", len(n3) == 1 and "Watched list" in n3[0] and "1,010 to 1,200" in n3[0], n3)
sync.record_watch(st, {"lists": {"900": {"status": "private"}}}, sync.iso(NOW))
n4 = sync.record_watch(st, {"lists": {"900": {"members": 1200}}}, sync.iso(NOW))
check("private then readable: one note", len(n4) == 1 and "readable again" in n4[0], n4)
check("unknown list ids are ignored", sync.record_watch(st, {"lists": {"777": {"members": 5}}}, sync.iso(NOW)) == [] and "777" not in st["watch_lists"])
check("watch never touches blocks", "blocked_by_bot" not in json.dumps(st))
check("no watch lists configured: nothing due", (setattr(sync, "CONFIG", {**sync.CONFIG, "watch_lists": []}) or sync.watch_due_ids({}, NOW)) == [])
use(TMP)
stx = json.loads((TMP / "state.json").read_text()); stx["watch_lists"]["900"]["last_checked_at"] = "2026-11-01T08:00:00-05:00"
(TMP / "state.json").write_text(json.dumps(stx))
p = json.loads(run("plan"))
check("plan reports due watch list ids", p["watch_due"] == ["900"] and p["skip"] is False, p["watch_due"])

# ---------- 6. timezone in messages ----------
check("human() uses the configured zone's abbreviation", sync.human(NOW).endswith("EST"), sync.human(NOW))
use(TMP, timezone="UTC")
check("human() in UTC", sync.human(NOW).endswith("UTC") and "1:07 PM" in sync.human(NOW), sync.human(NOW))
use(TMP, timezone="America/New_York")

# ---------- 7. first-sync announcement, once ----------
sync_dir = _mkd("slop-first-")
fixture.build(sync_dir)
stf = json.loads((sync_dir / "state.json").read_text())
for r_ in stf["skipped_blocks"]:
    r_["last_rechecked_at"] = "2026-12-10T08:00:00-05:00"      # nothing due for a recheck
cf = json.loads((sync_dir / "clankwall_id_cache.json").read_text())
cf["unresolved_checked_at"] = {n: "2026-12-10T08:00:00-05:00" for n in cf["unresolved"]}
(sync_dir / "clankwall_id_cache.json").write_text(json.dumps(cf))
(sync_dir / "state.json").write_text(json.dumps(stf))
use(sync_dir)
clock = [datetime(2026, 12, 10, 8, 7, tzinfo=ET)]
sync.now_et = lambda: clock[0]
(sync_dir / "res.json").write_text("{}")
out = run("commit", str(sync_dir / "res.json"), "--run-id", "20261210")
msg = run("commit", "--finalize", "--run-id", "20261210")
check("fully synced install: one 'fully synced' message", "fully synced" in msg and "651 accounts" in msg, msg)
clock[0] = datetime(2026, 12, 11, 8, 7, tzinfo=ET)
run("commit", str(sync_dir / "res.json"), "--run-id", "20261211")
check("...and not again the next day", run("commit", "--finalize", "--run-id", "20261211") == "quiet")

# ---------- 8. nothing personal shipped ----------
bad = re.compile("|".join(["tyl" + "er", "2296" + "06592", "kale" + "pail", "slop-" + "monitor", "scob" + "le", "mulr" + "oy", "veefight" + "clip",
                           "dillon", "Ecosystem"]), re.I)
hits = []
for f in HERE.parent.rglob("*"):
    if (f.is_file() and not ({".git", ".build", "__pycache__", "release-out"} & set(f.parts))
            and f.name != "test_generic.py" and f.suffix in (".py", ".md", ".sh", ".json", "")):
        for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            if bad.search(line):
                hits.append(f"{f.relative_to(HERE.parent)}:{i}")
check("no personal ids, names or paths in the kit", not hits, hits[:5])
check("no hard-coded user id in sync.py", not re.search(r"\b\d{15,20}\b", (HERE.parent / "sync.py").read_text()))

print(f"\nALL {ok} GENERIC CHECKS PASSED")
