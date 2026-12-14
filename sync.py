#!/usr/bin/env python3
"""slop-block-kit: keep your X blocks in sync with public AI-slop block lists. Makes no X API calls.

The model does the X calls (users_id_block / users_id_unblock / get_users_by_usernames); this script decides what to
block and unblock, enforces the safety rules and keeps the books. Standard library only.

Data dir: /workspace/slop-block (env SLOP_BLOCK_DIR overrides). Config: <data dir>/config.json
  {"x_user_id": "123", "timezone": "America/New_York", "schedule_mode": "daily",
   "sources": {"clankwall": true, "levelsio": true, "b4ai": true},
   "watch_lists": [{"id": "123456789", "label": "Some list"}]}      (watch_lists optional, watch only)

Commands
  init [--x-user-id ID] [--timezone TZ] [--mode daily|allday] [--sources a,b,c] [--watch-list ID[:label]]...
       [--my-blocks FILE]     create the data dir + config; seed my_blocks.json from FILE (ids, JSON or a get_users_blocking
                              result). Re-running is safe: it only adds. With no FILE, my_blocks.json starts empty.
  config [same flags]         print the config (and change it if flags are given)
  plan [--run-id RUN]         fetch the lists, print ONE JSON line: skip, resolve, unblock, block, cap, watch_due, x_user_id...
  resolve FILE                merge a get_users_by_usernames result into the id caches
  commit RESULTS.json [--run-id RUN]   record the writes; prints "quiet" or "finalize_now (reason)" (with --run-id)
  commit --finalize --run-id RUN       print the day's one message, or "quiet"
  finalize-stale --run-id RUN          close earlier days' leftover records
  wait | version

One round per run. RUN is the local date, e.g. 20261206. results.json for commit:
  {"writes": [{"action": "block"|"unblock", "id": "123", "username": "name", "source": "clankwall",
               "status": "ok"|"error", "http_status": 429, "error": "text"}],
   "stopped_reason": "429 on 3rd write", "first_write_at": "<ISO time just before the first write>",
   "watch": {"lists": {"<list id>": {"members": 2398} | {"status": "private"|"error: ..."}}}}

Sources (blocked = union of the enabled ones): clankwall (Clankwall AI list), levelsio (blockedforaireply.levels.io),
b4ai (blockedforaireply.com, same site on a second host; its download is shared with levelsio's when the ETag matches).
Ids are the primary key: each source's own id export (Clankwall accounts.ndjson, levelsio/b4ai ids.txt) wins over
usernames; if an export is unreadable the last good copy is kept.

Schedule: "daily" (default): one run a day IS the day (commit prints finalize_now (daily_run)); the cap ramps run to run.
"allday": the routine fires every 15 minutes, one round per fire, skipping while the X 15-minute write window is open,
and the day ends on backlog_done / hard_limit / the last fire at 23:40 local. Env SLOP_MODE overrides the config.

Safety
  - only ids in blocked_by_bot.json (blocked by this kit) are ever unblocked; my_blocks.json ids and your own id are never
    blocked or unblocked, and an id is unblocked only when NO enabled source lists it any more;
  - an account whose only recorded source is now switched off stays blocked;
  - a source that can't be read cleanly (error, HTML, not a username list, shrink > 20% not confirmed by the site's
    removed list) keeps its last good copy; with no good copy of an enabled source there are no unblocks at all;
  - usernames that don't resolve and suspended accounts are held and rechecked, never treated as removals;
  - cap on writes per round: starts 40, +10 after a clean round, max 45, halved on a 429 (floor 20); a 429 whose reset
    is far away, or says daily/monthly/quota, ends the day.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "v1.0.1"
DIR = Path(os.environ.get("SLOP_BLOCK_DIR") or "/workspace/slop-block")
CONFIG_FILE = "config.json"
ALL_SOURCES = ("clankwall", "levelsio", "b4ai")
TZ = ZoneInfo("UTC")      # set from config.json by configure()
ME_ID = ""                # the user's X id, from config.json
CONFIG = {}
SOURCES = {
    "clankwall": {
        "url": "https://clankwall.vogel.dev/api/usernames.txt",
        "file": "clankwall_usernames.txt",
        "cache": "clankwall_id_cache.json",
        "source_list": "clankwall_ai_usernames",
        "label": "Clankwall",
        # Clankwall's JSON export: same AI-flagged accounts as usernames.txt, with their X ids (no ids.txt there).
        "ids_ndjson_url": "https://clankwall.vogel.dev/api/accounts.ndjson?flag=ai",
    },
    "levelsio": {
        "url": "https://blockedforaireply.levels.io/api/usernames.txt",
        "file": "levelsio_usernames.txt",
        "cache": "levelsio_id_cache.json",
        "source_list": "levelsio_blocked_for_ai_reply",
        "label": "levelsio's list",
        "ids_url": "https://blockedforaireply.levels.io/api/ids.txt",            # line-aligned with usernames.txt
        "removed_url": "https://blockedforaireply.levels.io/api/removed-ids.txt",  # ids removed (appeals etc.)
        "removed_json_url": "https://blockedforaireply.levels.io/api/removed.json",  # same, with reason appeal|request
    },
    # blockedforaireply.com (@blocked4aireply): same site as levelsio's, same /api/ layout. Measured 2026-12-07:
    # byte-identical to levelsio's exports (same etag), so today it adds 0 new accounts. Kept as its own full
    # source so a future divergence (a superset, or one host going stale) is picked up automatically.
    "b4ai": {
        "url": "https://blockedforaireply.com/api/usernames.txt",
        "file": "b4ai_usernames.txt",
        "cache": "b4ai_id_cache.json",
        "source_list": "blockedforaireply_com",
        "label": "blockedforaireply.com",
        "ids_url": "https://blockedforaireply.com/api/ids.txt",
        "removed_url": "https://blockedforaireply.com/api/removed-ids.txt",
        "removed_json_url": "https://blockedforaireply.com/api/removed.json",
    },
}
ORDER = ALL_SOURCES      # the enabled sources, set from config.json by configure()
# levelsio and blockedforaireply.com are the same site on two hosts (identical exports, identical ETags).
# They stay two logical sources; only the download is shared when the second host answers 304 to the first's ETag.
MIRROR = {"b4ai": "levelsio"}
SITE_IDS_FILE = "site_ids.json"          # ids published by the sources themselves (primary key for listed accounts)
REMOVED_REASONS_FILE = "removed_reasons.json"   # id -> appeal|request, from removed.json (display only)
RECHECK_EVERY = timedelta(hours=3)
WATCH_EVERY = timedelta(days=6, hours=20)   # watch-only lists are checked ~weekly
WATCH_NOTE_MIN, WATCH_NOTE_PCT = 50, 0.05   # only mention a watched list's size moves >= 50 and >= 5%
RESOLVE_MAX = 100
# Rate-limit design: the X tool allows 50 writes per 15 minutes per user, so a round uses at most CAP_MAX=45 writes.
# Every-15-minutes design (one round per fire, one run id per day):
LATE_FINALIZE_AT = (23, 40)   # the fire at/after this local time is the day's last: finalize even with work left
WAIT_SHORT_S = 180            # window clears in < this: plan returns wait_s so the fire can sleep briefly
HARD_RESET_S = 3600           # a 429 whose reset is further away than this is a daily/hard limit
FRESH429_STREAK = 2           # this many consecutive fresh-window rounds that were 429'd from the start = hard limit
FRESH429_MAX_OK = 3           # "from the start" = at most this many writes succeeded before the 429
HARD_TEXT_RE = re.compile(r"(daily|per day|per 24|24[- ]hours?|monthly|per month|usage cap|cap exceeded|"
                          r"quota|credits?\b|spend cap|suspended for)", re.I)
CAP_POLICY = 2          # bump to reset every saved cap to CAP_START once
CAP_START, CAP_STEP, CAP_MAX, CAP_MIN = 40, 10, 45, 20
WINDOW_S = 905          # seconds from a round's first write until its rate window is clear
WINDOW_LIMIT = 45       # writes we allow ourselves per window (hard limit is 50)
SHRINK_LIMIT = 0.8
SHRINK_ACCEPT_HITS = 0.85     # share of dropped names that must be on the site's removed list
SHRINK_SUSTAINED_N = 3        # or: this many consecutive fetches ...
SHRINK_SUSTAINED_HOURS = 20   # ... spanning this long, all with a consistent (smaller) size
FAIL_REPORT_STREAK = 3        # only tell the user about a source problem after this many failed fetches in a row


# ---------- small utils ----------
def now_et() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def parse(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=TZ)).astimezone(TZ)
    except Exception:
        return None


def due(last, every, now) -> bool:
    t = parse(last)
    return t is None or (_utc_ts(now) - _utc_ts(t)) >= every.total_seconds()


def human(dt: datetime) -> str:
    dt = dt.astimezone(TZ)
    return dt.strftime("%a %b %-d, %-I:%M %p %Z")


def load(name, default):
    p = DIR / name
    if not p.exists():
        return default
    with p.open() as f:
        return json.load(f)


def dump(name, obj) -> None:
    p = DIR / name
    tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp.open("w") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(p)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


@contextlib.contextmanager
def _data_lock(create_dir=False, timeout_s=10.0):
    """Exclusive per-data-dir lock so overlapping runs cannot race state or ledgers."""
    if create_dir:
        DIR.mkdir(parents=True, exist_ok=True)
    if not DIR.exists():
        yield
        return
    lp = DIR / ".sync.lock"
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout_s
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    sys.exit(f"another sync.py process holds {lp}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
        os.close(fd)


def parse_names(text: str):
    """Return usernames, or None if the body doesn't look like a username list."""
    low = text.lstrip().lower()
    if low.startswith(("<!doctype", "<html", "<?xml", "{", "[")):
        return None
    raw_lines = []
    for ln in text.splitlines():
        s = ln.strip().lstrip("@")
        if s and not s.startswith("#"):
            raw_lines.append(s)
    if not raw_lines:
        return None
    valid, bad = [], 0
    for n in raw_lines:
        if re.fullmatch(r"[A-Za-z0-9_]{1,50}", n):
            valid.append(n)
        else:
            bad += 1
    if bad > 0 or not valid:
        return None
    seen, out = set(), []
    for n in valid:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def read_names(key):
    p = DIR / SOURCES[key]["file"]
    if not p.exists():
        return None
    return parse_names(p.read_text(errors="replace"))


def read_raw_names(key):
    """Raw (line-ordered, possibly duplicate) usernames of the saved copy, for alignment with ids.txt."""
    p = DIR / SOURCES[key]["file"]
    if not p.exists():
        return None
    return [ln.strip().lstrip("@") for ln in p.read_text(errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def cache_map(cache) -> dict:
    out = {}
    for k, v in (cache.get("by_username") or {}).items():
        uid = v.get("id") if isinstance(v, dict) else v
        if uid:
            out[k.lower()] = str(uid)
    return out


def held_records(state):
    out = {}
    for r in state.get("skipped_blocks") or []:
        held = r.get("held", r.get("still_suspended", r.get("reason") == "suspended"))
        if held and r.get("user_id"):
            out[str(r["user_id"])] = r
    return out


def classify(status, text) -> str:
    t = (text or "").lower()
    try:
        s = int(status or 0)
    except (TypeError, ValueError):
        s = 0
    # Structured HTTP status takes priority over free-text heuristics.
    if s == 429:
        return "429"
    if s == 401:
        return "auth"
    if s == 403:
        return "403"
    if s == 404:
        return "not_found"
    if 500 <= s < 600:
        return "5xx"
    if ("rate limit" in t or "too many requests" in t
            or re.search(r'(?:"status"\s*:\s*429\b|\bhttp[/\s]*429\b|\berror[:\s]+429\b|\b429\s+too\s+many)', t)):
        return "429"
    if "suspend" in t or "not active" in t:
        return "suspended"
    if "unauthorized" in t or "authenticat" in t:
        return "auth"
    if "not found" in t or "not_found" in t or "could not find" in t:
        return "not_found"
    if "forbidden" in t:
        return "403"
    if re.search(r"\b50[0-4]\b", t) or "internal server" in t or "unavailable" in t:
        return "5xx"
    if "timeout" in t or "timed out" in t:
        return "timeout"
    return "other"


# ---------- fetching ----------
def http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "slop-block-kit/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if getattr(r, "status", 200) != 200:
            raise ValueError(f"http {r.status}")
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and ("html" in ctype or "json" in ctype or "xml" in ctype):
            raise ValueError(f"content_type {ctype}")
        return r.read().decode("utf-8", errors="replace")


def http_get(url, inm=None, timeout=30):
    """GET with optional If-None-Match. Returns (status, headers, body bytes); status 0 = network error.
    304 is returned as a status, not raised. No content-type filtering here (callers validate the body)."""
    headers = {"User-Agent": "slop-block-kit/1.0"}
    if inm:
        headers["If-None-Match"] = inm
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, (e.headers or {}), None
    except Exception:
        return 0, {}, None


def _ctype(headers) -> str:
    try:
        return (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    except Exception:
        return ""


def _etag(headers):
    try:
        return headers.get("ETag")
    except Exception:
        return None


def parse_site_ids_ndjson(body: bytes):
    """Clankwall /api/accounts.ndjson: one JSON object per line with id + username. Returns {name_lower: id} or None."""
    out = {}
    id_to_name = {}
    lines = [ln for ln in body.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        return None
    bad = 0
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            bad += 1
            continue
        uid, name = str(o.get("id") or ""), str(o.get("username") or "").lstrip("@")
        if uid.isdigit() and re.fullmatch(r"[A-Za-z0-9_]{1,50}", name):
            nl = name.lower()
            if (nl in out and out[nl] != uid) or (uid in id_to_name and id_to_name[uid] != nl):
                return None
            out[nl] = uid
            id_to_name[uid] = nl
        else:
            bad += 1
    if bad > 0 or not out:
        return None
    return out


def parse_site_ids_aligned(names_raw, ids):
    """levelsio/b4ai ids.txt is line-aligned with usernames.txt. Returns {name_lower: id} or None."""
    if not names_raw or len(ids) != len(names_raw) or any(not i.isdigit() for i in ids):
        return None
    out, id_to_name = {}, {}
    for n, i in zip(names_raw, ids):
        nl = n.lower()
        if (nl in out and out[nl] != i) or (i in id_to_name and id_to_name[i] != nl):
            return None
        out[nl] = i
        id_to_name[i] = nl
    return out


def load_site_ids() -> dict:
    d = load(SITE_IDS_FILE, {})
    return d if isinstance(d, dict) else {}


def site_id_map(site, key) -> dict:
    rec = (site or {}).get(key) or {}
    m = rec.get("by_username") or {}
    return {k.lower(): str(v) for k, v in m.items() if v}


def save_site_ids(site, key, mapping, now, how, usernames_sha=None):
    rec = {"fetched_at": now, "how": how, "count": len(mapping), "by_username": mapping}
    if usernames_sha:
        rec["usernames_sha"] = usernames_sha
    site[key] = rec


def fetch_site_ids(key, names, raw_names, meta, mirror_cache=None):
    """Fetch the ids the source itself publishes for its listed usernames.
    clankwall: /api/accounts.ndjson?flag=ai. levelsio/b4ai: ids.txt aligned with usernames.txt.
    Mirror (b4ai <- levelsio): ask with the mirror's current ids ETag; a 304 means the same file, reuse its ids.
    On failure the last good site-id copy is kept (marked stale). Returns (mapping or None, info)."""
    src = SOURCES[key]
    site = load_site_ids()
    prev = site_id_map(site, key)
    now = iso(now_et())
    info = {"fresh": False, "count": len(prev)}
    mapping, how = None, ""
    listed = {n.lower() for n in (names or [])}
    twin = MIRROR.get(key)
    if src.get("ids_ndjson_url"):
        st, hd, body = http_get(src["ids_ndjson_url"])
        info["status"] = st
        if st == 200 and body is not None and "html" not in _ctype(hd):
            mapping = parse_site_ids_ndjson(body)
            how = "ndjson"
    elif src.get("ids_url"):
        cap = (mirror_cache or {}).get(key)
        if cap is not None and cap.get("status") == 200:
            # already downloaded this run by seed_ids_from_site: reuse it, no second download
            st, hd, body = 200, cap.get("headers") or {}, cap.get("body")
            info["reused_seed_download"] = True
        else:
            inm = None
            tw = (mirror_cache or {}).get(twin) if twin else None
            if tw and tw.get("etag"):
                inm = tw["etag"]
            st, hd, body = http_get(src["ids_url"], inm=inm)
        info["status"] = st
        ids_lines = None
        if st == 304 and twin and (mirror_cache or {}).get(twin, {}).get("ids_lines") is not None:
            ids_lines = mirror_cache[twin]["ids_lines"]
            body = mirror_cache[twin].get("body")
            hd = mirror_cache[twin].get("headers") or {}
            how = f"ids.txt (304 to {twin}'s ETag, shared)"
            info["shared_from"] = twin
        elif st == 200 and body is not None and "html" not in _ctype(hd):
            ids_lines = read_id_lines(body.decode("utf-8", errors="replace"))
            how = "ids.txt aligned with usernames.txt"
        if ids_lines is not None:
            mapping = parse_site_ids_aligned(raw_names, ids_lines)
            if mapping is None:
                info["align_error"] = "ids.txt is not line-aligned with usernames.txt"
            if mirror_cache is not None and mapping is not None:
                mirror_cache[key] = {
                    "status": 200,
                    "headers": hd,
                    "body": body,
                    "etag": _etag(hd) or (cap or {}).get("etag") or (mirror_cache.get(twin, {}).get("etag") if twin else None),
                    "ids_lines": ids_lines,
                }
    if mapping is None:
        info["stale"] = bool(prev)
        info["reason"] = f"ids export unreadable (http {info.get('status')}); last good ids kept" if prev \
            else f"ids export unreadable (http {info.get('status')})"
        return (prev or None), info
    if listed:
        cover = sum(1 for n in listed if n in mapping)
        if cover < 0.8 * len(listed):
            info["reason"] = f"ids export covers only {cover} of {len(listed)} listed names; last good ids kept"
            info["stale"] = bool(prev)
            return (prev or None), info
    save_site_ids(site, key, mapping, now, how, usernames_sha=(meta.get(key) or {}).get("sha256"))
    dump(SITE_IDS_FILE, site)
    info.update(fresh=True, count=len(mapping), how=how)
    return mapping, info


def load_removed_reasons() -> dict:
    d = load(REMOVED_REASONS_FILE, {})
    return (d.get("by_id") or {}) if isinstance(d, dict) else {}


def fetch_removed_reasons(mirror_cache=None):
    """removed.json (levelsio/b4ai): id -> reason (appeal|request). Display only: never changes a decision.
    Keeps the last good copy on failure."""
    prev = load_removed_reasons()
    for key in [k for k in ("levelsio", "b4ai") if k in ORDER]:
        url = SOURCES[key].get("removed_json_url")
        if not url:
            continue
        st, hd, body = http_get(url)
        if st != 200 or body is None or "html" in _ctype(hd):
            continue
        try:
            d = json.loads(body.decode("utf-8", errors="replace"))
            acc = d.get("accounts") if isinstance(d, dict) else d
            m = {str(a["id"]): str(a.get("reason") or "unknown") for a in acc if isinstance(a, dict) and a.get("id")}
        except Exception:
            continue
        if len(m) < 50:
            continue
        dump(REMOVED_REASONS_FILE, {"fetched_at": iso(now_et()), "source": key, "count": len(m), "by_id": m})
        return m
    return prev


def reasons_breakdown(ids, reasons) -> str:
    """'appeal 2, request 5' for the ids found in removed.json (display only)."""
    if not reasons:
        return ""
    cnt = {}
    for i in ids:
        r = reasons.get(str(i))
        if r:
            cnt[r] = cnt.get(r, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(cnt.items()))


def read_id_lines(text):
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]


def removed_ids_set(src):
    """The site's own list of removed account ids, or None if unavailable/implausible."""
    if not src.get("removed_url"):
        return None
    try:
        ids = read_id_lines(http_text(src["removed_url"]))
    except Exception:
        return None
    if len(ids) < 50 or any(not i.isdigit() for i in ids):
        return None
    return set(ids)


def judge_shrink(key, m, names, last, now_s):
    """A >20% shrink with a valid body. Returns (accept: bool, how: str).
    Accept when (a) the dropped names' ids are, almost all, on the site's removed-ids list
    (a truncated/corrupt response drops names that are NOT on it), or (b) the shrink has
    persisted: >= SHRINK_SUSTAINED_N valid fetches over >= SHRINK_SUSTAINED_HOURS with a
    consistent size. Otherwise record the observation and keep the last good copy."""
    src = SOURCES[key]
    obs = [o for o in (m.get("shrink_obs") or []) if isinstance(o, dict)]
    sha_now = hashlib.sha256("\n".join(names).encode()).hexdigest()
    # Keep only the contiguous identical-hash streak, preserving its earliest timestamp even across 15-min runs.
    if obs and obs[-1].get("sha") != sha_now:
        obs = []
    obs.append({"at": now_s, "count": len(names), "sha": sha_now})
    if len(obs) > 20:
        obs = [obs[0]] + obs[-19:]
    m["shrink_obs"] = obs
    # (a) corroboration by removed-ids
    rem = removed_ids_set(src)
    if rem is not None:
        cache = load(src["cache"], {})
        cm = cache_map(cache)
        new_l = {n.lower() for n in names}
        dropped = [n for n in (last or []) if n.lower() not in new_l]
        site_ids = site_id_map(load_site_ids(), key)
        ids = [site_ids.get(n.lower()) or cm.get(n.lower()) for n in dropped]
        hits = sum(1 for i in ids if i and i in rem)
        if dropped and hits >= SHRINK_ACCEPT_HITS * len(dropped):
            how = f"{hits} of {len(dropped)} dropped accounts are on the site's removed list"
            rb = reasons_breakdown([i for i in ids if i and i in rem], load_removed_reasons())
            if rb:
                how += f"; removal reasons: {rb}"
            return True, how
    # (b) sustained: require identical content hash across >= SHRINK_SUSTAINED_N observations spanning
    # >= SHRINK_SUSTAINED_HOURS in UTC, and never auto-accept a >50% drop without removed-ids corroboration.
    t0, t1 = parse(obs[0]["at"]), parse(obs[-1]["at"])
    span_s = (_utc_ts(t1) - _utc_ts(t0)) if (t0 and t1) else 0
    if (len(obs) >= SHRINK_SUSTAINED_N and t0 and t1
            and span_s >= SHRINK_SUSTAINED_HOURS * 3600
            and (not last or len(names) >= 0.5 * len(last))):
        return True, f"the same smaller list held for {len(obs)} fetches over {span_s / 3600:.0f} hours"
    return False, ""


def seed_ids_from_site(key, body_names_raw, caches, capture=None):
    """levelsio publishes ids.txt line-aligned with usernames.txt. Use it to fill the id cache
    (no X lookups). Skipped unless alignment is proven: same line count, no duplicate/conflicting ids,
    and zero conflicts with ids we already trust. Returns number of names added."""
    src = SOURCES[key]
    if not src.get("ids_url"):
        return 0
    cap_existing = (capture or {}).get(key)
    if cap_existing is not None and cap_existing.get("status") == 200 and cap_existing.get("body") is not None:
        st, hd, body = 200, cap_existing.get("headers") or {}, cap_existing.get("body")
    else:
        twin = MIRROR.get(key)
        tw = (capture or {}).get(twin) if twin else None
        inm = tw.get("etag") if tw and tw.get("status") == 200 and tw.get("etag") else None
        st, hd, body = http_get(src["ids_url"], inm=inm)
        if st == 304 and inm:
            st, hd, body = 200, tw.get("headers") or {}, tw.get("body")   # same file as the twin host
        if capture is not None:
            capture[key] = {"status": st, "headers": hd, "body": body, "etag": _etag(hd) or inm}
    if st != 200 or body is None or "html" in _ctype(hd):
        return 0
    ids = read_id_lines(body.decode("utf-8", errors="replace"))
    if parse_site_ids_aligned(body_names_raw, ids) is None:
        return 0
    c = caches[key]
    bu, bi = c.setdefault("by_username", {}), c.setdefault("by_id", {})
    known = {k.lower(): str(v.get("id") if isinstance(v, dict) else v) for k, v in bu.items()}
    agree = sum(1 for n, i in zip(body_names_raw, ids) if known.get(n.lower()) == i)
    clash = sum(1 for n, i in zip(body_names_raw, ids) if known.get(n.lower()) not in (None, i))
    if clash or (known and agree < 0.3 * len(ids) and agree < 50):
        return 0
    added = 0
    unres = list(c.get("unresolved") or [])
    notes, checked = c.setdefault("unresolved_notes", {}), c.setdefault("unresolved_checked_at", {})
    for n, i in zip(body_names_raw, ids):
        if n.lower() in known:
            continue
        bu[n] = i
        bi[i] = n
        unres = [u for u in unres if u.lower() != n.lower()]
        for d in (notes, checked):
            for k in [k for k in d if k.lower() == n.lower()]:
                d.pop(k)
        added += 1
    if added:
        c["unresolved"] = unres
        c["resolved_count"] = len(bu)
        c["seeded_from_ids_txt_at"] = iso(now_et())
        f = DIR / src["cache"]
        if f.exists():
            shutil.copy2(f, f.with_suffix(".json.bak"))
        dump(src["cache"], c)
    return added


_DEFER_SOURCE_WRITES = False


def _promote_staged_source(key, meta, staged) -> None:
    """Atomically promote a staged usernames snapshot after its paired site_ids verified cleanly."""
    src = SOURCES[key]
    m = meta.setdefault(key, {})
    p = DIR / src["file"]
    tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_bytes(staged["body"])
    tmp.replace(p)
    m["previous_sha256"], m["previous_count"] = m.get("sha256"), m.get("count")
    m["changed_at"] = staged["now"]
    m.update(sha256=staged["sha"], count=staged["count"], last_good_at=staged["now"], fail_streak=0, ids_stale=False)
    if staged.get("etag"):
        m["etag"] = staged["etag"]
    else:
        m.pop("etag", None)
    m.pop("last_error", None)
    m.pop("shrink_obs", None)


def fetch_source(key, meta, mirror=None):
    """Fetch one list; return (names, info). Writes the new good copy to disk.
    mirror: optional {"key", "etag", "body"} of the twin host fetched earlier this run (levelsio -> b4ai). The
    request then carries the twin's current ETag instead of our stored one; a 304 means this host serves the same
    file, so the twin's body is used and nothing is downloaded twice. A 200 is this host's own (diverged) copy."""
    src = SOURCES[key]
    m = meta.setdefault(key, {})
    last = read_names(key)
    info = {"fresh": False, "held": False, "reason": "", "count": len(last or [])}
    now = iso(now_et())
    m["last_fetch_at"] = now
    req = urllib.request.Request(src["url"], headers={"User-Agent": "slop-block-kit/1.0"})
    lf = DIR / src["file"]
    use_mirror = bool(mirror and mirror.get("etag") and mirror.get("body") is not None)
    if use_mirror:
        req.add_header("If-None-Match", mirror["etag"])
    elif m.get("etag") and last and hashlib.sha256(lf.read_bytes()).hexdigest() == m.get("sha256"):
        req.add_header("If-None-Match", m["etag"])  # only trust 304 if disk copy is the one we tagged
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, ct, body, etag = r.status, r.headers.get("Content-Type", ""), r.read(), r.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304 and use_mirror:
            status, ct, body, etag = 200, "text/plain", mirror["body"], mirror["etag"]
            info["shared_from"] = mirror.get("key")
        elif e.code == 304 and last and not use_mirror:
            info.update(fresh=True, reason="not_modified")
            m.update(last_status=304, last_good_at=now, fail_streak=0)
            m.pop("shrink_obs", None)
            lf_body = lf.read_bytes()
            info["body"], info["etag"] = lf_body, m.get("etag")
            return last, info
        else:
            status, ct, body, etag = e.code, "", None, None
    except Exception as e:  # network / timeout
        status, ct, body, etag = 0, "", None, None
        info["reason"] = f"fetch_error: {str(e)[:120]}"
    m["last_status"] = status
    info["body"], info["etag"] = body, etag
    names = None
    if body is not None and status == 200:
        ctype = ct.split(";")[0].strip().lower()
        if ctype and ("html" in ctype or "json" in ctype or "xml" in ctype):
            info["reason"] = f"content_type {ctype}"
        else:
            names = parse_names(body.decode("utf-8", errors="replace"))
            if names is None:
                info["reason"] = "body is not a username list"
            elif last and len(names) < SHRINK_LIMIT * len(last):
                ok, how = judge_shrink(key, m, names, last, now)
                if ok:
                    lab = src["label"] if "." in src["label"] else src["label"][0].upper() + src["label"][1:]
                    info["note"] = (f"{lab} shrank from {len(last):,} to "
                                    f"{len(names):,} names ({how}), so I accepted the smaller list; "
                                    "accounts no longer on it will be unblocked.")
                    m["last_shrink_accepted"] = {"at": now, "from": len(last), "to": len(names), "how": how}
                else:
                    info["reason"] = f"shrunk {len(last)} -> {len(names)}"
                    names = None
    elif not info["reason"]:
        info["reason"] = f"http {status}"
    if names is None:
        m["fail_streak"] = int(m.get("fail_streak") or 0) + 1
        m["last_error"] = info["reason"]
        info["held"] = bool(last)
        return last, info
    sha = hashlib.sha256(body).hexdigest()
    changed = sha != m.get("sha256")
    raw_names = [ln.strip().lstrip("@") for ln in body.decode("utf-8", errors="replace").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
    if changed and _DEFER_SOURCE_WRITES:
        info["_staged"] = {
            "body": body, "sha": sha, "count": len(names), "etag": etag,
            "now": now, "names": names, "raw_names": raw_names,
        }
    else:
        if changed:
            p = DIR / src["file"]
            tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            tmp.write_bytes(body)
            tmp.replace(p)
            m["previous_sha256"], m["previous_count"] = m.get("sha256"), m.get("count")
            m["changed_at"] = now
        m.update(sha256=sha, count=len(names), last_good_at=now, fail_streak=0)
        if etag:
            m["etag"] = etag
        else:
            m.pop("etag", None)
        m.pop("last_error", None)
        m.pop("shrink_obs", None)
    info["raw_names"] = raw_names
    info["changed"] = changed
    info.update(fresh=True, reason="ok", count=len(names))
    return names, info


# ---------- core computation (shared by plan and commit) ----------
def compute(lists, state, bb, caches, mb, now, site=None, reasons=None, all_fresh=True):
    """lists: {key: names or None}. Returns dict with resolve/unblock/pending.

    Ids are the primary key. For each listed username the id published by that source (site_ids.json:
    Clankwall ndjson, levelsio/b4ai ids.txt) wins over the id caches. A username whose published id differs
    from the cached id is a remap (e.g. seemamalang): the published id is queued for blocking if not blocked.
    Unblock: a bot-blocked id that is not among the ids the current sources list, never in my_blocks, and
    never unblocked while any enabled source is stale or any contributing source is disabled."""
    if site is None:
        site = load_site_ids()
    if reasons is None:
        reasons = load_removed_reasons()
    merged = {}
    for key in ORDER:
        merged.update(cache_map(caches[key]))
    own = {key: cache_map(caches[key]) for key in ORDER}
    smap = {key: site_id_map(site, key) for key in ORDER}
    bot_ids = {str(i) for i in bb.get("ids") or []}
    my_ids = {str(m.get("id")) for m in (mb.get("members") or []) if m.get("id")}
    held = held_records(state)

    per = {}
    new_names, recheck = [], []
    on_list_lower = set()
    site_ids_for_name = {}     # listed username -> ids published by the sources that list it
    remaps = {}
    sources_for_id = {}        # uid -> set of enabled sources listing it
    for key in ORDER:
        names = lists.get(key) or []
        c = caches[key]
        unres = {u.lower() for u in c.get("unresolved") or []}
        checked = c.get("unresolved_checked_at") or {}
        resolved = []
        for n in names:
            nl = n.lower()
            on_list_lower.add(nl)
            sid = smap[key].get(nl)
            cached = own[key].get(nl) or merged.get(nl)
            uid = sid or cached
            if sid:
                site_ids_for_name.setdefault(nl, set()).add(sid)
                if cached and cached != sid:
                    remaps.setdefault(nl, {"username": n, "old_ids": set(), "new_id": sid, "sources": set()})
                    remaps[nl]["old_ids"].add(cached)
                    remaps[nl]["sources"].add(key)
            if uid:
                resolved.append((n, uid))
                sources_for_id.setdefault(uid, set()).add(key)
            elif nl in unres:
                if due(checked.get(n) or checked.get(nl) or c.get("last_rechecked_at"), RECHECK_EVERY, now):
                    recheck.append(n)
            else:
                new_names.append(n)
        per[key] = resolved

    for r in held.values():
        if r.get("username") and due(r.get("last_rechecked_at"), RECHECK_EVERY, now):
            recheck.append(r["username"])

    resolve = list(dict.fromkeys(new_names + recheck))  # new first
    seen, resolve_u = set(), []
    for n in resolve:
        if n.lower() not in seen:
            seen.add(n.lower())
            resolve_u.append(n)

    union = {uid for key in ORDER for _, uid in per[key]}
    have_all = bool(ORDER) and all(lists.get(k) for k in ORDER) and bool(all_fresh)
    all_sources_enabled = set(ORDER) == set(ALL_SOURCES)
    unblock = []
    if have_all:
        for uid in bb.get("ids") or []:
            uid = str(uid)
            if uid in union:
                continue
            if uid == ME_ID or uid in my_ids:
                continue      # personal blocks and own account are NEVER unblocked
            rec = (bb.get("by_id") or {}).get(uid) or {}
            uname = rec.get("username") or ""
            rec_src = [s for s in (rec.get("sources") or []) if s in ALL_SOURCES]
            if not rec_src and rec.get("source_list"):
                mapped = next((k for k, v in SOURCES.items() if v.get("source_list") == rec.get("source_list")), None)
                if mapped:
                    rec_src = [mapped]
            if rec_src and any(s not in ORDER for s in rec_src):
                continue      # any contributing source is now disabled: never unblock
            if (not rec_src or rec.get("sources_unknown")) and not all_sources_enabled:
                continue      # legacy/unknown provenance while any source is disabled: keep blocked
            remap_note = None
            if uname and uname.lower() in on_list_lower:
                published = site_ids_for_name.get(uname.lower())
                if not published:
                    continue  # name still listed and no source publishes its id (id stale/unresolved) -> not removed
                # the listed username now belongs to a different, published id: this old id is on no source
                remap_note = sorted(published)
            if uid in held and held[uid].get("action") == "unblock":
                continue
            item = {"id": uid, "username": uname}
            if remap_note:
                item["remap_username_now_id"] = remap_note
            if reasons.get(uid):
                item["removed_reason"] = reasons[uid]     # display only
            unblock.append(item)

    pending = {k: [] for k in ORDER}
    taken = set()
    for key in ORDER:
        for n, uid in per[key]:
            if uid in taken or uid in bot_ids or uid in my_ids or uid in held or uid == ME_ID:
                continue
            taken.add(uid)
            item = {"id": uid, "username": n, "source": key, "sources": sorted(sources_for_id.get(uid) or {key})}
            rm = remaps.get(n.lower())
            if rm and rm["new_id"] == uid:
                item["remap_from"] = sorted(rm["old_ids"])
            pending[key].append(item)
    remap_list = [{"username": r["username"], "old_ids": sorted(r["old_ids"]), "new_id": r["new_id"],
                   "sources": sorted(r["sources"])} for r in remaps.values()]
    return {
        "resolve": resolve_u,
        "resolve_new": list(dict.fromkeys(new_names)),
        "unblock": unblock,
        "pending": pending,
        "union_size": len(union),
        "resolved": {k: len(per[k]) for k in ORDER},
        "have_all": have_all,
        "held": held,
        "remaps": remap_list,
        "sources_for_id": sources_for_id,
    }


def load_all():
    state = load("state.json", {})
    bb = load("blocked_by_bot.json", {"ids": [], "by_id": {}})
    caches = {k: load(SOURCES[k]["cache"], {}) for k in ORDER}
    mb = load("my_blocks.json", {"members": []})
    return state, bb, caches, mb


def cap_of(state) -> int:
    if state.get("cap_policy") != CAP_POLICY:
        return CAP_START          # one-time reset when the cadence/cap design changed
    try:
        return max(CAP_MIN, min(CAP_MAX, int(state.get("cap") or CAP_START)))
    except Exception:
        return CAP_START


def _utc_ts(dt) -> float:
    return dt.astimezone(timezone.utc).timestamp()


def reset_wait_s(state, now_dt) -> int:
    """Seconds remaining until an explicit server 429 rate_reset_at clears (UTC), or 0."""
    sy = state.get("sync") or {}
    lr = sy.get("last_round") or {}
    now_u = _utc_ts(now_dt)
    cands = []
    if sy.get("rate_reset_epoch") is not None:
        try:
            cands.append(float(sy["rate_reset_epoch"]))
        except (TypeError, ValueError):
            pass
    for raw in (sy.get("rate_reset_at"), lr.get("rate_reset_at")):
        dt = parse(raw)
        if dt:
            cands.append(_utc_ts(dt))
    if not cands:
        return 0
    clear_u = max(cands) + 5.0
    if now_u >= clear_u:
        return 0
    return int(math.ceil(clear_u - now_u))


def _active_pending_plan(state, now_dt):
    """(wait_s, count) for an unconsumed pending_plan still inside WINDOW_S (UTC)."""
    pp = (state.get("sync") or {}).get("pending_plan")
    if not isinstance(pp, dict):
        return 0, 0
    cnt = len(pp.get("block") or []) + len(pp.get("unblock") or [])
    if cnt <= 0:
        return 0, 0
    at = parse(pp.get("at"))
    if not at:
        return 0, 0
    clear_u = _utc_ts(at) + WINDOW_S
    now_u = _utc_ts(now_dt)
    if clear_u <= now_u:
        return 0, 0
    return int(math.ceil(clear_u - now_u)), cnt


def window_state(state, now_dt):
    """(wait_s, used): seconds until the 15-min UTC write window (or explicit 429 reset) is clear,
    and cumulative writes used (including any unconsumed pending plan) in the active 15-min UTC window."""
    sy = state.get("sync") or {}
    lr = sy.get("last_round") or {}
    now_u = _utc_ts(now_dt)
    r_wait = reset_wait_s(state, now_dt)
    raw_ts = sy.get("write_ts")
    active = []
    if isinstance(raw_ts, list) and raw_ts:
        active = [float(t) for t in raw_ts if isinstance(t, (int, float)) and (now_u - WINDOW_S) < float(t) <= now_u + 60]
    if not active:
        anchor = parse(lr.get("window_start"))
        w = int(lr.get("writes") or 0)
        if anchor and w > 0 and (_utc_ts(anchor) + WINDOW_S) > now_u:
            active = [_utc_ts(anchor)] * w
    pp_wait, pp_cnt = _active_pending_plan(state, now_dt)
    if pp_cnt > 0:
        pp_at = parse((sy.get("pending_plan") or {}).get("at"))
        if pp_at:
            active.extend([_utc_ts(pp_at)] * pp_cnt)
    win_wait, used = 0, len(active)
    if active:
        active.sort()
        clear_u = active[0] + WINDOW_S
        if clear_u > now_u:
            win_wait = int(math.ceil(clear_u - now_u))
    wait_s = max(win_wait, r_wait, pp_wait)
    if wait_s <= 0:
        return 0, 0
    return wait_s, used


def parse_rate_reset(err_text, now_dt=None):
    """Reset time (ISO, local time) from an X tool 429 body, or None."""
    t = str(err_text or "")
    m_ = re.search(r'"reset"\s*:\s*(\d{9,11})', t)
    if m_:
        return iso(datetime.fromtimestamp(int(m_.group(1)), timezone.utc).astimezone(TZ))
    m_ = re.search(r"resets at (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", t)
    if m_:
        return iso(parse(m_.group(1)))
    m_ = re.search(r'"retry_after"\s*:\s*(\d+)', t)
    if m_:
        base = now_dt or now_et()
        return iso(datetime.fromtimestamp(_utc_ts(base) + int(m_.group(1)), timezone.utc).astimezone(TZ))
    return None


def day_of(s_or_dt):
    dt = s_or_dt if isinstance(s_or_dt, datetime) else parse(s_or_dt)
    return dt.astimezone(TZ).date().isoformat() if dt else None


def is_late(now_dt) -> bool:
    return (now_dt.hour, now_dt.minute) >= LATE_FINALIZE_AT


def run_rec(state, run_id):
    return ((state.get("sync") or {}).get("runs") or {}).get(run_id)


def stale_run_ids(state, current, now_dt):
    """Earlier-day run records that never finalized."""
    today = day_of(now_dt)
    runs = (state.get("sync") or {}).get("runs") or {}
    return sorted(k for k, v in runs.items()
                  if k != current and not v.get("finalized")
                  and (day_of(v.get("started_at")) or today) < today)


def hard_limit_signal(rate_errs, resets, ok_count, fresh, sy, now_dt, had_writes):
    """Decide whether this round's 429s mean a daily/hard limit rather than the normal 50-per-15-min window.
    Evidence (actions.jsonl, 2026-11-22..12-03): every window 429 says 'per-user limit of 50 requests per
    15 minutes' with limit_window "15m" and a reset 2-6 minutes out. Hard = any of:
      (1) a reset more than HARD_RESET_S away; (2) a limit_window other than 15m, or daily/monthly/quota
      wording in the body; (3) FRESH429_STREAK rounds in a row that were 429'd from the start of a fresh
      window (<= FRESH429_MAX_OK writes got through).
    Returns (hard: bool, why: str). Updates sy['fresh429_streak']."""
    streak = int(sy.get("fresh429_streak") or 0)
    if not rate_errs:
        if had_writes:
            sy["fresh429_streak"] = 0
        return False, ""
    bodies = " ".join(str(w.get("error") or "") for w in rate_errs)
    now_u = _utc_ts(now_dt)
    far = [r for r in resets if parse(r) and (_utc_ts(parse(r)) - now_u) > HARD_RESET_S]
    if far:
        max_far = max(far, key=lambda r: _utc_ts(parse(r)))
        why = f"X says the limit resets {human(parse(max_far))}"
        sy["fresh429_streak"] = streak
        return True, why
    m_ = re.search(r'"limit_window"\s*:\s*"([^"]+)"', bodies)
    if m_ and m_.group(1).lower() != "15m":
        return True, f"X reported a {m_.group(1)} limit window"
    t = HARD_TEXT_RE.search(bodies)
    if t:
        return True, f"X's message mentions \"{t.group(1)}\""
    if fresh and ok_count <= FRESH429_MAX_OK:
        streak += 1
    elif ok_count > FRESH429_MAX_OK:
        streak = 0
    sy["fresh429_streak"] = streak
    if streak >= FRESH429_STREAK:
        return True, f"{streak} rounds in a row were blocked right at the start of a fresh 15-minute window"
    return False, ""


# ---------- schedule mode ----------
# "daily" (default): the routine fires ONCE a day and does one round. That run is the whole day, so
#   commit tells the routine to finalize right away (finalize_now (daily_run)) and finalize closes the day.
# "allday": the old design, fires every 15 minutes; the day is finalized by backlog_done / hard_limit / the 23:40 fire.
# Stored in config.json "schedule_mode"; env SLOP_MODE overrides it (tests).
SCHEDULE_MODES = ("daily", "allday")


def mode_of(state=None) -> str:
    """The schedule mode: env SLOP_MODE, else config.json schedule_mode, else daily."""
    m = str(os.environ.get("SLOP_MODE") or CONFIG.get("schedule_mode") or "daily").strip().lower()
    return m if m in SCHEDULE_MODES else "daily"


# ---------- plan ----------
def _print_plan(out):
    print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


def _bound_owners() -> dict:
    """Return {filename: x_user_id} across all persisted ledgers/state that record an owner."""
    owners = {}
    for fname in ("blocked_by_bot.json", "my_blocks.json", "state.json"):
        p = DIR / fname
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text())
        except Exception:
            continue
        if isinstance(d, dict):
            uid = str(d.get("x_user_id") or "").strip()
            if uid.isdigit():
                owners[fname] = uid
    return owners


def _bound_account_id() -> str:
    """Return the single bound x_user_id if consistent, else ''."""
    vals = sorted(set(_bound_owners().values()))
    return vals[0] if len(vals) == 1 else ""


def _owner_problem(target_uid: str) -> str:
    owners = _bound_owners()
    vals = sorted(set(owners.values()))
    if len(vals) > 1:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(owners.items()))
        return f"data dir {DIR} has conflicting x_user_id owners ({detail}); resolve before running"
    if len(vals) == 1 and target_uid and vals[0] != target_uid:
        return (f"data dir {DIR} belongs to x_user_id {vals[0]}, not {target_uid}; "
                "use a separate SLOP_BLOCK_DIR for another account")
    return ""


def config_problem() -> str:
    if CONFIG.get("_error"):
        return CONFIG["_error"]
    if not ORDER:
        return "no sources are enabled in config.json"
    if not ME_ID:
        return "config.json has no x_user_id; run: sync.py init --x-user-id <your numeric X id>"
    op = _owner_problem(ME_ID)
    if op:
        return op
    mb_p = DIR / "my_blocks.json"
    if mb_p.exists():
        try:
            mb_d = json.loads(mb_p.read_text())
            if not isinstance(mb_d, dict) or not isinstance(mb_d.get("members"), list):
                raise ValueError("invalid structure")
        except Exception:
            return "my_blocks.json is unreadable or malformed; restore or re-seed it before running"
    elif (DIR / "blocked_by_bot.json").exists() or (DIR / "state.json").exists():
        return "my_blocks.json is missing from an initialized data dir; restore or re-seed with init --my-blocks"
    return ""


def _bind_unbound_ledgers() -> None:
    """Bind legacy v1.0.0 unbound ledgers in DIR to ME_ID when no owner conflict exists."""
    if not ME_ID or _bound_owners():
        return
    for fname in ("state.json", "blocked_by_bot.json", "my_blocks.json"):
        p = DIR / fname
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text())
        except Exception:
            continue
        if isinstance(d, dict) and not d.get("x_user_id"):
            d["x_user_id"] = ME_ID
            dump(fname, d)


def cmd_plan(run_id=None):
    global _DEFER_SOURCE_WRITES
    problem = config_problem()
    if problem:
        _print_plan({"skip": True, "error": problem, "resolve": [], "unblock": [], "block": []})
        sys.exit(2)
    _bind_unbound_ledgers()
    now = now_et()
    state0 = load("state.json", {})
    rr0 = run_rec(state0, run_id) if run_id else None
    pp_wait0, _ = _active_pending_plan(state0, now)
    if run_id:
        # --- cheap exits first: no network, no list reads ---
        base = {"skip": True, "resolve": [], "unblock": [], "block": [], "cap": cap_of(state0),
                "round": int((rr0 or {}).get("rounds") or 0) + 1, "finalize_now": False,
                "mode": mode_of(state0),
                "finalize_stale": mode_of(state0) != "daily" and bool(stale_run_ids(state0, run_id, now))}
        if rr0 and (rr0.get("done") or rr0.get("finalized")):
            base.update(reason="day_done", done_reason=rr0.get("done_reason"),
                        finalize_now=not rr0.get("finalized"))
            if rr0.get("finalized"):
                base["run_finalized"] = True
            _print_plan(base)
            return
        r_wait0 = reset_wait_s(state0, now)
        wait_s0, used0 = window_state(state0, now)
        if mode_of(state0) == "daily":
            # daily mode honors explicit server 429 resets, active pending plans, and full 15-min windows
            if r_wait0 or pp_wait0:
                wait_s0 = max(r_wait0, pp_wait0)
            elif used0 < WINDOW_LIMIT:
                wait_s0 = 0
        if wait_s0:
            base.update(reason="window_open", next_in_s=wait_s0,
                        finalize_now=bool(is_late(now) and rr0 and not rr0.get("finalized")))
            if wait_s0 < WAIT_SHORT_S:
                base["wait_s"] = wait_s0     # sleep this long, then run plan once more
            _print_plan(base)
            return
    state, bb, caches, mb = load_all()
    meta = load("sources.json", {})
    lists, infos, seeded, site_info = {}, {}, {}, {}
    fetched, ids_capture = {}, {}
    site_before = load_site_ids()
    fetch_removed_reasons()   # display-only removal reasons (also used in shrink notes below)
    _DEFER_SOURCE_WRITES = True
    try:
        for key in ORDER:
            mirror = None
            twin = MIRROR.get(key)
            if twin and twin in fetched and infos[twin]["fresh"]:
                mirror = {"key": twin, "etag": fetched[twin].get("etag"), "body": fetched[twin].get("body")}
            lists[key], infos[key] = fetch_source(key, meta, mirror=mirror)
            staged = infos[key].pop("_staged", None)
            if not infos[key]["fresh"]:
                prev = site_id_map(site_before, key)
                site_info[key] = {"fresh": False, "stale": bool(prev), "count": len(prev),
                                  "reason": "usernames fetch failed; last good site ids kept"}
                fetched[key] = infos[key]
                continue
            cand_raw = (staged["raw_names"] if staged else infos[key].get("raw_names"))
            if cand_raw is None and lists[key] is not None:
                cand_raw = read_raw_names(key)
            _, site_info[key] = fetch_site_ids(key, lists[key], cand_raw, meta, mirror_cache=ids_capture)
            if staged is not None:
                if site_info[key].get("fresh"):
                    _promote_staged_source(key, meta, staged)
                    # Record exact usernames_sha into site_ids.json now that staged snapshot is promoted.
                    site_cur = load_site_ids()
                    if key in site_cur:
                        site_cur[key]["usernames_sha"] = staged["sha"]
                        dump(SITE_IDS_FILE, site_cur)
                    seeded[key] = seed_ids_from_site(key, staged["raw_names"], caches, capture=ids_capture)
                else:
                    # Atomic abort: discard staged usernames and revert to last good paired snapshot.
                    m = meta.setdefault(key, {})
                    m["fail_streak"] = int(m.get("fail_streak") or 0) + 1
                    m["ids_stale"] = True
                    m["last_error"] = site_info[key].get("reason") or "site ids unavailable for changed usernames"
                    prev_names = read_names(key)
                    lists[key] = prev_names
                    infos[key].update(fresh=False, held=bool(prev_names), count=len(prev_names or []),
                                      reason=m["last_error"])
            else:
                if site_info[key].get("fresh"):
                    meta.setdefault(key, {})["ids_stale"] = False
                    if infos[key].get("raw_names"):
                        seeded[key] = seed_ids_from_site(key, infos[key]["raw_names"], caches, capture=ids_capture)
                elif (meta.get(key) or {}).get("ids_stale"):
                    infos[key].update(fresh=False, held=bool(lists[key]),
                                      reason=site_info[key].get("reason") or "site ids stale")
            fetched[key] = infos[key]
    finally:
        _DEFER_SOURCE_WRITES = False
    dump("sources.json", meta)
    all_fresh = all(
        infos[k]["fresh"] and not (meta.get(k) or {}).get("ids_stale")
        for k in ORDER
    )
    c = compute(lists, state, bb, caches, mb, now, all_fresh=all_fresh)
    # Persist updated multi-source provenance for already bot-blocked accounts still present on enabled lists.
    # For legacy records lacking sources, only backfill when ALL sources are enabled and fresh.
    all_enabled = set(ORDER) == set(ALL_SOURCES)
    bb_dirty = False
    for uid, srcs in (c.get("sources_for_id") or {}).items():
        rec = (bb.get("by_id") or {}).get(uid)
        if rec is None:
            continue
        existing_srcs = [s for s in (rec.get("sources") or []) if s in ALL_SOURCES]
        if not existing_srcs or rec.get("sources_unknown"):
            if all_enabled and all_fresh:
                rec["sources"] = sorted(set(existing_srcs) | srcs)
                rec.pop("sources_unknown", None)
                bb_dirty = True
        else:
            merged_s = sorted(set(existing_srcs) | srcs)
            if merged_s != existing_srcs:
                rec["sources"] = merged_s
                bb_dirty = True
    if bb_dirty:
        _write_bb(bb)
    cap = cap_of(state)
    r_wait = reset_wait_s(state, now)
    pp_wait, _ = _active_pending_plan(state, now)
    wait_s, used = window_state(state, now)
    if r_wait or pp_wait:
        cap = 0
    elif wait_s:                     # previous window still open: spend only what's left cumulatively
        cap = max(0, min(cap, WINDOW_LIMIT - used))
    unblock = c["unblock"][:cap]
    room = cap - len(unblock)
    block = [x for k in ORDER for x in c["pending"][k]][:max(0, room)]
    watch_due = watch_due_ids(state, now)
    resolve = c["resolve"][:RESOLVE_MAX]
    backlog = bool(c["unblock"] or any(c["pending"][k] for k in ORDER) or c["resolve_new"])
    has_work = bool(resolve or backlog or watch_due)
    finalize_now = False
    reason = None
    if run_id:
        # rechecks of held/unresolved names alone only justify the day's FIRST round
        has_work = bool(backlog or watch_due or (resolve and not rr0))
    skip = not has_work or (cap == 0 and not resolve and not watch_due)
    out = {
        "skip": skip,
        "resolve": resolve,
        "unblock": unblock,
        "block": block,
        "cap": cap,
        "watch_due": watch_due,
        "x_user_id": ME_ID,
        "sources": {k: {"count": infos[k]["count"], "fresh": infos[k]["fresh"],
                        **({"held_last_good": True, "why": infos[k]["reason"]} if not infos[k]["fresh"] else {}),
                        "pending": len(c["pending"][k])} for k in ORDER},
    }
    if run_id and skip:
        out.update(resolve=[], unblock=[], block=[])
    if wait_s and not run_id:
        out["wait_s"] = wait_s     # sleep this long, then plan again (rate window still open)
    if any(seeded.values()):
        out["ids_seeded"] = {k: v for k, v in seeded.items() if v}
    for key in ORDER:
        si = site_info.get(key) or {}
        out["sources"][key]["site_ids"] = si.get("count", 0)
        if si.get("shared_from"):
            out["sources"][key]["site_ids_shared_from"] = si["shared_from"]
        if not si.get("fresh"):
            out["sources"][key]["site_ids_stale"] = si.get("reason", "")
        if infos[key].get("shared_from"):
            out["sources"][key]["shared_from"] = infos[key]["shared_from"]
    if c.get("remaps"):
        out["remaps"] = c["remaps"]
    if c["unblock"] and len(c["unblock"]) > cap:
        out["unblock_backlog"] = len(c["unblock"])
    notes = [i["note"] for i in infos.values() if i.get("note")]
    if run_id:
        sy = state.setdefault("sync", {})
        rr = sy.setdefault("runs", {}).get(run_id)
        dirty = False
        if notes:
            rr = rr or sy["runs"].setdefault(run_id, new_run(iso(now)))
            for n in notes:
                if n not in rr["alerts"]:
                    rr["alerts"].append(n)
                    dirty = True
        if skip and c["have_all"]:
            # nothing left to do today: mark the day done so later fires skip without any network
            rr = rr or sy["runs"].setdefault(run_id, new_run(iso(now)))
            rr["done"] = True
            rr["done_reason"] = "backlog_done" if rr.get("rounds") else "nothing_to_do"
            reason = rr["done_reason"]
            if not rr.get("rounds") and not rr.get("alerts"):
                rr["finalized"] = True            # quiet day: nothing to report, nothing to finalize
                rr["finalized_at"] = iso(now)
            else:
                finalize_now = True
            dirty = True
        elif skip:
            reason = "source_unavailable"
        elif is_late(now):
            finalize_now = True                   # last fire of the day with work left: do the round, then finalize
        if dirty or (not skip and (block or unblock)):
            if not skip and (block or unblock):
                sy["pending_plan"] = {
                    "run_id": run_id, "at": iso(now),
                    "block": [x["id"] for x in block],
                    "unblock": [x["id"] for x in unblock],
                    "block_sources": {x["id"]: list(x.get("sources") or ([x["source"]] if x.get("source") else [])) for x in block},
                }
            _save_state(state)
        out["round"] = int((rr or {}).get("rounds") or 0) + 1
        out["finalize_now"] = finalize_now
        mode = mode_of(state)
        out["mode"] = mode
        out["finalize_stale"] = mode != "daily" and bool(stale_run_ids(state, run_id, now))
        if reason:
            out["reason"] = reason
        if rr and rr.get("finalized"):
            out["run_finalized"] = True
    elif not skip and (block or unblock):
        sy = state.setdefault("sync", {})
        sy["pending_plan"] = {
            "run_id": None, "at": iso(now),
            "block": [x["id"] for x in block],
            "unblock": [x["id"] for x in unblock],
            "block_sources": {x["id"]: list(x.get("sources") or ([x["source"]] if x.get("source") else [])) for x in block},
        }
        _save_state(state)
    if not c["have_all"]:
        out["note"] = "a source has no good copy; unblocks disabled"
    _print_plan(out)


# ---------- resolve ----------
def _flatten(obj):
    if isinstance(obj, list):
        for o in obj:
            yield from _flatten(o)
        return
    if not isinstance(obj, dict):
        return
    if "data" in obj or "errors" in obj:
        yield obj
    for k in ("result", "response", "structuredContent", "content"):
        if k in obj:
            v = obj[k]
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:
                    continue
            if k == "content" and isinstance(v, list):
                for part in v:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        try:
                            yield from _flatten(json.loads(part["text"]))
                        except Exception:
                            pass
                continue
            yield from _flatten(v)


def cmd_resolve(path):
    raw = json.loads(Path(path).read_text())
    now = iso(now_et())
    found, bad, transient, requested = {}, {}, set(), []
    for blob in _flatten(raw):
        data = blob.get("data") or []
        if isinstance(data, dict):
            data = [data]
        for u in data:
            if u.get("id") and u.get("username"):
                found[u["username"].lower()] = (u["username"], str(u["id"]))
        for e in blob.get("errors") or []:
            name = e.get("value") or e.get("resource_id")
            if not name:
                m = re.search(r"\[([A-Za-z0-9_]+)\]", str(e.get("detail") or ""))
                name = m.group(1) if m else None
            if name:
                st_code = e.get("status") if isinstance(e.get("status"), int) else 0
                kind = classify(st_code, json.dumps(e))
                if kind in ("429", "5xx", "timeout", "auth"):
                    transient.add(name.lower())
                else:
                    bad[name.lower()] = (name, "suspended" if kind == "suspended" else "not_found")
        requested += [str(x) for x in blob.get("requested") or []]
    if isinstance(raw, dict):
        requested += [str(x) for x in raw.get("requested") or []]
    # A lookup that failed as a whole (429 / 5xx / timeout / auth, no users returned) says nothing about the names:
    # never record them as not_found or refresh their recheck time. Per-name errors (suspended/not found) still count.
    blobs = list(_flatten(raw))
    blob_errs = [e for b in blobs for e in (b.get("errors") or []) if isinstance(e, dict)]
    request_level = not found and all(not (e.get("value") or e.get("resource_id")) for e in blob_errs)
    top_text = json.dumps({k: v for k, v in raw.items() if k != "requested"}) if isinstance(raw, dict) else ""
    top_kind = classify(raw.get("status") if isinstance(raw, dict) and isinstance(raw.get("status"), int) else None,
                        top_text)
    blob_kinds = {classify(e.get("status") if isinstance(e.get("status"), int) else None, json.dumps(e))
                  for e in blob_errs}
    failed_kinds = ({top_kind} | blob_kinds) & {"429", "5xx", "timeout", "auth"}
    if request_level and (failed_kinds or not blobs):
        why = sorted(failed_kinds)[0] if failed_kinds else "no_result"
        print(json.dumps({"ok": False, "lookup_failed": why, "retry": why in ("429", "5xx", "timeout"),
                          "resolved": 0, "unresolved": 0, "holds_released": [], "holds_kept": [],
                          "note": "nothing recorded; caches and recheck times unchanged"}, separators=(",", ":")))
        return
    for r in requested:
        rl = r.lower().lstrip("@")
        if rl not in found and rl not in bad and rl not in transient:
            bad[rl] = (r.lstrip("@"), "not_found")

    state = load("state.json", {})
    lists = {k: read_names(k) or [] for k in ORDER}
    lower_sets = {k: {n.lower() for n in lists[k]} for k in ORDER}
    caches = {}
    for key in ORDER:
        c = load(SOURCES[key]["cache"], {})
        bu, bi = c.setdefault("by_username", {}), c.setdefault("by_id", {})
        unres = list(c.get("unresolved") or [])
        notes = c.setdefault("unresolved_notes", {})
        checked = c.setdefault("unresolved_checked_at", {})
        changed = False
        for nl, (name, uid) in found.items():
            if nl not in lower_sets[key] and not any(k.lower() == nl for k in bu):
                continue
            bu[name] = uid
            bi[uid] = name
            unres = [u for u in unres if u.lower() != nl]
            for d in (notes, checked):
                for k in [k for k in d if k.lower() == nl]:
                    d.pop(k)
            changed = True
        for nl, (name, kind) in bad.items():
            if nl not in lower_sets[key]:
                continue
            if not any(u.lower() == nl for u in unres):
                unres.append(name)
            for d in (notes, checked):
                for k in [k for k in d if k.lower() == nl and k != name]:
                    d.pop(k)
            notes[name] = kind
            checked[name] = now
            changed = True
        if changed:
            c["unresolved"] = unres
            c["resolved_count"] = len(bu)
            c["last_rechecked_at"] = now
            src = DIR / SOURCES[key]["cache"]
            if src.exists():
                shutil.copy2(src, src.with_suffix(".json.bak"))
            dump(SOURCES[key]["cache"], c)
        caches[key] = c

    released, still = [], []
    held_changed = False
    recs = state.get("skipped_blocks") or []
    for r in recs:
        nl = (r.get("username") or "").lower()
        held_uid = str(r.get("user_id") or "")
        if nl in found:
            name, uid = found[nl]
            if held_uid and held_uid != str(uid):
                # Username was recycled by a different account ID: keep the hold on the original suspended ID.
                r.update(last_rechecked_at=now, held=True,
                         note=f"Last recheck at {now}: handle @{name} now belongs to id {uid}, not {held_uid}; hold kept.")
                still.append(r.get("username"))
                held_changed = True
            else:
                r.update(last_rechecked_at=now, held=False, still_suspended=False,
                         note=f"Resolved again at {now} (id {uid}); hold released.")
                released.append(name)
                held_changed = True
        elif nl in bad:
            r.update(last_rechecked_at=now, held=True, still_suspended=bad[nl][1] == "suspended",
                     note=f"Last recheck at {now}: still {bad[nl][1]}.")
            still.append(r.get("username"))
            held_changed = True
    if held_changed:
        state["skipped_blocks"] = recs
        _save_state(state)
    print(json.dumps({"ok": True, "resolved": len(found), "unresolved": len(bad),
                      "holds_released": released, "holds_kept": still}, separators=(",", ":")))


def _save_state(state):
    p = DIR / "state.json"
    if p.exists():
        shutil.copy2(p, DIR / "state.json.bak")
    if ME_ID and not state.get("x_user_id"):
        state["x_user_id"] = ME_ID
    state["timestamp"] = iso(now_et())
    dump("state.json", state)


def new_run(now):
    return {"started_at": now, "rounds": 0, "blocks": 0, "unblocks": 0, "errors": 0,
            "held": [], "watch_notes": [], "caps": [], "alerts": [],
            "stopped_reason": None, "finalized": False,
            "done": False, "done_reason": None, "rate_hits": 0, "first_round_at": None,
            "last_round_at": None, "other_error": None, "limit_note": None}


def _validate_results_schema(results: dict) -> None:
    allowed = ("writes", "watch", "stopped_reason", "first_write_at")
    if results and not any(k in results for k in allowed):
        sys.exit(f"results JSON has no recognized keys (expected one of: {', '.join(allowed)})")
    if "writes" in results and results["writes"] is not None:
        if not isinstance(results["writes"], list) or not all(isinstance(w, dict) for w in results["writes"]):
            sys.exit("results 'writes' must be a list of objects")
    if "watch" in results and results["watch"] is not None and not isinstance(results["watch"], dict):
        sys.exit("results 'watch' must be an object")
    for sk in ("stopped_reason", "first_write_at"):
        if sk in results and results[sk] is not None and not isinstance(results[sk], str):
            sys.exit(f"results '{sk}' must be a string")


# ---------- commit ----------
def cmd_commit(path, run_id=None):
    problem = config_problem()
    if problem:
        sys.exit(problem)
    p_res = Path(path)
    if not p_res.is_file():
        sys.exit(f"results file not found: {path}")
    raw_text = p_res.read_text().strip()
    if not raw_text:
        sys.exit(f"results file is empty: {path}")
    try:
        results = json.loads(raw_text)
    except Exception as e:
        sys.exit(f"results file is not valid JSON: {e}")
    if not isinstance(results, dict):
        sys.exit("results file must be a JSON object")
    _validate_results_schema(results)
    now_dt = now_et()
    now = iso(now_dt)
    state, bb, caches, mb = load_all()
    bb.setdefault("ids", [])
    bb.setdefault("by_id", {})
    my_ids = {str(m.get("id")) for m in (mb.get("members") or []) if m.get("id")}
    sy = state.setdefault("sync", {})
    run = run_id or f"sync_{now_dt.strftime('%Y-%m-%d_%H%M')}"
    writes = results.get("writes") or []
    watch = dict(results.get("watch") or {})

    pp = sy.get("pending_plan") if isinstance(sy.get("pending_plan"), dict) else None
    pp_has_writes = bool(pp and ((pp.get("block") or []) or (pp.get("unblock") or [])))
    pp_matches = bool(pp and pp.get("run_id") == run_id)
    if results == {} and pp_has_writes:
        sys.exit("empty results '{}' cannot consume an active write plan")
    if writes and not pp_matches:
        sys.exit("refusing writes without a matching pending plan; run sync.py plan first")

    rows, blocked, unblocked, errors, kinds, held_now = [], [], [], [], [], []
    removed_reasons = load_removed_reasons()
    holds = state.setdefault("skipped_blocks", [])
    planned_block = set(pp.get("block") or []) if pp_matches else set()
    planned_unblock = set(pp.get("unblock") or []) if pp_matches else set()
    planned_block_sources = (pp.get("block_sources") or {}) if pp_matches else {}
    for w in writes:
        uid, uname, act = str(w.get("id") or w.get("user_id") or ""), w.get("username") or "", w.get("action")
        if not uid or not uid.isdigit() or act not in ("block", "unblock"):
            continue
        ok = (w.get("status") or w.get("result")) == "ok"
        kind = None if ok else classify(w.get("http_status"), str(w.get("error") or ""))
        src = w.get("source")
        rows.append({"at": now, "tz": TZ.key, "action": act, "user_id": uid, "username": uname,
                     "source": src, "result": "ok" if ok else "error", "http_status": w.get("http_status"),
                     "error_kind": kind, "error": w.get("error"), "run": run})
        if act == "unblock" and removed_reasons.get(uid):
            rows[-1]["removed_reason"] = removed_reasons[uid]      # display only (appeal|request)
        if ok and act == "block":
            # Never claim ownership of the user's own account, personal blocks, or unplanned IDs.
            if uid == ME_ID or uid in my_ids:
                rows[-1]["ignored"] = "personal_or_self"
                continue
            if uid not in planned_block and uid not in bb["by_id"]:
                rows[-1]["ignored"] = "unplanned"
                continue
            prev_srcs = set((bb["by_id"].get(uid) or {}).get("sources") or [])
            w_srcs = [s for s in (w.get("sources") or []) if s in ALL_SOURCES]
            pp_srcs = [s for s in (planned_block_sources.get(uid) or []) if s in ALL_SOURCES]
            if src in ALL_SOURCES:
                w_srcs.append(src)
            all_srcs = sorted(prev_srcs | set(w_srcs) | set(pp_srcs))
            if uid not in bb["by_id"]:
                bb["ids"].append(uid)
            bb["by_id"][uid] = {"username": uname, "blocked_at": now,
                                "source_list": SOURCES.get(src, {}).get("source_list", src),
                                "sources": all_srcs, "run": run}
            blocked.append((uname, src))
        elif ok and act == "unblock":
            if uid == ME_ID or uid in my_ids:
                rows[-1]["ignored"] = "personal_or_self"
                continue
            if uid not in planned_unblock:
                rows[-1]["ignored"] = "unplanned"
                continue
            bb["by_id"].pop(uid, None)
            bb["ids"] = [i for i in bb["ids"] if str(i) != uid]
            unblocked.append(uname)
        elif kind in ("suspended", "not_found"):
            rec = next((r for r in holds if str(r.get("user_id")) == uid), None)
            if not rec:
                rec = {"user_id": uid, "username": uname, "at": now}
                holds.append(rec)
            rec.update(reason=kind, action=act, held=True, still_suspended=kind == "suspended",
                       last_attempt_at=now, last_rechecked_at=now,
                       note=f"X refused {act} at {now}: {kind}. Rechecked via resolve.")
            held_now.append(uname or uid)
        else:
            errors.append(w)
            kinds.append(kind)

    # cap
    old_cap = cap_of(state)
    prev_round = dict(sy.get("last_round") or {})
    if "429" in kinds:
        cap = max(CAP_MIN, old_cap // 2)
    elif not errors and writes:
        cap = min(CAP_MAX, old_cap + CAP_STEP)
    else:
        cap = old_cap
    state["cap"] = cap
    state["cap_policy"] = CAP_POLICY
    real = [w for w in writes if w.get("action") in ("block", "unblock")
            and "was not run" not in str(w.get("error") or "")
            and "call was not run" not in str(w.get("error") or "")]
    rate_errs = [w for w, k in zip(errors, kinds) if k == "429"]
    resets = [r for r in (parse_rate_reset(w.get("error"), now_dt=now_dt) for w in rate_errs) if r]
    fw = parse(results.get("first_write_at"))
    now_u = _utc_ts(now_dt)
    fw_raw_u = _utc_ts(fw) if fw else None
    long_round = bool(fw_raw_u is not None and (now_u - fw_raw_u) > 120)
    if not fw or fw_raw_u > now_u or (now_u - fw_raw_u) > 600:
        fw = now_dt            # unknown/implausible: assume the latest possible start (safe)
    fw_u = _utc_ts(fw)
    # Record cumulative UTC write timestamps for accurate 15-minute window accounting.
    # Migrate an active legacy last_round window into write_ts before appending new writes.
    prev_ts = [float(t) for t in (sy.get("write_ts") or []) if isinstance(t, (int, float)) and (now_u - 86400) < float(t) <= now_u + 60]
    if not prev_ts:
        pa0 = parse(prev_round.get("window_start"))
        pw0 = int(prev_round.get("writes") or 0)
        if pa0 and pw0 > 0 and (_utc_ts(pa0) + WINDOW_S) > now_u:
            prev_ts = [_utc_ts(pa0)] * pw0
    if real:
        default_w_u = now_u if long_round else fw_u
        for w_ in real:
            w_at = parse(w_.get("at"))
            if w_at and fw_u <= _utc_ts(w_at) <= now_u:
                prev_ts.append(_utc_ts(w_at))
            else:
                prev_ts.append(default_w_u)
        sy["write_ts"] = prev_ts[-200:]
    elif prev_ts:
        sy["write_ts"] = prev_ts[-200:]
    if real or resets:
        anchor_lr = now_dt if long_round else fw
        lr = {"window_start": iso(anchor_lr), "committed_at": now, "writes": len(real)}
        if resets:
            max_r = max(resets, key=lambda r: _utc_ts(parse(r)))
            lr["rate_reset_at"] = max_r
            sy["rate_reset_at"] = max_r
            sy["rate_reset_epoch"] = _utc_ts(parse(max_r))
        sy["last_round"] = lr
    # was this round's window "fresh" (the previous round's window/reset had already cleared in UTC)?
    prev_clear_u = None
    pa = parse(prev_round.get("window_start"))
    if pa and prev_round.get("writes"):
        prev_clear_u = _utc_ts(pa) + WINDOW_S
    pr = parse(prev_round.get("rate_reset_at"))
    if pr and (prev_clear_u is None or _utc_ts(pr) + 5 > prev_clear_u):
        prev_clear_u = _utc_ts(pr) + 5
    fresh_window = prev_clear_u is None or (fw_u + 10) >= prev_clear_u
    ok_count = sum(1 for w in writes if (w.get("status") or w.get("result")) == "ok")
    hard, hard_why = hard_limit_signal(rate_errs, resets, ok_count, fresh_window, sy, now_dt, bool(writes))

    # repeated auth/403
    auth_errs = [w for w, k in zip(errors, kinds) if k in ("auth", "403")]
    streak = sy.setdefault("auth_streak", {"sig": None, "n": 0, "reported": False})
    auth_msg = None
    if auth_errs:
        e = auth_errs[0]
        sig = f"{classify(e.get('http_status'), str(e.get('error') or ''))}|{e.get('http_status')}|{str(e.get('error') or '')[:80]}"
        streak["n"] = streak["n"] + 1 if streak.get("sig") == sig else 1
        streak["sig"] = sig
        if streak["n"] >= 3 and not streak.get("reported"):
            streak["reported"] = True
            auth_msg = (f"Heads up: X has refused my block requests with the same permission error "
                        f"3 runs in a row (\"{str(e.get('error') or e.get('http_status'))[:120]}\"). "
                        "Your X connection may need to be reconnected. I'll keep trying each run.")
    elif writes:
        sy["auth_streak"] = {"sig": None, "n": 0, "reported": False}

    # watch-only lists (optional)
    watch_notes = record_watch(state, watch, now)

    # recompute pending with updated state
    lists = {k: read_names(k) for k in ORDER}
    meta = load("sources.json", {})
    all_fresh_now = all(
        int((meta.get(k) or {}).get("fail_streak") or 0) == 0 and not (meta.get(k) or {}).get("ids_stale")
        for k in ORDER
    )
    c = compute(lists, state, bb, caches, mb, now_dt, all_fresh=all_fresh_now)
    # Merge full enabled-source provenance for newly blocked accounts.
    for w in writes:
        if (w.get("status") or w.get("result")) == "ok" and w.get("action") == "block":
            uid = str(w.get("id") or w.get("user_id") or "")
            if uid in bb["by_id"] and uid in (c.get("sources_for_id") or {}):
                bb["by_id"][uid]["sources"] = sorted(set(bb["by_id"][uid].get("sources") or []) | c["sources_for_id"][uid])
    pend = {k: len(c["pending"][k]) for k in ORDER}
    counts = {k: len(lists[k] or []) for k in ORDER}

    # rows + journal
    entry = {"at": now, "run": run, "blocks_per_run": len(blocked), "unblocks": len(unblocked),
             "errors": len(errors), "cap": old_cap, "next_cap": cap,
             **{f"pending_{k}": pend[k] for k in ORDER},
             "unblocks_pending": len(c["unblock"]), "bot_blocked_total": len(bb["ids"]),
             **{f"{k}_count": counts[k] for k in ORDER},
             "stopped_reason": results.get("stopped_reason")}
    rows.append({"tz": TZ.key, "action": "run_summary", **entry})
    with (DIR / "actions.jsonl").open("a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    journal = sy.setdefault("journal", [])
    journal.append(entry)
    del journal[:-120]
    acc = sy.setdefault("since_summary", {"blocks": 0, "unblocks": 0, "runs": 0})
    acc["blocks"] += len(blocked)
    acc["unblocks"] += len(unblocked)
    acc["runs"] += 1
    if pp_matches:
        sy.pop("pending_plan", None)
    sy["last_run_at"] = now
    state["last_block_sync_at"] = now

    # message decision
    last_counts = sy.get("last_summary_counts") or {}
    if not last_counts:
        sy["last_summary_counts"] = counts
        last_counts = counts
    first_done = (not any(pend.values()) and sum(counts.values()) > 0 and c["have_all"] and not c["unblock"]
                  and not c["resolve"] and not sy.get("first_sync_announced"))
    alerts = []
    if auth_msg:
        alerts.append(auth_msg)
    if first_done:
        sy["first_sync_announced"] = now
        alerts.append(FIRST_SYNC_MSG.format(n=c["union_size"]))
    fails = [f"{SOURCES[k]['label']} couldn't be read cleanly ({(meta.get(k) or {}).get('last_error')}), "
             "so I'm using its last good copy and nothing gets unblocked because of it."
             for k in ORDER if int((meta.get(k) or {}).get("fail_streak") or 0) >= FAIL_REPORT_STREAK]

    if run_id:
        runs = sy.setdefault("runs", {})
        rr = runs.setdefault(run_id, new_run(now))
        for k_, v_ in new_run(now).items():
            rr.setdefault(k_, v_)
        rr["rounds"] += 1
        rr["blocks"] += len(blocked)
        rr["unblocks"] += len(unblocked)
        other_errs = [w for w, k in zip(errors, kinds) if k != "429"]
        rr["errors"] += len(other_errs)          # window 429s are normal in the all-day design; not "failures"
        rr["rate_hits"] = int(rr.get("rate_hits") or 0) + (1 if rate_errs else 0)
        if other_errs:
            rr["other_error"] = str(other_errs[0].get("error") or other_errs[0].get("http_status"))[:100]
        rr["held"] += held_now
        rr["watch_notes"] += watch_notes
        rr["caps"].append(old_cap)
        rr["alerts"] += alerts
        rr["source_notes"] = fails
        rr["end_cap"] = cap
        rr["updated_at"] = now
        rr["first_round_at"] = rr.get("first_round_at") or now
        rr["last_round_at"] = now
        if results.get("stopped_reason"):
            rr["stopped_reason"] = results["stopped_reason"]
        fin = None
        if hard:
            rr["done"], rr["done_reason"], rr["limit_note"] = True, "hard_limit", hard_why
            fin = "hard_limit"
        elif (c["have_all"] and not c["unblock"] and not any(pend.values())
              and not c["resolve_new"]):
            rr["done"], rr["done_reason"] = True, "backlog_done"
            fin = "backlog_done"
        elif is_late(now_dt):
            fin = "late_day"
        if mode_of(state) == "daily":
            # one run per day: this run IS the day. Close it now so tomorrow never reports it as a stale day.
            rr["done"] = True
            if not fin:
                fin = "daily_run"
                if not rr.get("done_reason"):
                    rr["done_reason"] = "daily_run"
        _write_bb(bb)
        _save_state(state)
        print(f"finalize_now ({fin})" if fin else "quiet")
        return

    sizes_changed = any(last_counts.get(k) != counts[k] for k in ORDER)
    changed = acc["blocks"] or acc["unblocks"] or sizes_changed or watch_notes
    total_pending = sum(pend.values())
    parts = list(alerts)
    if changed:
        lines = [f"Slop-block update ({human(now_dt)}):"]
        lines.append(f"Since my last update I blocked {acc['blocks']:,} and unblocked {acc['unblocks']:,} accounts"
                     + (f" (this run: {len(blocked)} blocks at a limit of {old_cap})." if acc["runs"] > 1 else f" (limit this run: {old_cap})."))
        lines.append(_still_line(pend) + (f" {len(c['unblock']):,} unblocks are waiting too." if c["unblock"] else ""))
        if total_pending:
            days = math.ceil((total_pending + len(c["unblock"])) / cap)
            lines.append(f"Next run's limit is {cap} blocks, so at one run a day that's about {days:,} more day{'s' if days != 1 else ''}"
                         + (f" (the limit grows by {CAP_STEP} after each clean run, up to {CAP_MAX})." if cap < CAP_MAX else "."))
        lines.append(_sizes_line(counts, last_counts, len(bb["ids"])))
        lines += fails
        if errors:
            lines.append(f"{len(errors)} request(s) failed this run" + (f" ({results['stopped_reason']})" if results.get("stopped_reason") else "")
                         + "; I'll pick up where I stopped next run.")
        lines += watch_notes
        parts.append("\n".join(lines))
    if parts:
        _mark_summarized(state, counts, now)
    _write_bb(bb)
    _save_state(state)
    print("\n\n".join(parts) if parts else "quiet")


FIRST_SYNC_MSG = ("Your block lists are fully synced: every active account on them ({n:,} accounts) "
                  "is now blocked, apart from suspended or missing accounts I'll keep rechecking.")


SHORT = {"clankwall": "Clankwall", "levelsio": "levelsio", "b4ai": "blockedforaireply.com"}
POSS = {"clankwall": "Clankwall", "levelsio": "levelsio's list", "b4ai": "blockedforaireply.com"}


def _still_line(pend):
    parts = [f"{pend[k]:,} from {POSS[k]}" for k in ORDER]
    if len(parts) == 1:
        return f"Still to block: {parts[0]}."
    return "Still to block: " + ", ".join(parts[:-1]) + " and " + parts[-1] + "."


def _sizes_line(counts, last_counts, total):
    t = "Lists: " + ", ".join(f"{SHORT[k]} {counts[k]:,}" for k in ORDER)
    # last_counts from before a source existed lacks its key: only report "was" for sources it knew
    if any(k in last_counts and last_counts.get(k) != counts[k] for k in ORDER):
        t += " (was " + ", ".join(f"{last_counts[k]:,}" if k in last_counts else "new" for k in ORDER) + ")"
    return t + f". I've blocked {total:,} accounts in total."


def _mark_summarized(state, counts, now):
    sy = state.setdefault("sync", {})
    sy["since_summary"] = {"blocks": 0, "unblocks": 0, "runs": 0}
    sy["last_summary_counts"] = counts
    sy["last_summary_at"] = now
    state["last_daily_summary_at"] = now


def _write_bb(bb):
    bb_p = DIR / "blocked_by_bot.json"
    if bb_p.exists():
        shutil.copy2(bb_p, DIR / "blocked_by_bot.json.bak")
    if ME_ID and not bb.get("x_user_id"):
        bb["x_user_id"] = ME_ID
    dump("blocked_by_bot.json", bb)


def throughput_per_day(state, today):
    """Average writes (blocks+unblocks) per day over up to the last 3 days that ran flat out (ended by a
    hard limit or by running out of day; today's record counts once it ends that way). None if no such day."""
    runs = (state.get("sync") or {}).get("runs") or {}
    days = {}
    for rid, v in runs.items():
        if v.get("done_reason") not in ("hard_limit", "late_day"):
            continue
        d = day_of(v.get("started_at"))
        w = int(v.get("blocks") or 0) + int(v.get("unblocks") or 0)
        if d and w > 0:
            days[d] = days.get(d, 0) + w
    vals = [days[d] for d in sorted(days)[-3:]]
    return round(sum(vals) / len(vals)) if vals else None


def rounds_to_clear(pending, cap):
    """Rounds needed for `pending` writes, cap ramping +CAP_STEP per clean round up to CAP_MAX."""
    rounds = 0
    while pending > 0 and rounds < 100000:
        pending -= max(1, cap)
        cap = min(CAP_MAX, cap + CAP_STEP)
        rounds += 1
    return rounds


def eta_text(total, state, today):
    """ETA wording. daily mode: writes per run (the next round's cap) x 1 run a day, counted in daily runs.
    allday mode: real throughput of recent full days when known, else ~WINDOW_LIMIT writes per 15 minutes."""
    if total <= 0:
        return ""
    if mode_of(state) == "daily":
        cap = cap_of(state)
        n = rounds_to_clear(total, cap)
        runs = f"{n:,} more daily run{'s' if n != 1 else ''}"
        return (f"Each daily run can do up to {cap} writes, so that's about {runs}"
                + (f" (the limit grows by {CAP_STEP} after each clean run, up to {CAP_MAX})." if cap < CAP_MAX else "."))
    per_day = throughput_per_day(state, today)
    if per_day:
        d = max(1, math.ceil(total / per_day))
        return (f"At the pace of recent full days (about {per_day:,} writes a day), that's roughly "
                f"{d:,} more day{'s' if d != 1 else ''}.")
    hours = total / WINDOW_LIMIT * 0.25
    d = max(1, math.ceil(total / (WINDOW_LIMIT * 96)))
    h = f"{hours:.0f} hour{'s' if round(hours) != 1 else ''}" if hours >= 1.5 else f"{max(1, round(hours * 60))} minutes"
    return (f"At about {WINDOW_LIMIT} writes every 15 minutes while I'm running, that's roughly {h} of rounds"
            f" (about {d} day{'s' if d != 1 else ''} if X's limits allow).")


def _time_range(rr):
    a, b = parse(rr.get("first_round_at") or rr.get("started_at")), parse(rr.get("last_round_at") or rr.get("updated_at"))
    if not a or not b:
        return ""
    f = lambda t: t.strftime("%-I:%M %p").lstrip("0")
    z = a.strftime("%Z")
    return f" between {f(a)} and {f(b)} {z}" if (a.hour, a.minute) != (b.hour, b.minute) else f" at {f(a)} {z}"


def cmd_finalize(run_id, emit=True):
    now_dt = now_et()
    now = iso(now_dt)
    state, bb, caches, mb = load_all()
    sy = state.setdefault("sync", {})
    runs = sy.setdefault("runs", {})
    # prune run records older than 14 days
    cutoff = now_dt - timedelta(days=14)
    for k in [k for k, v in runs.items() if (parse(v.get("updated_at") or v.get("started_at")) or now_dt) < cutoff]:
        runs.pop(k)
    rr = runs.get(run_id)
    if not rr or rr.get("finalized"):
        _save_state(state)
        if emit:
            print("quiet")
        return ""
    mode = mode_of(state)
    if mode == "daily" and (day_of(rr.get("started_at")) or day_of(now_dt)) < day_of(now_dt):
        # daily mode: each run finalizes its own day, so an earlier day's leftover record is closed silently
        # (never a stale "that day ended before the work was finished" report).
        rr["done"], rr["finalized"], rr["finalized_at"] = True, True, now
        rr["finalized_silently"] = "daily_mode_stale"
        _save_state(state)
        if emit:
            print("quiet")
        return ""
    lists = {k: read_names(k) for k in ORDER}
    meta = load("sources.json", {})
    all_fresh_now = all(
        int((meta.get(k) or {}).get("fail_streak") or 0) == 0 and not (meta.get(k) or {}).get("ids_stale")
        for k in ORDER
    )
    c = compute(lists, state, bb, caches, mb, now_dt, all_fresh=all_fresh_now)
    pend = {k: len(c["pending"][k]) for k in ORDER}
    counts = {k: len(lists[k] or []) for k in ORDER}
    last_counts = sy.get("last_summary_counts") or counts
    today = day_of(now_dt)
    run_day = day_of(rr.get("started_at")) or today
    same_day = run_day == today
    reason = rr.get("done_reason")
    if reason is None:                       # not marked yet (late-day finalize or a manual/legacy call)
        total0 = sum(pend.values()) + len(c["unblock"])
        reason = "backlog_done" if (total0 == 0 and c["have_all"]) else ("late_day" if (same_day and is_late(now_dt)) else "stopped")
        rr["done_reason"] = reason
    rr["done"] = True                        # a finalized day is over: later fires skip
    parts = list(dict.fromkeys(rr.get("alerts") or []))
    changed = (rr["blocks"] or rr["unblocks"] or rr.get("watch_notes") or rr["errors"] or rr.get("held"))
    if changed:
        day_lbl = "Today" if same_day else "On " + parse(rr.get("started_at")).strftime("%a %b %-d")
        rounds = rr["rounds"]
        head = ("Slop-block update (" + human(now_dt) + "):" if same_day else
                "Slop-block update for " + parse(rr.get("started_at")).strftime("%a %b %-d") + ":")
        lines = [head,
                 f"{day_lbl} I blocked {rr['blocks']:,} and unblocked {rr['unblocks']:,} accounts over "
                 f"{rounds} round{'s' if rounds != 1 else ''}{_time_range(rr)}."]
        total = sum(pend.values()) + len(c["unblock"])
        if reason == "hard_limit":
            lines.append("I stopped for the day because X's write limit looks like more than the usual "
                         f"15-minute window ({rr.get('limit_note') or 'repeated rate limits'}); I'll try again tomorrow.")
        elif total == 0:
            lines.append("The backlog is cleared: nothing is left to block or unblock.")
        elif mode == "daily" and total:
            lines.append("I'll continue with the rest on the next daily run.")
        elif reason == "late_day":
            lines.append("I ran out of day with work left, so I'll pick it back up after midnight.")
        elif reason == "stopped" and total:
            lines.append("That day ended before the work was finished (its last fire never got to wrap it up), "
                         "so it carries over.")
        if total:
            lines.append(_still_line(pend) + (f" {len(c['unblock']):,} unblocks are waiting too." if c["unblock"] else ""))
            lines.append(eta_text(total, state, today))
        lines.append(_sizes_line(counts, last_counts, len(bb.get("ids") or [])))
        if rr.get("held"):
            names = list(dict.fromkeys(rr["held"]))
            lines.append(f"{len(names)} account(s) were suspended or gone, so I'm holding them and will recheck: "
                         + ", ".join(names[:10]) + ("..." if len(names) > 10 else "") + ".")
        lines += rr.get("source_notes") or []
        if rr["errors"]:
            retry_txt = "; I'll retry them on the next run." if (mode == "daily" or rounds <= 1) else "; I retried them in later rounds."
            lines.append(f"{rr['errors']} request(s) failed for reasons other than rate limits"
                         + (f" ({rr['other_error']})" if rr.get("other_error") else "")
                         + retry_txt)
        lines += list(dict.fromkeys(rr.get("watch_notes") or []))
        parts.append("\n".join(lines))
    rr["finalized"] = True
    rr["finalized_at"] = now
    if parts:
        _mark_summarized(state, counts, now)
    _save_state(state)
    text = "\n\n".join(parts)
    if emit:
        print(text if text else "quiet")
    return text


def cmd_wait():
    """Print seconds to sleep before the next round so it gets a fresh 15-minute write window."""
    state = load("state.json", {})
    w, _ = window_state(state, now_et())
    print(w)


def cmd_finalize_stale(current):
    """Finalize earlier days' records that never finalized (a day cut short, or a fire that never got to it).
    Prints one combined message (one block per day, oldest first) or `quiet`."""
    state = load("state.json", {})
    out = []
    for rid in stale_run_ids(state, current, now_et()):
        t = cmd_finalize(rid, emit=False)
        if t:
            out.append(t)
    print("\n\n".join(out) if out else "quiet")


# ---------- config, watch lists, init ----------
def _system_tz() -> str:
    """The box's own zone (TZ env, /etc/timezone, /etc/localtime), else UTC."""
    cands = [os.environ.get("TZ") or ""]
    try:
        cands.append(Path("/etc/timezone").read_text().strip())
    except Exception:
        pass
    try:
        t = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in t:
            cands.append(t.split("zoneinfo/", 1)[1])
    except Exception:
        pass
    for c in cands:
        try:
            if c:
                ZoneInfo(c)
                return c
        except Exception:
            continue
    return "UTC"


def _valid_tz(name) -> bool:
    try:
        ZoneInfo(str(name))
        return True
    except Exception:
        return False


def default_config() -> dict:
    return {"x_user_id": "", "timezone": "", "schedule_mode": "daily",
            "sources": {k: True for k in ALL_SOURCES}, "watch_lists": []}


def read_config() -> dict:
    """config.json normalised; a bad value falls back to the default (a corrupt file sets _error)."""
    cfg = default_config()
    p = DIR / CONFIG_FILE
    raw = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text())
            if not isinstance(raw, dict):
                raise ValueError("not an object")
        except Exception:
            raw = {}
            cfg["_error"] = "config.json is unreadable; fix it or re-run sync.py init"
    uid = str(raw.get("x_user_id") or "").strip()
    cfg["x_user_id"] = uid if uid.isdigit() else ""
    if _valid_tz(raw.get("timezone") or ""):
        cfg["timezone"] = str(raw["timezone"])
    if str(raw.get("schedule_mode") or "").lower() in SCHEDULE_MODES:
        cfg["schedule_mode"] = str(raw["schedule_mode"]).lower()
    srcs = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    cfg["sources"] = {k: bool(srcs.get(k, True)) for k in ALL_SOURCES}
    wl = []
    for w in raw.get("watch_lists") or []:
        wid, label = (w.get("id"), w.get("label")) if isinstance(w, dict) else (w, "")
        wid = str(wid or "").strip()
        if wid.isdigit() and wid not in {x["id"] for x in wl}:
            wl.append({"id": wid, "label": str(label or "")[:80]})
    cfg["watch_lists"] = wl
    return cfg


def configure() -> None:
    """(Re)load config.json into the module globals: enabled sources, timezone, the user's id."""
    global CONFIG, ORDER, TZ, ME_ID
    CONFIG = read_config()
    ORDER = tuple(k for k in ALL_SOURCES if CONFIG["sources"][k])
    ME_ID = CONFIG["x_user_id"]
    TZ = ZoneInfo(CONFIG["timezone"] or _system_tz())


def watch_due_ids(state, now) -> list:
    wl = state.get("watch_lists") or {}
    return [w["id"] for w in CONFIG["watch_lists"] if due((wl.get(w["id"]) or {}).get("last_checked_at"), WATCH_EVERY, now)]


def record_watch(state, watch, now) -> list:
    """watch: {"lists": {id: {"members": N} | {"status": "private"|"error: ..."}}}. Watch only: never blocks anything."""
    notes = []
    known = {w["id"]: w for w in CONFIG["watch_lists"]}
    store = state.setdefault("watch_lists", {})
    for lid, res in ((watch or {}).get("lists") or {}).items():
        lid = str(lid)
        if lid not in known or not isinstance(res, dict):
            continue
        rec = store.setdefault(lid, {})
        label = known[lid]["label"] or f"List {lid}"
        rec["last_checked_at"] = now
        try:
            n = int(res["members"]) if res.get("members") is not None else None
        except (TypeError, ValueError):
            n = None
        prev_status = str(rec.get("last_status") or "")
        if n is None:
            rec["last_status"] = (str(res.get("status") or "").strip() or "error: no result")[:200]
            continue
        prev = rec.get("members")
        rec["members_prev"], rec["members"], rec["last_status"] = prev, n, "readable"
        if prev_status.lower().startswith(("private", "error")):
            notes.append(f"{label} (watch only) is readable again ({n:,} members). I'm still only watching it.")
        elif prev is not None and abs(n - int(prev)) >= WATCH_NOTE_MIN and abs(n - int(prev)) >= WATCH_NOTE_PCT * max(1, int(prev)):
            notes.append(f"{label} (watch only) went from {int(prev):,} to {n:,} members.")
    return notes


def parse_block_file(text: str) -> dict:
    """Ids (and usernames when given) from a file of the user's existing blocks: one id per line, a JSON list of ids,
    a list/dict of {id, username} objects, or a saved get_users_blocking result. Returns {id: username}.
    Raises ValueError on malformed JSON, API error responses, HTML, or unrecognized non-empty content."""
    out = {}
    stripped = text.lstrip()
    if not stripped:
        return out

    def add(i, u=""):
        i = str(i).strip()
        if i.isdigit():
            out.setdefault(i, str(u or ""))

    def _is_error_obj(o: dict) -> bool:
        if o.get("isError"):
            return True
        if "data" not in o and "members" not in o:
            if o.get("errors") or o.get("error"):
                return True
            if isinstance(o.get("status"), int) and o["status"] >= 400:
                return True
        return False

    def walk(o, depth=0):
        if depth > 8:
            return
        if isinstance(o, list):
            for x in o:
                walk(x, depth + 1)
        elif isinstance(o, dict):
            if _is_error_obj(o):
                raise ValueError("blocks file looks like an error response")
            if o.get("id") is not None and str(o.get("id")).strip().isdigit():
                add(o["id"], o.get("username"))
            for v in o.values():
                if isinstance(v, (list, dict)):
                    walk(v, depth + 1)
                elif isinstance(v, str) and v.lstrip()[:1] in "[{":
                    try:
                        parsed_inner = json.loads(v)
                    except Exception as e:
                        raise ValueError(f"malformed nested JSON in blocks file: {e}")
                    walk(parsed_inner, depth + 1)
        elif isinstance(o, (int, str)):
            add(o)

    if stripped[0] in "[{":
        try:
            obj = json.loads(text)
        except Exception as e:
            raise ValueError(f"blocks file is not valid JSON: {e}")
        if isinstance(obj, dict):
            if _is_error_obj(obj):
                raise ValueError("blocks file looks like an error response")
            recognized = {"data", "members", "id", "result", "response", "structuredContent", "content"}
            if not any(k in obj for k in recognized):
                raise ValueError("blocks JSON object has no recognized block-list fields")
        walk(obj)
        return out

    if stripped.startswith("<"):
        raise ValueError("blocks file looks like HTML/XML, not a block list")
    non_comment = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    for ln in non_comment:
        tok = re.split(r"[\s,;]+", ln)
        if tok and tok[0]:
            add(tok[0], tok[1].lstrip("@") if len(tok) > 1 else "")
    if non_comment and not out:
        raise ValueError("blocks file contained no numeric X user ids")
    return out


def _flags(argv):
    out, i = {"watch": []}, 0
    while i < len(argv):
        a = argv[i]
        if a in ("--x-user-id", "--timezone", "--mode", "--sources", "--my-blocks", "--watch-list"):
            if i + 1 >= len(argv):
                sys.exit(f"{a} needs a value")
            if a == "--watch-list":
                out["watch"].append(argv[i + 1])
            else:
                out[a[2:].replace("-", "_")] = argv[i + 1]
            i += 2
        elif a == "--clear-watch-lists":
            out["clear_watch"] = True
            i += 1
        else:
            sys.exit(f"unknown option {a}")
    return out


def _apply_flags(fl, force=False) -> bool:
    """Write the config changes asked for by flags (or the defaults if force); returns True if written."""
    cfg = read_config()
    cfg.pop("_error", None)
    touched = False
    if "x_user_id" in fl:
        if not fl["x_user_id"].isdigit():
            sys.exit("--x-user-id must be the numeric X user id")
        op = _owner_problem(fl["x_user_id"])
        if op:
            sys.exit(op)
        existing_uid = cfg.get("x_user_id") or _bound_account_id()
        if existing_uid and existing_uid != fl["x_user_id"]:
            sys.exit(f"cannot change x_user_id from {existing_uid} to {fl['x_user_id']} in {DIR}; use a separate SLOP_BLOCK_DIR")
        cfg["x_user_id"], touched = fl["x_user_id"], True
    if "timezone" in fl:
        if not _valid_tz(fl["timezone"]):
            sys.exit(f"unknown timezone {fl['timezone']!r}")
        cfg["timezone"], touched = fl["timezone"], True
    if "mode" in fl:
        if fl["mode"].lower() not in SCHEDULE_MODES:
            sys.exit("--mode must be daily or allday")
        cfg["schedule_mode"], touched = fl["mode"].lower(), True
    if "sources" in fl:
        want = [s.strip().lower() for s in fl["sources"].split(",") if s.strip()]
        if want == ["all"]:
            want = list(ALL_SOURCES)
        if not want or any(s not in ALL_SOURCES for s in want):
            sys.exit(f"--sources takes a comma list from: {', '.join(ALL_SOURCES)} (or all)")
        cfg["sources"], touched = {k: k in want for k in ALL_SOURCES}, True
    if fl.get("clear_watch"):
        cfg["watch_lists"], touched = [], True
    for w in fl.get("watch") or []:
        wid, _, label = w.partition(":")
        if not wid.strip().isdigit():
            sys.exit("--watch-list takes ID or ID:label (numeric X list id)")
        if wid.strip() not in {x["id"] for x in cfg["watch_lists"]}:
            cfg["watch_lists"].append({"id": wid.strip(), "label": label.strip()})
        touched = True
    if touched or force:
        DIR.mkdir(parents=True, exist_ok=True)
        dump(CONFIG_FILE, cfg)
        configure()
        return True
    return False


def cmd_config(argv):
    fl = _flags(argv)
    if "my_blocks" in fl:
        sys.exit("--my-blocks belongs to init")
    _apply_flags(fl)
    print(json.dumps({k: v for k, v in CONFIG.items()}, ensure_ascii=False))


def cmd_init(argv):
    """Create the data dir, config and empty state files. Safe to re-run: it never removes anything."""
    fl = _flags(argv)
    mb_file = fl.pop("my_blocks", None)
    parsed_mb = None
    if mb_file:
        p = Path(mb_file)
        if not p.is_file():
            sys.exit(f"--my-blocks file not found: {mb_file}")
        try:
            parsed_mb = parse_block_file(p.read_text(errors="replace"))
        except ValueError as e:
            sys.exit(f"invalid --my-blocks file ({mb_file}): {e}")
    if "x_user_id" in fl and not fl["x_user_id"].isdigit():
        sys.exit("--x-user-id must be the numeric X user id")
    with _data_lock(create_dir=True):
        configure()
        cfg_existing = read_config()
        target_uid = fl.get("x_user_id") or cfg_existing.get("x_user_id") or ""
        op = _owner_problem(target_uid)
        if op:
            sys.exit(op)
        if "x_user_id" in fl:
            existing_uid = cfg_existing.get("x_user_id") or _bound_account_id()
            if existing_uid and existing_uid != fl["x_user_id"]:
                sys.exit(f"cannot change x_user_id from {existing_uid} to {fl['x_user_id']} in {DIR}; use a separate SLOP_BLOCK_DIR")
        # Refuse creating an empty my_blocks.json on an existing populated dir without --my-blocks.
        if not mb_file and not (DIR / "my_blocks.json").exists() and (DIR / "blocked_by_bot.json").exists():
            existing_bb = load("blocked_by_bot.json", {})
            if existing_bb.get("ids"):
                sys.exit("my_blocks.json is missing while blocked_by_bot.json has records; pass --my-blocks to restore it")
        if "timezone" not in fl and not CONFIG.get("timezone"):
            fl["timezone"] = _system_tz()          # pin the box's zone so run dates don't drift
        _apply_flags(fl, force=not (DIR / CONFIG_FILE).exists())
        state_init = {"x_user_id": ME_ID} if ME_ID else {}
        bb_init = {"x_user_id": ME_ID, "ids": [], "by_id": {}} if ME_ID else {"ids": [], "by_id": {}}
        for name, empty in (("state.json", state_init), ("blocked_by_bot.json", bb_init)):
            if not (DIR / name).exists():
                dump(name, empty)
        if ME_ID and ("x_user_id" in fl or not _bound_owners()):
            _bind_unbound_ledgers()
        mb = load("my_blocks.json", {"members": []})
        members = {str(m.get("id")): m.get("username") or "" for m in (mb.get("members") or []) if m.get("id")}
        seeded = 0
        if parsed_mb is not None:
            for i, u in parsed_mb.items():
                if i != ME_ID and i not in members:
                    members[i] = u
                    seeded += 1
        if mb_file or not (DIR / "my_blocks.json").exists():
            mb_out = {"updated_at": iso(now_et()),
                      "note": "the user's own blocks: never blocked again, never unblocked",
                      "members": [{"id": i, "username": u} for i, u in members.items()]}
            if ME_ID:
                mb_out["x_user_id"] = ME_ID
            dump("my_blocks.json", mb_out)
        print(json.dumps({"ok": True, "dir": str(DIR), "config": {k: v for k, v in CONFIG.items()},
                          "my_blocks": len(members), "my_blocks_added": seeded,
                          "needs": config_problem() or None}, ensure_ascii=False))


def main():
    args = sys.argv[1:]
    run_id = None
    if "--run-id" in args:
        k = args.index("--run-id")
        if k + 1 >= len(args):
            sys.exit("--run-id needs a value")
        run_id = args[k + 1]
        del args[k:k + 2]
    finalize = "--finalize" in args
    if finalize:
        args.remove("--finalize")
    if not args:
        sys.exit(__doc__)
    cmd, rest = args[0], args[1:]
    if cmd == "version" and not rest:
        print(VERSION)
    elif cmd == "wait" and not rest:
        cmd_wait()
    elif cmd == "init":
        cmd_init(rest)
    elif cmd == "config":
        with _data_lock(create_dir=False):
            configure()
            cmd_config(rest)
    elif cmd == "plan" and not rest:
        with _data_lock(create_dir=False):
            configure()
            cmd_plan(run_id)
    elif cmd == "resolve" and len(rest) == 1:
        with _data_lock(create_dir=False):
            configure()
            cmd_resolve(rest[0])
    elif cmd == "finalize-stale" and not rest and run_id:
        with _data_lock(create_dir=False):
            configure()
            cmd_finalize_stale(run_id)
    elif cmd == "commit" and finalize and not rest and run_id:
        with _data_lock(create_dir=False):
            configure()
            cmd_finalize(run_id)
    elif cmd == "commit" and not finalize and len(rest) == 1:
        with _data_lock(create_dir=False):
            configure()
            cmd_commit(rest[0], run_id)
    else:
        sys.exit(USAGE)


USAGE = ("usage: sync.py init [...] | config [...] | version | plan [--run-id RUN] | resolve FILE | commit RESULTS.json [--run-id RUN] | "
         "commit --finalize --run-id RUN | finalize-stale --run-id RUN | wait")


configure()

if __name__ == "__main__":
    main()
