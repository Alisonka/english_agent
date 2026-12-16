#!/usr/bin/env bash
# Dump the english_agent database (custom format, for pg_restore), check the dump, keep the newest
# ones, copy the new one off the server when a remote is set, and record the time for the watchdog.
#
#   scripts/pg_backup.sh                   # -> ~/backups/english_agent/english_agent-<UTC time>.dump
#   BACKUP_DIR=/srv/backups BACKUP_KEEP=30 scripts/pg_backup.sh
#   BACKUP_REMOTE=s3:my-bucket/english_agent scripts/pg_backup.sh     # + an off-site copy (any rclone remote)
#
# Restore: docker compose exec -T postgres pg_restore -U english_agent -d english_agent --clean < <file>.dump
set -euo pipefail

cd "$(dirname "$0")/.."
backup_dir="${BACKUP_DIR:-$HOME/backups/english_agent}"
keep="${BACKUP_KEEP:-14}"

mkdir -p "$backup_dir"
target="$backup_dir/english_agent-$(date -u +%Y%m%dT%H%M%SZ).dump"
# Write to a temp name first so a failed dump never counts as one of the kept backups, and remove
# what a failed run leaves behind: the rotation below only knows finished dumps.
trap 'rm -f "$target.partial"' EXIT
docker compose exec -T postgres pg_dump -U english_agent -d english_agent -Fc > "$target.partial"
# An archive whose table of contents cannot be read cannot be restored: it must not push out a good one.
docker compose exec -T postgres pg_restore --list < "$target.partial" > /dev/null
mv "$target.partial" "$target"

ls -1t "$backup_dir"/english_agent-*.dump | tail -n +"$((keep + 1))" | xargs -r rm --

# The server's own disk is no backup of the server: with BACKUP_REMOTE the dump also goes off it.
if [ -n "${BACKUP_REMOTE:-}" ]; then
    rclone copy "$target" "$BACKUP_REMOTE"
fi

# Any failure above exits before this line, so the time only moves for a backup that is whole (and
# off-site, when asked): the bot alerts the admin once it goes stale (english_agent.watchdog).
docker compose exec -T redis redis-cli SET ops:last_backup "$(date +%s)" > /dev/null
echo "backup written: $target"
