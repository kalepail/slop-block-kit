# slop-block-kit

Keeps your X blocks in sync with public AI-slop block lists, once a day, without you doing anything.

`sync.py` is an offline planner and bookkeeper (standard library only, zero X API calls). The Grok Bot template executes the actual X block and unblock calls through your connected X account.

## What it does

- Reads the public block lists below and blocks every account on them (the union), paced within X's write limits.
- When an account comes off every enabled list (for example after a successful appeal), it unblocks it — only if this kit blocked it in the first place.
- Never posts, replies, likes, follows, reports, appeals, or sends DMs. It only plans X block and unblock actions.

## Sources

Each source can be switched on or off (`sync.py config --sources ...`). All three are enabled by default.

- **Clankwall** (`https://clankwall.vogel.dev`): AI-flagged reply accounts (`/api/usernames.txt` + `/api/accounts.ndjson?flag=ai`).
- **Blocked for AI Reply — levelsio** (`https://blockedforaireply.levels.io`): curated list of automated AI-reply accounts (`/api/usernames.txt`, `/api/ids.txt`, `/api/removed-ids.txt`).
- **Blocked for AI Reply — primary mirror** (`https://blockedforaireply.com`): second host of the same list, tracked separately so any future divergence or host outage is handled automatically (shares downloads when ETags match).

Thanks to the people who maintain these public lists. Appeals and removal requests happen directly on those sites; once an account leaves every enabled list, subsequent syncs queue it for unblocking (if this kit blocked it and none of its sources are disabled).

## Safety rules

- **Your own blocks stay yours:** `my_blocks.json` is excluded from both blocking and unblocking unconditionally, even if an ID overlaps with `blocked_by_bot.json`.
- **Account-bound ownership:** State and block ledgers are bound to one numeric `x_user_id`; switching accounts in the same data folder is refused.
- **Disabling a source never unblocks:** Every bot-blocked account tracks all contributing sources; turning a source off never causes unblocks.
- **Atomic snapshots on bad reads:** If a list fails to load (non-200 HTTP, HTML/malformed body, or an uncorroborated >20% shrink), its paired names and IDs stay on the last good snapshot and all unblocks are suppressed.
- **Suspended accounts stay held:** Suspended or missing accounts are held by numeric ID and rechecked; recycled handles under a different ID never release a hold.
- **Strict UTC rate limits:** Tracks cumulative writes in UTC (≤45 per 15 minutes), halves its cap after a 429, honors server reset windows across both daily and allday modes, and stops for the day on daily/hard limits.
- **No direct X network calls:** `sync.py` never calls X. Grok Bot executes the planned writes through your connected X account.

## Install (advanced / manual kit setup)

Most people install via the Grok Bot template (`https://glimcastor.com/slop-block/`). To install or upgrade the kit manually (requires `python3`):

    curl -fsSL https://glimcastor.com/slop-block/install.sh -o install.sh
    SLOP_BLOCK_KIT_SHA256=<sha256 from glimcastor.com/slop-block/> bash install.sh v1.0.1
    # First-time setup (replace YOUR_X_USER_ID; optional: --my-blocks my-blocks.json):
    # python3 /workspace/slop-block/kit/sync.py init --x-user-id YOUR_X_USER_ID

- `install.sh` verifies the tarball's SHA-256 (when pinned), inspects archive members and `SHA256SUMS` in memory before extraction, runs the offline tests, then swaps the kit into `/workspace/slop-block/kit` (pass a second arg to change the kit path).
- Your data (`config.json`, `state.json`, `my_blocks.json`, `blocked_by_bot.json`) lives in `/workspace/slop-block` (override with `SLOP_BLOCK_DIR`) and survives upgrades.
- `--my-blocks` is optional on first init (you can pass a saved `get_users_blocking` JSON or one-ID-per-line file, or re-run `init --my-blocks` later to add existing blocks safely).
- Initial catch-up across ~3,500+ listed accounts takes about a week in `allday` mode (15-minute runs, subject to X's daily write cap) or longer in `daily` mode (the default, one round a day). Switch with `sync.py config --mode allday|daily`.

## Files

- `sync.py` — planner, safety guards, and ledger (`python3 sync.py` prints the CLI manual)
- `tests/` — offline test suite (`python3 tests/run_all.py`, zero network and zero X calls)
- `install.sh`, `build-release.sh`, `SHA256SUMS`, `VERSION`, `README.md` — release verifier and packaging scripts
