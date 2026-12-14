#!/usr/bin/env python3
"""Offline tests for the all-day (15-minute fires) design. Uses a synthetic data dir (SLOP_BLOCK_DIR); no network,
no X calls: list fetches are served from the files, the clock is faked."""
import atexit, contextlib, io, json, os, shutil, sys, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fixture  # noqa
TMP = Path(tempfile.mkdtemp(prefix="slop-test-"))
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
fixture.build(TMP)
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
os.environ["SLOP_MODE"] = "allday"   # this file tests the 15-minute all-day design
import sync  # noqa

def make_backlog(dirpath, n=400):
    """Remove the last n list-member ids from blocked_by_bot.json so they are pending again."""
    st_, bb_ = json.loads((dirpath / "state.json").read_text()), json.loads((dirpath / "blocked_by_bot.json").read_text())
    union = set()
    for k in sync.ORDER:
        union |= set(sync.cache_map(json.loads((dirpath / sync.SOURCES[k]["cache"]).read_text())).values())
    drop = [i for i in bb_["ids"] if str(i) in union][-n:]
    ds = set(map(str, drop))
    bb_["ids"] = [i for i in bb_["ids"] if str(i) not in ds]
    for i in ds:
        bb_.get("by_id", {}).pop(i, None)
    (dirpath / "blocked_by_bot.json").write_text(json.dumps(bb_))
    st_.setdefault("sync", {})["runs"] = {}
    st_["sync"].pop("last_round", None)
    (dirpath / "state.json").write_text(json.dumps(st_))
    return len(ds)

make_backlog(TMP)

TZ = ZoneInfo("America/New_York")
CLOCK = [datetime(2026, 12, 6, 10, 0, 0, tzinfo=TZ)]
sync.now_et = lambda: CLOCK[0]
def fake_fetch(key, meta, mirror=None):
    names = sync.read_names(key)
    return names, {"fresh": True, "held": False, "reason": "ok", "count": len(names or [])}
sync.fetch_source = fake_fetch
sync.seed_ids_from_site = lambda *a, **k: 0
sync.http_get = lambda *a, **k: (0, {}, None)   # no network: ids exports 'unreadable' -> last good site ids

def at(h, m, s=0, day=6):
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

def plan(rid="20261206"):
    return json.loads(run("plan", "--run-id", rid))

def commit(plan_out, rid="20261206", first_write=None, fail_after=None, err=None, extra=None):
    items = [{"action": "unblock", **u} for u in plan_out["unblock"]] + \
            [{"action": "block", **b} for b in plan_out["block"]]
    writes = []
    for i, it in enumerate(items):
        if fail_after is not None and i >= fail_after:
            writes.append({**it, "status": "error", "http_status": 429, "error": err})
            break
        writes.append({**it, "status": "ok"})
    res = {"writes": writes, "stopped_reason": "429" if fail_after is not None else None}
    if first_write:
        res["first_write_at"] = first_write.isoformat()
    if extra:
        res.update(extra)
    p = TMP / "res.json"
    p.write_text(json.dumps(res))
    return run("commit", str(p), "--run-id", rid)

def state():
    return json.loads((TMP / "state.json").read_text())

def mark_all_blocked_except(keep):
    """Simulate a mostly-finished backlog: mark every pending id except `keep` as already blocked."""
    st, bb, caches, mb = sync.load_all()
    lists = {k: sync.read_names(k) for k in sync.ORDER}
    c = sync.compute(lists, st, bb, caches, mb, sync.now_et())
    pend = [x for k in sync.ORDER for x in c["pending"][k]]
    for p_ in pend[keep:]:
        bb["ids"].append(p_["id"]); bb["by_id"][p_["id"]] = {"username": p_["username"]}
    sync.dump("blocked_by_bot.json", bb)
    return len(pend)

ok = 0
def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1

# ---- 0. clear any live last_round so tests start clean; keep today's real data otherwise
st = state(); st["sync"].pop("last_round", None); st["cap"] = 45; sync.dump("state.json", st)

# ---- 1. normal round
at(10, 0)
p = plan()
check("normal: not skipped", p["skip"] is False and p["round"] == 1 and not p["finalize_now"], p)
check("normal: <= cap writes", 0 < len(p["block"]) + len(p["unblock"]) <= 45)
fw = datetime(2026, 12, 6, 10, 0, 30, tzinfo=TZ)
at(10, 2)
out = commit(p, first_write=fw)
check("normal: commit quiet", out == "quiet", out)
rr = state()["sync"]["runs"]["20261206"]
check("normal: run record", rr["rounds"] == 1 and rr["blocks"] == len(p["block"]) and not rr["done"] and rr["first_round_at"])

# ---- 2. window not reset: skip / wait_s
at(10, 5)
q = plan()
check("window open >=3min: skip, no wait_s", q["skip"] and q["reason"] == "window_open" and "wait_s" not in q and q["next_in_s"] > 180, q)
check("window skip printed no lists", q["block"] == [] and q["unblock"] == [])
at(10, 14)
q = plan()
check("window <3min: wait_s", q["skip"] and 0 < q["wait_s"] < 180, q)
at(10, 15, 40)
q = plan()
check("window clear: runs again", q["skip"] is False and q["round"] == 2, q)

# ---- 3. plain window 429: continues, day not done
fw2 = datetime(2026, 12, 6, 10, 15, 50, tzinfo=TZ)
reset_utc = "2026-12-06T15:21:00Z"   # 10:21 ET: ~5 min away
body = ('ConnectorError: {"detail":"Rate limit exceeded: the per-user limit of 50 requests per 15 minutes for this tool has '
        f'been reached (0 requests remaining), so this call was not run. The limit resets at {reset_utc} (in 300 seconds).",'
        '"limit":50,"limit_scope":"user","limit_window":"15m","remaining":0,"status":429,"title":"Too Many Requests"}')
at(10, 17)
out = commit(q, first_write=fw2, fail_after=20, err=body)
check("window 429: quiet, not finalize_now", out == "quiet", out)
st = state(); rr = st["sync"]["runs"]["20261206"]
check("window 429: day not done; cap halved", not rr["done"] and st["cap"] == 22 and rr["rate_hits"] == 1 and rr["errors"] == 0, (st["cap"], rr))
check("window 429: streak not counted (ok writes)", st["sync"].get("fresh429_streak", 0) == 0)
at(10, 18)
q = plan()
check("after 429: skip until reset", q["skip"] and q["reason"] == "window_open" and q["next_in_s"] > 100, q)
at(10, 31)
q = plan()
check("after 429: continues next window", q["skip"] is False and q["round"] == 3 and q["cap"] == 22, q)

# ---- 4a. hard limit: reset far away
far = "2026-12-06T22:00:00Z"
body_far = body.replace(reset_utc, far).replace("(in 300 seconds)", "(in 24000 seconds)")
at(10, 33)
out = commit(q, first_write=datetime(2026, 12, 6, 10, 31, 20, tzinfo=TZ), fail_after=5, err=body_far)
check("hard (far reset): finalize_now", out.startswith("finalize_now (hard_limit)"), out)
rr = state()["sync"]["runs"]["20261206"]
check("hard: day marked done", rr["done"] and rr["done_reason"] == "hard_limit")
q = plan()
check("hard: plan skips + asks to finalize", q["skip"] and q["reason"] == "day_done" and q["finalize_now"] is True, q)
msg = run("commit", "--finalize", "--run-id", "20261206")
print("---- hard-limit summary ----\n" + msg + "\n----")
check("hard: summary text", "stopped for the day" in msg and "rounds between" in msg and "Still to block" in msg)
check("second finalize quiet", run("commit", "--finalize", "--run-id", "20261206") == "quiet")
q = plan()
check("after finalize: skip, no finalize_now", q["skip"] and not q["finalize_now"] and q.get("run_finalized"), q)

# ---- 4b. hard limit: two fresh-window 429s from the start
at(0, 5, day=7)
st = state(); st["sync"].pop("last_round", None); st["cap"] = 45; sync.dump("state.json", st)
p = plan("20261207")
check("new day starts after midnight", p["skip"] is False and p["round"] == 1 and p["finalize_stale"] is False, p)
body_w = body.replace(reset_utc, "2026-12-07T05:10:00Z")
at(0, 7, day=7)
out = commit(p, "20261207", first_write=datetime(2026, 12, 7, 0, 6, tzinfo=TZ), fail_after=0, err=body_w)
check("fresh 429 #1: continue", out == "quiet" and state()["sync"]["fresh429_streak"] == 1, (out, state()["sync"]["runs"]["20261207"].get("limit_note")))
at(0, 21, day=7)
p = plan("20261207")
check("fresh window again", p["skip"] is False, p)
body_w2 = body.replace(reset_utc, "2026-12-07T05:25:00Z")
at(0, 22, day=7)
out = commit(p, "20261207", first_write=datetime(2026, 12, 7, 0, 21, tzinfo=TZ), fail_after=0, err=body_w2)
check("fresh 429 #2: hard limit", out.startswith("finalize_now (hard_limit)"), out)
check("hard note names the reason", "in a row" in state()["sync"]["runs"]["20261207"]["limit_note"])
m = run("commit", "--finalize", "--run-id", "20261207")
check("fresh-429 day with 0 writes: summary quiet", m == "quiet", m)
# ---- 4c. non-15m limit_window text is hard too
rr_ = {"error": body.replace('"limit_window":"15m"', '"limit_window":"24h"')}
h, why = sync.hard_limit_signal([rr_], [], 0, True, {}, CLOCK[0], True)
check("limit_window 24h => hard", h, why)
h, why = sync.hard_limit_signal([{"error": "Too many requests: daily cap reached"}], [], 0, True, {}, CLOCK[0], True)
check("daily wording => hard", h, why)
h, why = sync.hard_limit_signal([{"error": body}], [sync.iso(CLOCK[0].replace(minute=25))], 10, True, {}, CLOCK[0], True)
check("plain window 429 => not hard", not h, why)

# ---- 5a. backlog done (via commit)
at(9, 0, day=8)
st = state(); st["sync"].pop("last_round", None); st["cap"] = 45; sync.dump("state.json", st)
total = mark_all_blocked_except(30)
p = plan("20261208")
check("backlog: round of the remaining 30", p["skip"] is False and len(p["block"]) + len(p["unblock"]) == 30 and not p["finalize_now"], len(p["block"]))
at(9, 2, day=8)
out = commit(p, "20261208", first_write=datetime(2026, 12, 8, 9, 0, 40, tzinfo=TZ))
check("backlog done: commit says finalize_now", out.startswith("finalize_now (backlog_done)"), out)
check("backlog done: day done", state()["sync"]["runs"]["20261208"]["done"])
q = plan("20261208")
check("backlog done: later fire skips cheaply", q["skip"] and q["reason"] == "day_done" and q["finalize_now"], q)
msg = run("commit", "--finalize", "--run-id", "20261208")
print("---- backlog-done summary ----\n" + msg + "\n----")
check("backlog done summary", "backlog is cleared" in msg and "Still to block" not in msg)
check("backlog done: second finalize quiet", run("commit", "--finalize", "--run-id", "20261208") == "quiet")
# ---- 5b. a later day with nothing to do and no rounds: quiet + marked done
at(0, 3, day=9)
# (a) first round of a day with only held/unresolved rechecks due still runs once (a resolve-only round)
q = plan("20261209")
check("rechecks due: day's first round runs, resolve only", q["skip"] is False and q["resolve"] and not q["block"] and not q["unblock"], q)
out = commit(q, "20261209")        # (resolve itself is exercised separately; here we just mark them rechecked)
st = state(); nowi = sync.iso(sync.now_et())
for r_ in st.get("skipped_blocks") or []: r_["last_rechecked_at"] = nowi
sync.dump("state.json", st)
for k_ in sync.ORDER:
    c_ = json.loads((TMP / sync.SOURCES[k_]["cache"]).read_text())
    c_["unresolved_checked_at"] = {n: nowi for n in c_.get("unresolved") or []}
    c_["last_rechecked_at"] = nowi
    sync.dump(sync.SOURCES[k_]["cache"], c_)
check("resolve-only round: commit says finalize_now backlog_done", out == "finalize_now (backlog_done)", out)
check("resolve-only day finalizes quietly", run("commit", "--finalize", "--run-id", "20261209") == "quiet")
at(0, 30, day=9)
st = state(); st["sync"].pop("last_round", None); st.setdefault("watch_lists", {})["900"] = {"last_checked_at": nowi}; sync.dump("state.json", st)
q = plan("20261213")
check("nothing to do: skip, quiet-finalized", q["skip"] and q["reason"] == "nothing_to_do" and not q["finalize_now"], q)
rr = state()["sync"]["runs"]["20261213"]
check("nothing to do: done+finalized", rr["done"] and rr["finalized"])
q = plan("20261213")
check("nothing to do: next fire day_done", q["skip"] and q["reason"] == "day_done" and not q["finalize_now"], q)

# ---- 6. late-day finalize with work pending (fresh day, restore backlog)
make_backlog(TMP)
st = state(); st["sync"]["runs"] = {k: v for k, v in st["sync"]["runs"].items() if k != "20261210"}; sync.dump("state.json", st)
st = state(); st["sync"].pop("last_round", None); st["cap"] = 45; sync.dump("state.json", st)
at(23, 30, day=10)
p = plan("20261210")
check("23:30 is not yet the last fire", p["skip"] is False and p["finalize_now"] is False, p)
at(23, 31, day=10)
commit(p, "20261210", first_write=datetime(2026, 12, 10, 23, 30, 30, tzinfo=TZ))
at(23, 45, 10, day=10)
q = plan("20261210")
check("23:45 window almost clear: wait_s and finalize_now", q["skip"] and q.get("wait_s") and q["finalize_now"], q)
at(23, 46, day=10)
q = plan("20261210")
check("23:46 last fire: round + finalize_now", q["skip"] is False and q["finalize_now"] is True, q)
at(23, 48, day=10)
out = commit(q, "20261210", first_write=datetime(2026, 12, 10, 23, 46, 20, tzinfo=TZ))
check("late commit says finalize_now", out.startswith("finalize_now (late_day)"), out)
check("late: day NOT marked done by commit", not state()["sync"]["runs"]["20261210"]["done"])
msg = run("commit", "--finalize", "--run-id", "20261210")
print("---- late-day summary ----\n" + msg + "\n----")
check("late summary", "ran out of day" in msg and "Still to block" in msg and "writes" in msg)
check("late: second finalize quiet", run("commit", "--finalize", "--run-id", "20261210") == "quiet")
# window_open + late with unfinalized day => skip but finalize_now (new unfinalized day)
st = state()
st["sync"]["runs"].pop("20261211", None); sync.dump("state.json", st)
at(10, 0, day=11); p = plan("20261211"); at(10, 1, day=11); commit(p, "20261211", first_write=datetime(2026, 12, 11, 10, 0, 20, tzinfo=TZ))
at(23, 41, day=11); q = plan("20261211")
check("late + window_open (>=3 min or not): skip but finalize_now", q["skip"] is False or q["finalize_now"], q)

# late fire while the window is still open (>=3 min): skip but still finalize
st = state(); st["sync"].pop("last_round", None); sync.dump("state.json", st)
at(23, 40, 5, day=14); p = plan("20261214")
check("23:40 counts as the last-fire window", p["finalize_now"] is True and p["skip"] is False, p)
at(23, 41, day=14); commit(p, "20261214", first_write=datetime(2026, 12, 14, 23, 40, 30, tzinfo=TZ))
at(23, 45, day=14); q = plan("20261214")
check("late + window open 10 min: skip AND finalize_now, no wait_s", q["skip"] and q["finalize_now"] and "wait_s" not in q and q["reason"] == "window_open", q)
check("that finalize prints a message", run("commit", "--finalize", "--run-id", "20261214") != "quiet")

# ---- 7. finalize-stale
at(0, 6, day=12)
q = plan("20261212")
check("new day sees stale day", q["finalize_stale"] is True, q)
msg = run("finalize-stale", "--run-id", "20261212")
print("---- finalize-stale ----\n" + msg + "\n----")
check("finalize-stale: summary for the earlier day",
      msg.startswith("Slop-block update for Fri Dec 11") and ("rounds" in msg or "round " in msg), msg[:80])
check("finalize-stale: second call quiet", run("finalize-stale", "--run-id", "20261212") == "quiet")
check("finalize-stale: no flag now", plan("20261212")["finalize_stale"] is False)

print(f"\nALL {ok} CHECKS PASSED (temp dir {TMP})")
