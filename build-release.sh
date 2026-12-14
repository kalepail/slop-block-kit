#!/usr/bin/env bash
# Maintainer tool. Regenerates SHA256SUMS and builds a deterministic LOCAL release tarball
# from an explicit allowlist of files. Works identically on Linux and macOS. Publishes nothing.
# usage: bash build-release.sh            -> writes release-out/slop-block-kit-<VERSION>.tar.gz and prints its SHA-256
#        bash build-release.sh --sums     -> only regenerate SHA256SUMS
set -euo pipefail
cd "$(dirname "$0")"
TAG="$(tr -d '[:space:]' < VERSION)"

FILES=(
  README.md
  VERSION
  build-release.sh
  install.sh
  sync.py
  tests/fixture.py
  tests/run_all.py
  tests/test_allday.py
  tests/test_b4ai.py
  tests/test_classify.py
  tests/test_daily.py
  tests/test_generic.py
  tests/test_hardening.py
  tests/test_ids.py
)

for f in "${FILES[@]}"; do
  [ -f "$f" ] || { echo "missing release file: $f" >&2; exit 1; }
done

python3 - "${FILES[@]}" > SHA256SUMS <<'PY'
import hashlib, sys
for path in sorted(sys.argv[1:]):
    h = hashlib.sha256(open(path, "rb").read()).hexdigest()
    print(f"{h}  {path}")
PY
echo "SHA256SUMS: $(wc -l < SHA256SUMS | tr -d ' ') files"
[ "${1:-}" = "--sums" ] && exit 0

mkdir -p release-out
OUT="release-out/slop-block-kit-$TAG.tar.gz"
python3 - "$TAG" "$OUT" SHA256SUMS "${FILES[@]}" <<'PY'
import gzip, hashlib, os, stat, sys, tarfile
tag, out_path, sums_path, *files = sys.argv[1:]
all_files = sorted(set(files + [sums_path]))
prefix = f"slop-block-kit-{tag}"
with open(out_path, "wb") as raw_fh, gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
    with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel in all_files:
            ti = tf.gettarinfo(rel, arcname=f"{prefix}/{rel}")
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = 0
            ti.pax_headers = {}
            mode = stat.S_IMODE(os.stat(rel).st_mode)
            ti.mode = 0o755 if (mode & 0o111) else 0o644
            with open(rel, "rb") as fh:
                tf.addfile(ti, fh)
digest = hashlib.sha256(open(out_path, "rb").read()).hexdigest()
print(out_path)
print(f"{digest}  {out_path}")
PY
