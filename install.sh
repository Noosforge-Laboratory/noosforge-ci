#!/bin/sh
# Copies the bot to ~/.local/share/noosforge-ci/bin so the service never runs out of a working checkout.
# It installs no service, timer or cron, and it does not create or change any config file.
# It refuses to copy unless the checkout is clean and HEAD is exactly origin/main (so only reviewed code is installed).
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
git -C "$SRC" fetch -q origin main
if [ -n "$(git -C "$SRC" status --porcelain)" ]; then
  echo "refusing: $SRC has uncommitted changes" >&2; exit 1
fi
if [ "$(git -C "$SRC" rev-parse HEAD)" != "$(git -C "$SRC" rev-parse origin/main)" ]; then
  echo "refusing: HEAD is not origin/main (pull main first)" >&2; exit 1
fi
DEST="${HOME}/.local/share/noosforge-ci/bin"
mkdir -p "$DEST"
rm -rf "$DEST/noosforge_ci.new"
mkdir -p "$DEST/noosforge_ci.new"
for f in "$SRC"/noosforge_ci/*.py; do
  install -m 0644 "$f" "$DEST/noosforge_ci.new/$(basename "$f")"
done
mkdir -p "$DEST/noosforge_ci.new/data"
for f in egress.sh python3.sh; do
  install -m 0755 "$SRC/noosforge_ci/data/$f" "$DEST/noosforge_ci.new/data/$f"
done
rm -rf "$DEST/noosforge_ci"
mv "$DEST/noosforge_ci.new" "$DEST/noosforge_ci"
install -m 0755 "$SRC/noosforge-ci" "$DEST/noosforge-ci"
echo "copied the bot to $DEST"
echo "next (your decision): see 'Install' in $SRC/README.md and docs/CUTOVER.md"
