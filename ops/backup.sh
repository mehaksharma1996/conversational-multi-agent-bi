#!/usr/bin/env sh
# Back up the audit-log volume to <dir>/audit-<UTC timestamp>.tar.gz (default: ./backups).
#
# Only the audit log is backed up here. Workspace state (bi-data) holds user content and has
# its own verified backup and restore, scripts/workspace_backup.py (ADR 0022); see
# "Backup and restore (workspace state)" in docs/operations/local-containers.md.
#
# Runs as the calling host user (no root, no extra capabilities); audit files are
# world-readable inside the volume.
set -eu

cd "$(dirname "$0")/.."
dest="${1:-backups}"
mkdir -p "$dest"
dest_abs="$(cd "$dest" && pwd)"
archive="audit-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"

docker compose run --rm --no-deps \
  --user "$(id -u):$(id -g)" \
  -v "$dest_abs:/backup" \
  -e "ARCHIVE=$archive" \
  --entrypoint sh api \
  -c 'tar czf "/backup/$ARCHIVE" -C /audit .'

echo "Backup written to $dest/$archive"
