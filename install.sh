#!/bin/sh
# Installs a COPY of the bot from this working tree into a new versioned directory and swaps the `current` symlink
# atomically, so a running daemon (which started from its own version) never loses the files it mounts. The previous two
# versions are kept. Nothing else is touched: no service, timer, cron or config file is installed or enabled.
# Refuses when this is a git checkout with uncommitted changes (only committed code is installed). No remote is needed.
# After an install the service must be restarted to use the new version: systemctl --user restart noosforge-ci.service
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
if git -C "$SRC" rev-parse --git-dir >/dev/null 2>&1; then
  if [ -n "$(git -C "$SRC" status --porcelain)" ]; then
    echo "refusing: $SRC has uncommitted changes" >&2; exit 1
  fi
  REV=$(git -C "$SRC" rev-parse --short=8 HEAD)
else
  REV=tree
fi
BASE="${HOME}/.local/share/noosforge-ci/bin"
VERSIONS="$BASE/versions"
VER="$(date +%Y%m%d-%H%M%S-%N)-$REV"
DEST="$VERSIONS/$VER"
mkdir -p "$VERSIONS"
mkdir -p "$DEST/noosforge_ci/data"
for f in "$SRC"/noosforge_ci/*.py; do
  install -m 0644 "$f" "$DEST/noosforge_ci/$(basename "$f")"
done
for f in egress.sh python3.sh; do
  install -m 0755 "$SRC/noosforge_ci/data/$f" "$DEST/noosforge_ci/data/$f"
done
install -m 0755 "$SRC/noosforge-ci" "$DEST/noosforge-ci"
# atomic swap of the `current` symlink
ln -s "versions/$VER" "$BASE/current.new"
mv -T "$BASE/current.new" "$BASE/current"
# keep the newest three versions (the one just installed and the previous two)
ls -1 "$VERSIONS" | sort | head -n -3 | while read -r old; do
  [ -n "$old" ] && rm -rf "$VERSIONS/$old"
done
echo "installed version $VER; $BASE/current -> versions/$VER"
echo "restart the service to use it: systemctl --user restart noosforge-ci.service"
echo "next (your decision): see 'Install' in $SRC/README.md and docs/CUTOVER.md"
