#!/bin/bash
# Saves the connection settings for cron, makes any dump that is due, installs the hourly
# check and runs cron in the foreground. With arguments (e.g. `run_backup.sh daily`) it runs them once.
set -euo pipefail

BACKUP_ROOT="${BACKUP_DIR:-/backups}"
ENV_FILE=/etc/naiteca-backup.env

if [ -n "${TZ:-}" ] && [ -f "/usr/share/zoneinfo/${TZ}" ]; then
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime
    echo "${TZ}" > /etc/timezone
fi

install -m 600 /dev/null "$ENV_FILE"
for name in MYSQL_HOST MYSQL_PORT MYSQL_USER MYSQL_PASSWORD MYSQL_DATABASE BACKUP_DIR \
    BACKUP_KEEP_DAILY BACKUP_KEEP_MONTHLY BACKUP_KEEP_YEARLY TZ; do
    if [ -n "${!name:-}" ]; then
        printf 'export %s=%q\n' "$name" "${!name}" >> "$ENV_FILE"
    fi
done

mkdir -p "$BACKUP_ROOT"/daily "$BACKUP_ROOT"/monthly "$BACKUP_ROOT"/yearly "$BACKUP_ROOT"/manual
# The API container (non-root) writes the on-demand dumps requested from the admin panel.
chown "${API_UID:-1000}:${API_UID:-1000}" "$BACKUP_ROOT/manual" || true

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

# One hourly check keeps each tier at its time and catches up on dumps missed while the stack was down.
cat > /etc/cron.d/naiteca-backup <<'CRON'
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 * * * *  root /usr/local/bin/run_backup.sh catch-up >> /proc/1/fd/1 2>&1
CRON
chmod 0644 /etc/cron.d/naiteca-backup

echo "[backup] schedule installed (TZ=${TZ:-UTC}), checked every hour at :30:"
echo "[backup]   daily   02:30          keep ${BACKUP_KEEP_DAILY:-7}"
echo "[backup]   monthly day 1 03:30    keep ${BACKUP_KEEP_MONTHLY:-12}"
echo "[backup]   yearly  1 Jan 04:30    keep ${BACKUP_KEEP_YEARLY:-5}"
echo "[backup]   a dump missed while the stack was down is made at the next check"
/usr/local/bin/run_backup.sh catch-up || echo "[backup] catch-up failed; it is retried every hour"
exec cron -f
