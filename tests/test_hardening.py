#!/usr/bin/env python3
"""Offline hardening regression tests for slop-block-kit v1.0.1.
Enforces zero live network access and covers every safety invariant: ownership protection,
account binding, atomic paired source snapshots, plan-bound commits, multi-source provenance,
strict parsing/HTTP 200/duplicate-ID guards, cumulative UTC rate limits + DST + reservations,
sustained 15-min shrink streaks, recycled-handle holds, and error classification."""
import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import fixture  # noqa: E402

TMP_ROOT = Path(tempfile.mkdtemp(prefix="slop-hardening-"))
atexit.register(lambda: shutil.rmtree(TMP_ROOT, ignore_errors=True))
TMP = TMP_ROOT / "main"
TMP.mkdir()
fixture.build(TMP)
os.environ["SLOP_BLOCK_DIR"] = str(TMP)
os.environ.pop("SLOP_MODE", None)
import sync  # noqa: E402


# Fail-fast offline guard: zero live network requests allowed during the entire test module.
def _no_net(req, *args, **kwargs):
    url = getattr(req, "full_url", str(req))
    raise AssertionError(f"unexpected live network call in offline test: {url}")


sync.urllib.request.urlopen = _no_net

ET = ZoneInfo("America/New_York")
CLOCK = [datetime(2026, 12, 10, 8, 0, tzinfo=ET)]
sync.now_et = lambda: CLOCK[0]

ok = 0


def check(name, cond, info=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))
    if not cond:
        sys.exit(1)
    ok += 1


def use(d, **cfg):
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
    buf, old = io.StringIO(), sys.argv
    sys.argv = ["sync.py", *args]
    try:
        with contextlib.redirect_stdout(buf):
            sync.main()
        return 0, buf.getvalue().strip()
    except SystemExit as e:
        return e.code, buf.getvalue().strip()
    finally:
        sys.argv = old


def cache(pairs):
    return {"by_username": dict(pairs), "by_id": {i: n for n, i in pairs}, "unresolved": []}


def bb_with(recs):
    return {"ids": list(recs), "by_id": {i: dict(r) for i, r in recs.items()}}


class Resp:
    def __init__(self, body, status=200, ctype="text/plain", etag=None):
        self.body, self.status = body, status
        self.headers = {"Content-Type": ctype}
        if etag:
            self.headers["ETag"] = etag
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False


@contextlib.contextmanager
def stub_offline_fetch(urlopen_fn=None):
    orig_fs = sync.fetch_source
    orig_hg = sync.http_get
    orig_sd = sync.seed_ids_from_site
    orig_uo = sync.urllib.request.urlopen
    try:
        if urlopen_fn is not None:
            sync.urllib.request.urlopen = urlopen_fn
        else:
            sync.fetch_source = lambda k, m, mirror=None: (
                sync.read_names(k),
                {"fresh": True, "held": False, "reason": "ok", "count": len(sync.read_names(k) or [])},
            )
            sync.http_get = lambda *a, **k: (0, {}, None)
            sync.seed_ids_from_site = lambda *a, **k: 0
        yield
    finally:
        sync.fetch_source = orig_fs
        sync.http_get = orig_hg
        sync.seed_ids_from_site = orig_sd
        sync.urllib.request.urlopen = orig_uo


# ---------- 1. Personal blocks & plan-bound commits (C2, C3) ----------
lists1 = {"clankwall": ["ck1"], "levelsio": ["lv1"], "b4ai": ["lv1"]}
caches1 = {"clankwall": cache([("ck1", "101")]), "levelsio": cache([("lv1", "201")]), "b4ai": cache([("lv1", "201")])}
mb1 = {"members": [{"id": "7777", "username": "my_own"}]}
bb1 = bb_with({"7777": {"username": "my_own", "sources": ["clankwall"]}, "8888": {"username": "bot_only", "sources": ["clankwall"]}})
c1 = sync.compute(lists1, {}, bb1, caches1, mb1, CLOCK[0], site={}, reasons={})
ub_ids = [u["id"] for u in c1["unblock"]]
check("overlap my_blocks + blocked_by_bot: personal id never unblocked", "7777" not in ub_ids and "8888" in ub_ids, ub_ids)

# Plan A -> forged run B rejected without clobbering A -> empty '{}' rejected while A active -> matching A accepted -> replay rejected
d_mb = TMP_ROOT / "commit-planbound"
fixture.build(d_mb)
use(d_mb)
bb_seed = json.loads((d_mb / "blocked_by_bot.json").read_text())
bb_seed["ids"].remove("1000")
bb_seed["by_id"].pop("1000", None)
sync.dump("blocked_by_bot.json", bb_seed)
with stub_offline_fetch():
    p_mb = json.loads(run("plan", "--run-id", "runA"))
check("plan A queued id 1000", [x["id"] for x in p_mb["block"]] == ["1000"], p_mb["block"])

forged_b = d_mb / "forged_b.json"
forged_b.write_text(json.dumps({"writes": [{"action": "block", "id": "999999", "username": "forged", "source": "clankwall", "status": "ok"}]}))
code_b, _ = run_exit("commit", str(forged_b), "--run-id", "runB")
check("mismatched run B with writes fails closed", code_b not in (0, None), code_b)
st_after_b = json.loads((d_mb / "state.json").read_text())
check("failed run B preserves run A pending_plan", (st_after_b.get("sync") or {}).get("pending_plan", {}).get("run_id") == "runA")

empty_obj = d_mb / "empty.json"
empty_obj.write_text("{}")
code_emp, _ = run_exit("commit", str(empty_obj), "--run-id", "runA")
check("empty '{}' cannot consume an active write plan", code_emp not in (0, None), code_emp)

res_mb = d_mb / "res.json"
res_mb.write_text(json.dumps({"writes": [
    {"action": "block", "id": fixture.MINE, "username": "lv_mine", "source": "clankwall", "status": "ok"},
    {"action": "block", "id": "42", "username": "myself", "source": "clankwall", "status": "ok"},
    {"action": "block", "id": "999999", "username": "forged_unplanned", "source": "clankwall", "status": "ok"},
    {"action": "block", "id": "1000", "username": "ck_user0", "source": "clankwall", "status": "ok"},
]}))
run("commit", str(res_mb), "--run-id", "runA")
bb_after = json.loads((d_mb / "blocked_by_bot.json").read_text())
check("commit ignores personal my_blocks, ME_ID, and unplanned ids while recording planned block",
      fixture.MINE not in bb_after["ids"] and "42" not in bb_after["ids"]
      and "999999" not in bb_after["ids"] and "1000" in bb_after["ids"], bb_after["ids"][-5:])

# Replaying writes after pending_plan was consumed must fail closed
code_rep, _ = run_exit("commit", str(res_mb), "--run-id", "runA")
check("replaying writes after pending_plan consumed fails closed", code_rep not in (0, None), code_rep)

# ---------- 2. Account-bound ownership, strict --my-blocks validation, legacy migration (C3) ----------
d_init = TMP_ROOT / "atomic-init"
use(d_init)
code, _ = run_exit("init", "--x-user-id", "42", "--my-blocks", str(d_init / "does-not-exist.json"))
check("failed init --my-blocks exits non-zero and leaves no config.json",
      code not in (0, None) and not (d_init / "config.json").exists())

trunc_json = TMP_ROOT / "trunc.json"
trunc_json.write_text('{"data": [{"id": "111"')
code_tj, _ = run_exit("init", "--x-user-id", "42", "--my-blocks", str(trunc_json))
check("truncated JSON --my-blocks rejected before creating config", code_tj not in (0, None) and not (d_init / "config.json").exists())

err429_json = TMP_ROOT / "err429.json"
err429_json.write_text(json.dumps({"status": 429, "title": "Too Many Requests", "detail": "Rate limit exceeded"}))
code_429, _ = run_exit("init", "--x-user-id", "42", "--my-blocks", str(err429_json))
check("HTTP 429 JSON --my-blocks rejected before creating config", code_429 not in (0, None) and not (d_init / "config.json").exists())

# Legacy v1.0.0 unbound dir migration + deleted my_blocks.json + contradictory owners
d_leg = TMP_ROOT / "legacy-v100"
fixture.build(d_leg)
use(d_leg)
run("init", "--x-user-id", "42")
check("legacy v1.0.0 init stamps x_user_id onto ledgers",
      json.loads((d_leg / "blocked_by_bot.json").read_text()).get("x_user_id") == "42"
      and json.loads((d_leg / "my_blocks.json").read_text()).get("x_user_id") == "42")
# Contradictory owners across ledgers refused
mb_c = json.loads((d_leg / "my_blocks.json").read_text())
mb_c["x_user_id"] = "99"
(d_leg / "my_blocks.json").write_text(json.dumps(mb_c))
code_con, out_con = run_exit("plan")
check("contradictory owners across ledgers rejected", code_con == 2 and "conflicting" in out_con, (code_con, out_con))
# Deleted my_blocks.json fails closed
(d_leg / "my_blocks.json").unlink()
code_del, out_del = run_exit("plan")
check("deleted my_blocks.json fails closed on plan", code_del == 2 and "my_blocks.json" in out_del, (code_del, out_del))

# Switching x_user_id refused
d_acct = TMP_ROOT / "acct-bind"
use(d_acct)
run("init", "--x-user-id", "42", "--timezone", "America/New_York")
check("config refuses switching x_user_id", run_exit("config", "--x-user-id", "99")[0] not in (0, None))
check("init refuses switching x_user_id", run_exit("init", "--x-user-id", "99")[0] not in (0, None))
cfg_p = d_acct / "config.json"
cfg_d = json.loads(cfg_p.read_text()); cfg_d["x_user_id"] = "99"; cfg_p.write_text(json.dumps(cfg_d))
use(d_acct)
code_mm, out_mm = run_exit("plan")
check("plan refuses when config x_user_id mismatches bound ledger", code_mm == 2 and "belongs to" in out_mm, (code_mm, out_mm))

# ---------- 3. Atomic paired snapshots across repeated failures (C1) ----------
d_snap = TMP_ROOT / "snap-atomic"
d_snap.mkdir()
use(d_snap)
run("init", "--x-user-id", "42", "--timezone", "America/New_York", "--sources", "b4ai")
(d_snap / "b4ai_usernames.txt").write_text("old\n")
sync.dump("b4ai_id_cache.json", cache([("old", "7")]))
sync.dump("site_ids.json", {"b4ai": {"fetched_at": "2026-12-09T08:00:00-05:00", "by_username": {"old": "7"}, "count": 1}})
sync.dump("blocked_by_bot.json", {"x_user_id": "42", "ids": ["7"], "by_id": {"7": {"username": "old", "sources": ["b4ai"]}}})
sync.dump("sources.json", {"b4ai": {"sha256": "abc", "count": 1}})

# (a) failed usernames fetch never calls ids.txt
calls = []
def fake_fail_names(req, timeout=0):
    calls.append(req.full_url)
    if req.full_url.endswith("/usernames.txt"):
        raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)
    if req.full_url.endswith("/ids.txt"):
        return Resp(b"8\n", status=200)
    raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)

with stub_offline_fetch(fake_fail_names):
    p_snap = json.loads(run("plan", "--run-id", "20261210"))
check("failed usernames fetch never calls ids.txt", not any(u.endswith("/ids.txt") for u in calls), calls)
check("failed usernames fetch emits zero unblocks and zero remaps", p_snap["unblock"] == [] and p_snap["block"] == [] and not p_snap.get("remaps"), p_snap)

# (b) changed usernames + 503 ids.txt repeated TWICE must NOT promote 'renamed' or unblock '7' or announce first_sync
def fake_changed_503(req, timeout=0):
    if req.full_url.endswith("/usernames.txt"):
        return Resp(b"renamed\n", status=200)
    raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)

with stub_offline_fetch(fake_changed_503):
    p1 = json.loads(run("plan", "--run-id", "20261211"))
    p2 = json.loads(run("plan", "--run-id", "20261212"))
check("changed usernames + 503 ids.txt (run 1): staged names not persisted, zero unblocks",
      (d_snap / "b4ai_usernames.txt").read_text().strip() == "old" and p1["unblock"] == [] and p1["resolve"] == [], p1)
check("changed usernames + 503 ids.txt (run 2): still zero unblocks and zero bogus resolves",
      p2["unblock"] == [] and p2["resolve"] == [], p2)
res_empty = d_snap / "res_empty.json"
res_empty.write_text(json.dumps({"writes": []}))
run("commit", str(res_empty), "--run-id", "20261212")
check("stale snapshot commit does not set first_sync_announced",
      not (json.loads((d_snap / "state.json").read_text()).get("sync") or {}).get("first_sync_announced"))

# ---------- 4. Source disablement provenance (H4) ----------
d_prov = TMP_ROOT / "prov-disable"
d_prov.mkdir()
use(d_prov)
run("init", "--x-user-id", "42", "--timezone", "America/New_York", "--sources", "clankwall")
(d_prov / "clankwall_usernames.txt").write_text("shared_acct\nother_acct\n")
sync.dump("clankwall_id_cache.json", cache([("shared_acct", "500"), ("other_acct", "501")]))
sync.dump("blocked_by_bot.json", {"x_user_id": "42", "ids": ["501"], "by_id": {"501": {"username": "other_acct"}}})
with stub_offline_fetch():
    p_prov0 = json.loads(run("plan", "--run-id", "20261209"))
check("plan preserves legacy unknown provenance when not all sources enabled",
      not json.loads((d_prov / "blocked_by_bot.json").read_text())["by_id"]["501"].get("sources"))
# Now advance past the 15-min window, plan with both clankwall and b4ai enabled, then disable b4ai BEFORE committing
CLOCK[0] = CLOCK[0] + timedelta(hours=1)
run("config", "--sources", "clankwall,b4ai")
for k in ("clankwall", "b4ai"):
    (d_prov / f"{k}_usernames.txt").write_text("shared_acct\nother_acct\n")
    sync.dump(f"{k}_id_cache.json", cache([("shared_acct", "500"), ("other_acct", "501")]))
with stub_offline_fetch():
    p_prov = json.loads(run("plan", "--run-id", "20261210"))
# Disable b4ai BEFORE committing the single-source write result for 500
run("config", "--sources", "clankwall")
res_prov = d_prov / "res_prov.json"
res_prov.write_text(json.dumps({"writes": [{"action": "block", "id": "500", "username": "shared_acct", "source": "clankwall", "status": "ok"}]}))
run("commit", str(res_prov), "--run-id", "20261210")
rec500 = json.loads((d_prov / "blocked_by_bot.json").read_text())["by_id"]["500"]
check("commit retains full planned sources even if a source was disabled pre-commit",
      set(rec500["sources"]) == {"clankwall", "b4ai"}, rec500)
# Even if clankwall later drops 500, 500 stays blocked because b4ai is disabled
c_prov = sync.compute({"clankwall": ["other_acct"]}, {}, json.loads((d_prov / "blocked_by_bot.json").read_text()),
                      {"clankwall": cache([("other_acct", "501"), ("shared_acct", "500")])}, {"members": []}, CLOCK[0], site={}, reasons={})
check("account with disabled contributing source stays blocked when enabled source drops it",
      "500" not in [u["id"] for u in c_prov["unblock"]], c_prov["unblock"])

# ---------- 5. Malformed exports, HTTP 206, duplicate IDs, 15-min sustained shrink (H6, M2) ----------
check("parse_names rejects '502 Bad Gateway'", sync.parse_names("502 Bad Gateway") is None)
check("parse_names rejects 1 bad line among 20 valid lines",
      sync.parse_names("\n".join([f"user{i}" for i in range(20)] + ["bad line here"])) is None)
check("parse_site_ids_aligned rejects duplicate id mapping (a->1, b->1)",
      sync.parse_site_ids_aligned(["a", "b"], ["1", "1"]) is None)
check("parse_site_ids_ndjson rejects duplicate id mapping",
      sync.parse_site_ids_ndjson(b'{"id":"1","username":"a"}\n{"id":"1","username":"b"}\n') is None)

with stub_offline_fetch(lambda req, timeout=0: Resp(b"\n".join(str(5000 + i).encode() for i in range(60)), status=206)):
    check("HTTP 206 on removed-ids.txt is rejected", sync.removed_ids_set(sync.SOURCES["b4ai"]) is None)

# Sustained shrink across 100 consecutive 15-minute identical-hash fetches spanning 25h MUST succeed (M2)
m_sh = {}
last100 = [f"u{i}" for i in range(100)]
small70 = [f"u{i}" for i in range(70)]
orig_rem = sync.removed_ids_set
sync.removed_ids_set = lambda src: None
try:
    t_start = datetime(2026, 12, 1, 0, 0, tzinfo=ET)
    accepted = False
    for step in range(100):
        ok_s, _ = sync.judge_shrink("clankwall", m_sh, small70, last100, sync.iso(t_start + timedelta(minutes=15 * step)))
        if ok_s:
            accepted = True
            break
    # Different truncated lists over 25h must NOT pass
    m_diff = {}
    a1, _ = sync.judge_shrink("clankwall", m_diff, [f"u{i}" for i in range(0, 60)], last100, "2026-12-01T08:00:00-05:00")
    a2, _ = sync.judge_shrink("clankwall", m_diff, [f"u{i}" for i in range(10, 70)], last100, "2026-12-01T20:00:00-05:00")
    a3, _ = sync.judge_shrink("clankwall", m_diff, [f"u{i}" for i in range(20, 80)], last100, "2026-12-02T09:00:00-05:00")
finally:
    sync.removed_ids_set = orig_rem
check("100 consecutive 15-min identical-hash shrink observations accept after 20h", accepted)
check("different truncated lists over 25h fail sustained shrink", not (a1 or a2 or a3))

# ---------- 6. Cumulative UTC rate-limit window, long-round, legacy migration, reservation, DST (H5) ----------
d_rate = TMP_ROOT / "rate-utc"
fixture.build(d_rate)
use(d_rate)
bb_r = json.loads((d_rate / "blocked_by_bot.json").read_text())
bb_r["ids"] = bb_r["ids"][:-100]
bb_r["by_id"] = {k: v for k, v in bb_r["by_id"].items() if k in set(bb_r["ids"])}
sync.dump("blocked_by_bot.json", bb_r)

# (a) Back-to-back uncommitted plans reserve writes and do NOT double-offer
CLOCK[0] = datetime(2026, 12, 10, 9, 0, 0, tzinfo=ET)
with stub_offline_fetch():
    p_first = json.loads(run("plan", "--run-id", "20261210"))
    p_second = json.loads(run("plan", "--run-id", "20261210"))
check("second uncommitted plan does not double-offer writes", len(p_first["block"]) == 45 and p_second["skip"] is True and p_second["block"] == [], (len(p_first["block"]), p_second))

# (b) Long 9-minute round uses conservative now_u so writes don't expire prematurely
CLOCK[0] = datetime(2026, 12, 10, 9, 9, 0, tzinfo=ET)
res_long = d_rate / "res_long.json"
res_long.write_text(json.dumps({
    "first_write_at": sync.iso(datetime(2026, 12, 10, 9, 0, 0, tzinfo=ET)),
    "writes": [{"action": "block", **b, "status": "ok"} for b in p_first["block"][:40]],
}))
run("commit", str(res_long), "--run-id", "20261210")
w_long, used_long = sync.window_state(json.loads((d_rate / "state.json").read_text()), datetime(2026, 12, 10, 9, 16, 0, tzinfo=ET))
check("9-min round does not expire at first_write+905s (still active at 9:16)", used_long == 40 and w_long > 400, (w_long, used_long))

# (c) Upgrade with 30 active legacy writes -> commit 15 -> cumulative used == 45
d_legw = TMP_ROOT / "legacy-window"
fixture.build(d_legw)
use(d_legw)
bb_lw = json.loads((d_legw / "blocked_by_bot.json").read_text())
bb_lw["ids"] = bb_lw["ids"][:-60]
bb_lw["by_id"] = {k: v for k, v in bb_lw["by_id"].items() if k in set(bb_lw["ids"])}
sync.dump("blocked_by_bot.json", bb_lw)
st_lw = json.loads((d_legw / "state.json").read_text())
t_lw0 = datetime(2026, 12, 10, 8, 0, 0, tzinfo=ET)
st_lw["sync"]["last_round"] = {"window_start": sync.iso(t_lw0), "committed_at": sync.iso(t_lw0), "writes": 30}
sync.dump("state.json", st_lw)
CLOCK[0] = datetime(2026, 12, 10, 8, 5, 0, tzinfo=ET)
with stub_offline_fetch():
    p_lw = json.loads(run("plan", "--run-id", "20261210"))
check("active legacy 30-write window trims first plan to 15", len(p_lw["block"]) == 15, len(p_lw["block"]))
res_lw = d_legw / "res_lw.json"
res_lw.write_text(json.dumps({"first_write_at": sync.iso(CLOCK[0]), "writes": [{"action": "block", **b, "status": "ok"} for b in p_lw["block"]]}))
run("commit", str(res_lw), "--run-id", "20261210")
w_lw, used_lw = sync.window_state(json.loads((d_legw / "state.json").read_text()), datetime(2026, 12, 10, 8, 6, 0, tzinfo=ET))
check("legacy 30 + new 15 migrates into cumulative 45 writes", used_lw == 45 and w_lw > 500, (w_lw, used_lw))

# (d) Spring-forward DST: 01:58 EST with a 600s reset (03:08 EDT) is NOT a hard limit, and window preserves 905s
dst_before = datetime(2026, 3, 8, 1, 58, 0, tzinfo=ET)
dst_after = datetime(2026, 3, 8, 3, 0, 0, tzinfo=ET)
st_dst = {"sync": {"last_round": {"window_start": sync.iso(dst_before), "writes": 45}}}
w_dst, used_dst = sync.window_state(st_dst, dst_after)
check("DST spring-forward preserves 905s window (~785s left)", 700 <= w_dst <= 800 and used_dst == 45, (w_dst, used_dst))
rst_600 = sync.parse_rate_reset('{"retry_after": 600}', now_dt=dst_before)
hard_dst, why_dst = sync.hard_limit_signal([{"error": "429"}], [rst_600], 10, True, {}, dst_before, True)
check("DST spring-forward 600s reset is NOT misclassified as hard limit", not hard_dst, (hard_dst, why_dst, rst_600))

# ---------- 7. Fail-closed commit, recycled handle, classify, ETag ----------
d_com = TMP_ROOT / "commit-failclosed"
fixture.build(d_com)
use(d_com)
check("commit exits non-zero on missing results file", run_exit("commit", str(d_com / "missing.json"), "--run-id", "20261210")[0] not in (0, None))
bad_res = d_com / "bad.json"
bad_res.write_text("{not valid json")
check("commit exits non-zero on malformed JSON", run_exit("commit", str(bad_res), "--run-id", "20261210")[0] not in (0, None))
bad_schema = d_com / "bad_schema.json"
bad_schema.write_text(json.dumps({"bogus": 123}))
check("commit exits non-zero on unrecognized schema", run_exit("commit", str(bad_schema), "--run-id", "20261210")[0] not in (0, None))

check("classify ignores 429 inside numeric user_id",
      sync.classify(400, '{"detail":"You cannot block an account that is not active.","target_user_id":["1429000123456"]}') == "suspended")
check("classify prioritizes explicit HTTP 429 and 503",
      sync.classify(429, "suspended") == "429" and sync.classify(503, "not active") == "5xx")

d_hold = TMP_ROOT / "recycled-hold"
fixture.build(d_hold)
use(d_hold)
st_h = json.loads((d_hold / "state.json").read_text())
st_h["skipped_blocks"] = [{"user_id": "1001", "username": "recycleme", "reason": "suspended", "held": True, "still_suspended": True}]
sync.dump("state.json", st_h)
lk_h = d_hold / "lk.json"
lk_h.write_text(json.dumps({"data": [{"id": "2002", "username": "recycleme"}]}))
r_h = json.loads(run("resolve", str(lk_h)))
check("recycled username with different id does not release original hold",
      r_h["holds_released"] == [] and json.loads((d_hold / "state.json").read_text())["skipped_blocks"][0]["held"] is True)

(d_hold / "clankwall_usernames.txt").write_text("tempfail\n")
lk_503 = d_hold / "lk503.json"
lk_503.write_text(json.dumps({"data": [{"id": "101", "username": "okuser"}],
                              "errors": [{"value": "tempfail", "status": 503, "detail": "Service Unavailable"}]}))
run("resolve", str(lk_503))
check("per-name 503 error not persisted as not_found",
      "tempfail" not in (json.loads((d_hold / "clankwall_id_cache.json").read_text()).get("unresolved") or []))

d_et = TMP_ROOT / "etag-clear"
d_et.mkdir()
use(d_et)
run("init", "--x-user-id", "42", "--timezone", "America/New_York")
meta_et = {"clankwall": {"etag": '"old-etag"', "sha256": "old"}}
with stub_offline_fetch(lambda req, timeout=0: Resp(b"alpha\nbeta\n", status=200, etag=None)):
    sync.fetch_source("clankwall", meta_et)
check("200 without ETag clears stale etag in metadata", not meta_et["clankwall"].get("etag"))

print(f"\nALL {ok} HARDENING CHECKS PASSED")
