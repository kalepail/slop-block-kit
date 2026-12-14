"""Synthetic data dir for the offline tests: three sources, a mostly finished backlog, a few unresolved/held names.
No network, no real accounts. build() must run BEFORE sync is imported (sync reads config.json at import)."""
import json
from datetime import datetime, timedelta
from pathlib import Path

CAP_POLICY = 2        # must equal sync.CAP_POLICY (asserted in test_generic.py)
ME = "42"
MINE = "7777"          # an account the user had blocked before installing the kit


def _cache(pairs, unresolved=(), notes=None):
    return {"by_username": dict(pairs), "by_id": {i: n for n, i in pairs}, "unresolved": list(unresolved),
            "unresolved_notes": dict(notes or {}), "unresolved_checked_at": {}}


def build(d: Path, n_ck=150, n_lv=500, tz="America/New_York"):
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    ck = [(f"ck_user{i}", str(1000 + i)) for i in range(n_ck)]
    lv = [(f"lv_user{i}", str(2000 + i)) for i in range(n_lv)] + [("lv_mine", MINE)]
    unres = ["ck_gone", "ck_susp"]
    files = {"clankwall": ([n for n, _ in ck] + unres, _cache(ck, unres, {"ck_gone": "not_found", "ck_susp": "suspended"})),
             "levelsio": ([n for n, _ in lv], _cache(lv)),
             "b4ai": ([n for n, _ in lv], _cache(lv))}
    for key, (names, cache) in files.items():
        (d / f"{key}_usernames.txt").write_text("\n".join(names) + "\n")
        (d / f"{key}_id_cache.json").write_text(json.dumps(cache))
    bb = {"ids": [], "by_id": {}}
    for key, pairs in (("clankwall", ck), ("levelsio", lv)):
        for n, i in pairs:
            if i != MINE and i not in bb["by_id"]:
                bb["ids"].append(i)
                bb["by_id"][i] = {"username": n, "sources": [key], "source_list": key}
    (d / "blocked_by_bot.json").write_text(json.dumps(bb))
    (d / "my_blocks.json").write_text(json.dumps({"members": [{"id": MINE, "username": "lv_mine"}]}))
    (d / "config.json").write_text(json.dumps({
        "x_user_id": ME, "timezone": tz, "schedule_mode": "daily",
        "sources": {"clankwall": True, "levelsio": True, "b4ai": True},
        "watch_lists": [{"id": "900", "label": "Watched list"}]}))
    (d / "state.json").write_text(json.dumps({
        "cap": 45, "cap_policy": CAP_POLICY, "sync": {"runs": {}},
        "watch_lists": {"900": {"last_checked_at": "2026-12-05T08:00:00-05:00", "members": 100, "last_status": "readable"}},
        "skipped_blocks": [{"user_id": "3001", "username": "held_guy", "reason": "suspended", "held": True,
                            "last_rechecked_at": "2026-12-01T08:00:00-05:00"}]}))
    return d
