#!/usr/bin/env bash
# Install or upgrade slop-block-kit at a pinned release. No git or GitHub login needed.
# usage: bash install.sh [tag] [dest]
#   tag   default: v1.0.1
#   dest  default: /workspace/slop-block/kit   (your data in /workspace/slop-block is never touched)
#   SLOP_BLOCK_KIT_BASE=<url>        release folder holding <tag>/slop-block-kit-<tag>.tar.gz (default: the URL below)
#   SLOP_BLOCK_KIT_TARBALL=<file>    install from a local tarball instead (offline)
#   SLOP_BLOCK_KIT_SHA256=<hex>      pin the tarball's SHA-256 before opening or extracting it (strongly recommended)
#   SLOP_BLOCK_KIT_REQUIRE_PIN=1     fail closed unless SLOP_BLOCK_KIT_SHA256 is set
# Verifies the tarball digest (when pinned), inspects every archive member (no symlinks/traversal) and verifies
# every file against SHA256SUMS in memory BEFORE extracting, runs the offline tests in a staging directory beside
# dest, and only then swaps it in, keeping the old kit as dest.prev-<timestamp>. A failed check leaves dest as it was.
# Exit 0 = installed and verified.
set -euo pipefail
DEFAULT_BASE='https://glimcastor.com/slop-block'
BASE="${SLOP_BLOCK_KIT_BASE:-$DEFAULT_BASE}"
TAG="${1:-v1.0.1}"
DEST="${2:-/workspace/slop-block/kit}"
TMP="$(mktemp -d)"; NEW=""; LOCK=""; SWAPPED=0; PREV=""
cleanup() {
  rm -rf "$TMP"
  if [ -n "$NEW" ] && [ -d "$NEW" ]; then rm -rf "$NEW"; fi
  if [ "$SWAPPED" = "1" ] && [ -n "$PREV" ] && [ -d "$PREV" ] && [ ! -d "$DEST" ]; then
    mv "$PREV" "$DEST" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
fail() { echo "install failed: $*; $DEST left as it was" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "python3 is required"

if [ "${SLOP_BLOCK_KIT_REQUIRE_PIN:-0}" = "1" ] && [ -z "${SLOP_BLOCK_KIT_SHA256:-}" ]; then
  fail "SLOP_BLOCK_KIT_SHA256 is required when SLOP_BLOCK_KIT_REQUIRE_PIN=1"
fi

if [ -n "${SLOP_BLOCK_KIT_TARBALL:-}" ]; then
  cp "$SLOP_BLOCK_KIT_TARBALL" "$TMP/kit.tar.gz" || fail "can't read $SLOP_BLOCK_KIT_TARBALL"
  echo "note: installing from local tarball $SLOP_BLOCK_KIT_TARBALL"
else
  case "$BASE" in *'{{'*) fail "the release URL is not set; set SLOP_BLOCK_KIT_BASE" ;; esac
  curl -fsSL "${BASE%/}/$TAG/slop-block-kit-$TAG.tar.gz" -o "$TMP/kit.tar.gz" 2>/dev/null \
    || fail "could not download ${BASE%/}/$TAG/slop-block-kit-$TAG.tar.gz"
fi

if [ -n "${SLOP_BLOCK_KIT_SHA256:-}" ]; then
  GOT_SUM="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$TMP/kit.tar.gz")"
  EXP_SUM="$(printf '%s' "$SLOP_BLOCK_KIT_SHA256" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
  [ "$GOT_SUM" = "$EXP_SUM" ] || fail "tarball sha256 mismatch: got $GOT_SUM, expected $EXP_SUM"
else
  echo "note: SLOP_BLOCK_KIT_SHA256 not set; set SLOP_BLOCK_KIT_SHA256=<sha256 from glimcastor.com/slop-block/> to authenticate the archive" >&2
fi

# Acquire an OS-managed exclusive flock held on FD 9 for the entire verify+swap lifetime.
mkdir -p "$(dirname "$DEST")"
LOCK="${DEST}.install.flock"
exec 9>>"$LOCK"
python3 - <<'PY' || fail "another install is in progress ($LOCK held for 15s)"
import fcntl, sys, time
deadline = time.monotonic() + 15.0
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.1)
PY

NEW="$(mktemp -d "${DEST}.new-XXXXXX")"
python3 - "$TMP/kit.tar.gz" "$TAG" "$NEW" <<'PY' || fail "archive verification or extraction failed"
import hashlib, os, pathlib, re, sys, tarfile

tar_path, want_tag, dest_dir = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
with tarfile.open(tar_path, "r:gz") as tf:
    members = tf.getmembers()
    files = {}
    prefix = None
    for m in members:
        name = m.name
        while name.startswith("./"):
            name = name[2:]
        if not name or name == ".":
            continue
        if name.startswith("/") or name.startswith("\\"):
            raise SystemExit(f"unsafe absolute path in archive: {m.name}")
        parts = pathlib.PurePosixPath(name).parts
        if any(p in ("..", "") for p in parts):
            raise SystemExit(f"unsafe traversal path in archive: {m.name}")
        if not (m.isreg() or m.isdir()):
            raise SystemExit(f"unsupported archive member type: {m.name}")
        if m.isdir():
            continue
        if prefix is None:
            prefix = parts[0] if len(parts) > 1 and parts[0].startswith("slop-block-kit-") else ""
        if prefix:
            if parts[0] != prefix or len(parts) < 2:
                raise SystemExit(f"unexpected top-level member: {m.name}")
            rel = "/".join(parts[1:])
        else:
            rel = "/".join(parts)
        if rel in files:
            raise SystemExit(f"duplicate archive member: {rel}")
        fobj = tf.extractfile(m)
        if fobj is None:
            raise SystemExit(f"unreadable member: {m.name}")
        files[rel] = (fobj.read(), m.mode)

if "SHA256SUMS" not in files or "VERSION" not in files:
    raise SystemExit("tarball layout unexpected (missing SHA256SUMS or VERSION)")

got_tag = files["VERSION"][0].decode("utf-8", errors="replace").strip()
if got_tag != want_tag:
    raise SystemExit(f"VERSION is {got_tag}, expected {want_tag}")

listed = {}
for line in files["SHA256SUMS"][0].decode("utf-8", errors="replace").splitlines():
    line = line.strip()
    if not line:
        continue
    m = re.fullmatch(r"([0-9a-f]{64})\s+[\* ]?(.+)", line)
    if not m:
        raise SystemExit(f"malformed SHA256SUMS line: {line}")
    listed[m.group(2)] = m.group(1)

actual_keys = {k for k in files if k != "SHA256SUMS"}
extra = sorted(actual_keys - set(listed))
missing = sorted(set(listed) - actual_keys)
if extra:
    raise SystemExit(f"files not covered by SHA256SUMS: {' '.join(extra)}")
if missing:
    raise SystemExit(f"files missing from archive: {' '.join(missing)}")

for rel, want_sha in listed.items():
    got_sha = hashlib.sha256(files[rel][0]).hexdigest()
    if got_sha != want_sha:
        raise SystemExit(f"checksum mismatch for {rel}")

for rel, (data, mode) in files.items():
    out = dest_dir / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    os.chmod(out, 0o755 if (mode & 0o111) else 0o644)
PY

chmod +x "$NEW/sync.py" "$NEW/install.sh" "$NEW/build-release.sh" "$NEW/tests/"*.py
PYTHONDONTWRITEBYTECODE=1 python3 "$NEW/tests/run_all.py" > "$TMP/selfcheck.log" 2>&1 || { cat "$TMP/selfcheck.log"; fail "self-check of the new kit failed"; }
PYTHONDONTWRITEBYTECODE=1 python3 "$NEW/sync.py" version > /dev/null || fail "sync.py does not start"

if [ -d "$DEST" ]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  PREV="$DEST.prev-${TS}-$$"
  n=1
  while [ -e "$PREV" ]; do PREV="$DEST.prev-${TS}-$$-$n"; n=$((n + 1)); done
  SWAPPED=1
  mv "$DEST" "$PREV"
fi
if ! mv "$NEW" "$DEST"; then
  if [ -n "$PREV" ] && [ -d "$PREV" ]; then mv "$PREV" "$DEST"; fi
  SWAPPED=0
  fail "could not move the new kit into place (previous kit restored)"
fi
SWAPPED=0
NEW=""
tail -1 "$TMP/selfcheck.log"
echo "slop-block-kit $TAG installed at $DEST${PREV:+ (previous kit kept at $PREV)}"
