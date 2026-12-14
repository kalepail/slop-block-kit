#!/usr/bin/env python3
"""Offline tests for DAILY mode (one routine fire a day, one round per fire) and the resolve 429 guard.
Uses a synthetic data dir (SLOP_BLOCK_DIR); list fetches are served from its files; the clock is faked. No network, no X."""
import atexit, contextlib, io, json, os, shutil, sys, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fixture  # noqa
TMP = Path(tempfile.mkdtemp(prefix="slop-daily-test-"))
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
fixture.build(TMP)
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
os.environ.pop("SLOP_MODE", None)
import sync  # noqa

TZ = ZoneInfo("America/New_York")
CLOCK = [datetime(2026, 12, 8, 8, 7, tzinfo=TZ)]
sync.now_et = lambda: CLOCK[0]
def fake_fetch(key, meta, mirror=None):
    names = sync.read_names(key)
    return names, {"fresh": True, "held": False, "reason": "ok", "count": len(names or [])}
sync.fetch_source = fake_fetch
sync.seed_ids_from_site = lambda *a, **k: 0
sync.http_get = lambda *a, **k: (0, {}, None)   # no network: ids exports 'unreadable' -> last good site ids

def at(h, m, s=0, day=8):
    CLOCK[0] = datetime(2026, 12, day, h, m, s, tzinfo=TZ)

def run(*args):
    buf = io.StringIO()
    old = sys.argv
    sys.argv = ["sync.py", *args]
    try:
        with contextlib.redirect_stdout(buf):
            sync.main()
    finally:
        sys.argv = old
    return buf.getvalue().strip()

def plan(rid):
    return json.loads(run("plan", "--run-id", rid))

def commit(p, rid, fw=None):
    items = [{"action": "unblock", **u} for u in p["unblock"]] + [{"action": "block", **b} for b in p["block"]]
    res = {"writes": [{**it, "status": "ok"} for it in items]}
    if fw:
        res["first_write_at"] = fw.isoformat()
    (TMP / "res.json").write_text(json.dumps(res))
    return run("commit", str(TMP / "res.json"), "--run-id", rid)

def state():
    return json.loads((TMP / "state.json").read_text())

def put_state(st):
    (TMP / "state.json").write_text(json.dumps(st))

def make_backlog(n):
    bb_ = json.loads((TMP / "blocked_by_bot.json").read_text())
    union = set()
    for k in sync.ORDER:
        union |= set(sync.cache_map(json.loads((TMP / sync.SOURCES[k]["cache"]).read_text())).values())
    drop = [i for i in bb_["ids"] if str(i) in union][-n:]
    ds = set(map(str, drop))
    bb_["ids"] = [i for i in bb_["ids"] if str(i) not in ds]
    for i in ds:
        bb_.get("by_id", {}).pop(i, None)
    (TMP / "blocked_by_bot.json").write_text(json.dumps(bb_))
    return len(ds)

def pending_total():
    st, bb, caches, mb = sync.load_all()
    c = sync.compute({k: sync.read_names(k) for k in sync.ORDER}, st, bb, caches, mb, sync.now_et())
    return sum(len(c["pending"][k]) for k in sync.ORDER) + len(c["unblock"])

ok = 0
def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1

# ---- 0. mode default
def set_cfg(**kw):
    p = TMP / "config.json"
    c = json.loads(p.read_text()); c.update(kw); p.write_text(json.dumps(c)); sync.configure()
check("mode: fixture config is daily", sync.mode_of() == "daily")
set_cfg(schedule_mode="allday")
check("mode: config schedule_mode=allday honored", sync.mode_of() == "allday")
os.environ["SLOP_MODE"] = "daily"
check("mode: env SLOP_MODE overrides config", sync.mode_of() == "daily")
os.environ.pop("SLOP_MODE")
set_cfg(schedule_mode="weekly")
check("mode: unknown value falls back to daily", sync.mode_of() == "daily" and sync.CONFIG["schedule_mode"] == "daily")
set_cfg(schedule_mode="daily")

# ---- 1. reproduce Dec 7 -> Dec 8: daily run with work left, no finalize; next day
st = state(); st["sync"]["runs"] = {}; st["sync"].pop("last_round", None); st["cap"] = 32
put_state(st)
make_backlog(150)
at(8, 14, day=7)
p = plan("20261207")
check("Dec 7 daily: plan runs, mode daily", p["skip"] is False and p["mode"] == "daily", p)
at(8, 14, 30, day=7)
out = commit(p, "20261207", fw=datetime(2026, 12, 7, 8, 14, 10, tzinfo=TZ))
check("Dec 7 daily: commit says finalize_now (daily_run) even with backlog left", out == "finalize_now (daily_run)", out)
rr = state()["sync"]["runs"]["20261207"]
check("Dec 7 daily: day closed by commit", rr["done"] and rr["done_reason"] == "daily_run" and not rr["finalized"], rr)
# routine forgot to finalize on Dec 7 (the real bug). Next day:
at(8, 7, day=8)
q = plan("20261208")
check("Dec 8 daily: plan does NOT flag finalize_stale", q["finalize_stale"] is False and q["skip"] is False, q)
stale = run("finalize-stale", "--run-id", "20261208")
check("Dec 8 daily: finalize-stale is quiet (no stale Dec 7 report)", stale == "quiet", stale)
rr = state()["sync"]["runs"]["20261207"]
check("Dec 8 daily: Dec 7 record closed silently", rr["finalized"] and rr.get("finalized_silently") == "daily_mode_stale", rr)
at(8, 8, day=8)
out = commit(q, "20261208", fw=datetime(2026, 12, 8, 8, 7, 30, tzinfo=TZ))
check("Dec 8 daily: commit says finalize_now", out.startswith("finalize_now"), out)
msg = run("commit", "--finalize", "--run-id", "20261208")
print("---- Dec 8 daily summary ----\n" + msg + "\n----")
check("Dec 8 daily: one report, today's", msg.startswith("Slop-block update (Tue Dec 8") and "for Mon Dec 7" not in msg, msg[:60])
check("Dec 8 daily: no 'carries over' / 'ended before'", "carries over" not in msg and "ended before" not in msg, msg)
check("Dec 8 daily: says continue next daily run", "I'll continue with the rest on the next daily run." in msg, msg)
check("Dec 8 daily: ETA in daily runs, not 418/day pace", "daily run" in msg and "418" not in msg and "pace of recent full days" not in msg, msg)
cap_now = state()["cap"]
left = pending_total()
n = sync.rounds_to_clear(left, cap_now)
check("Dec 8 daily: ETA count = rounds of next cap", f"up to {cap_now} writes" in msg and f"about {n} more daily run" in msg, (msg, cap_now, left))
check("Dec 8 daily: second finalize quiet", run("commit", "--finalize", "--run-id", "20261208") == "quiet")
q = plan("20261208")
check("Dec 8 daily: re-fire same day skips (day_done), no finalize_now", q["skip"] and q["reason"] == "day_done" and not q["finalize_now"], q)

# ---- 2. daily run that clears the backlog
at(8, 7, day=9)
st = state(); st["sync"].pop("last_round", None); st["cap"] = 45; put_state(st)
# block all but 10 pending so this one daily run clears the backlog
st_, bb_, caches_, mb_ = sync.load_all()
c_ = sync.compute({k: sync.read_names(k) for k in sync.ORDER}, st_, bb_, caches_, mb_, sync.now_et())
for x in [x for k in sync.ORDER for x in c_["pending"][k]][10:]:
    bb_["ids"].append(x["id"]); bb_["by_id"][x["id"]] = {"username": x["username"]}
sync.dump("blocked_by_bot.json", bb_)
p = plan("20261209")
out = commit(p, "20261209", fw=datetime(2026, 12, 9, 8, 7, 20, tzinfo=TZ))
check("backlog cleared in daily run: finalize_now (backlog_done)", out == "finalize_now (backlog_done)", out)
msg = run("commit", "--finalize", "--run-id", "20261209")
check("backlog cleared: summary says cleared, no ETA", "backlog is cleared" in msg and "more daily run" not in msg, msg)

# ---- 3. daily mode: 15-min window still open (manual re-run) -> not skipped, writes trimmed
make_backlog(100)
at(8, 7, day=10)
st = state(); st["cap"] = 45
st["sync"]["last_round"] = {"window_start": "2026-12-10T08:00:00-05:00", "committed_at": "2026-12-10T08:01:00-05:00", "writes": 30}
put_state(st)
p = plan("20261210")
check("daily + window open: round still offered (not window_open skip)", p["skip"] is False and p.get("reason") != "window_open" and "wait_s" not in p, p)
check("daily + window open: writes trimmed to window remainder (15)", len(p["block"]) + len(p["unblock"]) == 15, len(p["block"]) + len(p["unblock"]))

# ---- 4. allday mode still works when switched on in config.json
set_cfg(schedule_mode="allday")
st = state(); st["sync"].pop("last_round", None); put_state(st)
at(8, 7, day=11)
p = plan("20261211")
check("allday via config: mode reported", p["mode"] == "allday", p)
out = commit(p, "20261211", fw=datetime(2026, 12, 11, 8, 7, 20, tzinfo=TZ))
check("allday via config: commit quiet while backlog remains", out == "quiet", out)
at(8, 7, day=12)
q = plan("20261212")
check("allday via config: next day flags stale", q["finalize_stale"] is True, q)
msg = run("finalize-stale", "--run-id", "20261212")
check("allday via config: stale report produced", msg.startswith("Slop-block update for Fri Dec 11"), msg[:60])
set_cfg(schedule_mode="daily")

# ---- 5. resolve: whole-lookup 429 records nothing
def cache_snapshot():
    return {k: (TMP / sync.SOURCES[k]["cache"]).read_text() for k in sync.ORDER}
held_before = json.dumps(state().get("skipped_blocks"))
before = cache_snapshot()
for name, payload in {
    "errors[] 429": {"errors": [{"title": "Too Many Requests", "detail": "Too Many Requests", "status": 429}], "requested": ["some_user"]},
    "top-level 429": {"status": 429, "error": "Rate limit exceeded", "requested": ["some_user"]},
    "MCP isError 429": {"isError": True, "content": [{"type": "text", "text": "Error: 429 Too Many Requests"}]},
}.items():
    (TMP / "lk.json").write_text(json.dumps(payload))
    r = json.loads(run("resolve", str(TMP / "lk.json")))
    check(f"resolve {name}: lookup_failed 429, retry true", r["ok"] is False and r["lookup_failed"] == "429" and r["retry"] is True, r)
check("resolve 429: caches unchanged", cache_snapshot() == before)
check("resolve 429: held records unchanged", json.dumps(state().get("skipped_blocks")) == held_before)
ok_payload = {"data": [{"id": "5001", "username": "ck_susp"}], "errors": [{"value": "ck_gone", "title": "Not Found Error", "detail": "Could not find user with usernames: [ck_gone]."}],
              "requested": ["ck_susp", "ck_gone"]}
(TMP / "lk.json").write_text(json.dumps(ok_payload))
r = json.loads(run("resolve", str(TMP / "lk.json")))
check("resolve normal per-name results: still processed", r["ok"] is True and r["resolved"] == 1 and r["unresolved"] == 1, r)

print(f"\nALL {ok} DAILY-MODE CHECKS PASSED (temp dir {TMP})")
