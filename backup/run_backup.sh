#!/bin/bash
# Creates one verified MySQL dump for a retention tier and prunes old dumps.
# `catch-up` makes each scheduled dump whose time has come but is not backed up.
#
# Usage: run_backup.sh <daily|monthly|yearly|manual|catch-up> [keep]
set -euo pipefail

ENV_FILE=/etc/naiteca-backup.env
# shellcheck source=/dev/null
[ -f "$ENV_FILE" ] && source "$ENV_FILE"

log() { echo "[backup] $(date '+%Y-%m-%d %H:%M:%S') $*"; }

valid_dump_shape() {
    local path="$1"
    gzip -t "$path" 2>/dev/null || return 1
    gzip -cd "$path" | awk '
        /^CREATE TABLE `/ { tables = 1 }
        /^INSERT INTO `alembic_version` VALUES/ { revision = 1 }
        /^-- Dump completed/ { complete = 1 }
        END { exit !(tables && revision && complete) }
    '
}

TIER="${1:?usage: run_backup.sh <daily|monthly|yearly|manual|catch-up> [keep]}"

if [ "$TIER" = catch-up ]; then
    failed=0
    shopt -s nullglob
    # tier, period in the file name, clock and scheduled time: 02:30, day 1 at 03:30, 1 January at 04:30.
    for slot in "daily %Y%m%d %H%M 0230" "monthly %Y%m %d%H%M 010330" "yearly %Y %m%d%H%M 01010430"; do
        read -r tier period clock due <<< "$slot"
        [[ "$(date "+$clock")" < "$due" ]] && continue
        found=0
        candidates=("${BACKUP_DIR:-/backups}/$tier"/naiteca_"$tier"_"$(date "+$period")"*.sql.gz)
        for candidate in "${candidates[@]}"; do
            if valid_dump_shape "$candidate"; then
                found=1
                break
            fi
        done
        if (( found )); then
            continue
        fi
        "$0" "$tier" || failed=1
    done
    shopt -u nullglob
    exit "$failed"
fi

case "$TIER" in
    daily) KEEP="${2:-${BACKUP_KEEP_DAILY:-7}}" ;;
    monthly) KEEP="${2:-${BACKUP_KEEP_MONTHLY:-12}}" ;;
    yearly) KEEP="${2:-${BACKUP_KEEP_YEARLY:-5}}" ;;
    manual) KEEP="${2:-10}" ;;
    *)
        echo "[backup] unknown tier '$TIER' (use daily, monthly, yearly, manual or catch-up)" >&2
        exit 2
        ;;
esac

BACKUP_ROOT="${BACKUP_DIR:-/backups}"
mkdir -p "$BACKUP_ROOT/manual"
exec 9>"$BACKUP_ROOT/manual/.backup-operation.lock"
flock -x 9

# The API marks restores until they finish: a half-replaced database must not become a scheduled copy.
if [ "$TIER" != manual ] && [ -e "$BACKUP_ROOT/manual/.restore-in-progress" ]; then
    log "skipping $TIER: a restore is in progress or was cut short; retrying at the next check"
    exit 1
fi

TARGET_DIR="$BACKUP_ROOT/$TIER"
mkdir -p "$TARGET_DIR"
TARGET="$TARGET_DIR/naiteca_${TIER}_$(date '+%Y%m%d_%H%M%S').sql.gz"
PARTIAL="$TARGET.partial"
WORK="$(mktemp -d "$TARGET_DIR/.naiteca-${TIER}.XXXXXX")"
EXPECTED_TABLES="$WORK/expected-tables"
DUMPED_TABLES="$WORK/dumped-tables"
trap 'rm -f "$PARTIAL"; rm -rf "$WORK"' EXIT

export MYSQL_PWD="${MYSQL_PASSWORD:?MYSQL_PASSWORD is required}"
MYSQL_DATABASE_NAME="${MYSQL_DATABASE:-naiteca}"
MYSQL_ARGS=(
    --host="${MYSQL_HOST:-db}"
    --port="${MYSQL_PORT:-3306}"
    --user="${MYSQL_USER:-naiteca}"
    --protocol=TCP
    --skip-ssl
)

log "creating $TARGET"
mysqldump \
    "${MYSQL_ARGS[@]}" \
    --single-transaction \
    --quick \
    --no-tablespaces \
    --hex-blob \
    --default-character-set=utf8mb4 \
    "$MYSQL_DATABASE_NAME" | gzip -9 > "$PARTIAL"
gzip -t "$PARTIAL"
if ! valid_dump_shape "$PARTIAL"; then
    log "incomplete dump: the backup has not been published"
    exit 1
fi

mysql \
    "${MYSQL_ARGS[@]}" \
    --batch \
    --skip-column-names \
    "$MYSQL_DATABASE_NAME" \
    -e "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'" \
    | sort -u > "$EXPECTED_TABLES"
gzip -cd "$PARTIAL" \
    | sed -n 's/^CREATE TABLE `\([^`]*\)`.*/\1/p' \
    | sort -u > "$DUMPED_TABLES"
if [ ! -s "$EXPECTED_TABLES" ]; then
    log "could not enumerate the database tables: the backup has not been published"
    exit 1
fi
if ! cmp -s "$EXPECTED_TABLES" "$DUMPED_TABLES"; then
    log "table list in dump does not match MySQL: the backup has not been published"
    exit 1
fi

mv "$PARTIAL" "$TARGET"
rm -rf "$WORK"
trap - EXIT
log "done: $(du -h "$TARGET" | cut -f1)"

mapfile -t dumps < <(ls -1t "$TARGET_DIR"/naiteca_"$TIER"_*.sql.gz 2>/dev/null || true)
for old in "${dumps[@]:$KEEP}"; do
    log "pruning $(basename "$old")"
    rm -f -- "$old"
done
