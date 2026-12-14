FROM debian:bookworm-slim

# cron schedules MySQL dumps and flock serializes backup operations.
RUN apt-get update \
    && apt-get install -y --no-install-recommends cron default-mysql-client gzip tzdata util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY run_backup.sh /usr/local/bin/run_backup.sh
COPY entrypoint.sh /usr/local/bin/backup-entrypoint.sh
RUN chmod +x /usr/local/bin/run_backup.sh /usr/local/bin/backup-entrypoint.sh

VOLUME ["/backups"]

ENTRYPOINT ["/usr/local/bin/backup-entrypoint.sh"]
