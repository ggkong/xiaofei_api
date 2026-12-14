#!/usr/bin/env python3
"""Bounded oldest-first capacity cleanup for the existing archive schema.

This host-side job uses Docker/psql; it never reads API credentials or message
contents into its logs. Run --dry-run first. Deletion requires enabled=true.
"""
import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

GIB = 1024 ** 3
GC_LOCK = 24925001  # The same exclusive/shared lock used by capture and transfer.


def validate(config):
    config.setdefault("gc_batch_size", 32)
    required = {
        "enabled": bool, "container": str, "database": str, "user": str,
        "data_path": str, "state_path": str, "lock_path": str,
        "trigger_bytes": int, "target_bytes": int, "low_free_bytes": int,
        "target_free_bytes": int, "protect_days": int, "batch_size": int,
        "max_batches": int, "gc_batch_size": int,
    }
    for key, kind in required.items():
        if type(config.get(key)) is not kind:
            raise ValueError("Invalid capacity setting: " + key)
    for key in ["container", "database", "user"]:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", config[key]):
            raise ValueError("Invalid database target")
    if not 0 < config["target_bytes"] < config["trigger_bytes"]:
        raise ValueError("Capacity target must be below its trigger")
    if not 512 * 1024 ** 2 <= config["low_free_bytes"] < config["target_free_bytes"]:
        raise ValueError("Invalid free-space reserve")
    if not 1 <= config["protect_days"] <= 3650:
        raise ValueError("Protect at least the most recent day")
    if not 1 <= config["batch_size"] <= 500 or not 1 <= config["gc_batch_size"] <= 500 or not 1 <= config["max_batches"] <= 200:
        raise ValueError("Cleanup must use bounded batches")
    for key in ["data_path", "state_path", "lock_path"]:
        if not Path(config[key]).is_absolute():
            raise ValueError("Use absolute operational paths")
    return config


class Database:
    def __init__(self, config):
        self.config = config

    def execute(self, query, timeout=90):
        c = self.config
        result = subprocess.run(
            ["docker", "exec", "-i", c["container"], "psql", "-X", "-qAt",
             "-v", "ON_ERROR_STOP=1", "-U", c["user"], "-d", c["database"]],
            input=query, text=True, capture_output=True, timeout=timeout,
            check=False,
        )
        if result.returncode:
            # Errors may contain database values. Persist only the failure class.
            if any(term in result.stderr for term in ["lock timeout", "statement timeout", "transaction timeout"]):
                raise RuntimeError("Archive maintenance deferred: database busy")
            raise RuntimeError("Archive capacity SQL failed; no further batches run")
        rows = [line for line in result.stdout.splitlines() if line.startswith("{")]
        return json.loads(rows[-1]) if rows else None

    def snapshot(self):
        # pg_column_size reads stored (compressed) lengths from TOAST pointers.
        # This deliberately excludes dead tuples: VACUUM makes their capacity
        # reusable without needing a second full-size table on the same disk.
        return self.execute("""
BEGIN READ ONLY;
SET LOCAL statement_timeout='30s';
SELECT json_build_object(
 'records',(SELECT count(*) FROM conversation_archives),
 'oldest',(SELECT min(created_at) FROM conversation_archives),
 'newest',(SELECT max(created_at) FROM conversation_archives),
 'live_bytes',
   (SELECT COALESCE(sum(pg_column_size(request_body)::bigint+
     pg_column_size(response_body)::bigint+512),0) FROM conversation_archives)+
   (SELECT COALESCE(sum(pg_column_size(payload)::bigint+
     pg_column_size(search_text)::bigint+160),0) FROM conversation_archive_blocks),
 'allocated_bytes',pg_total_relation_size('conversation_archives')+
    pg_total_relation_size('conversation_archive_blocks'));
COMMIT;
""")

    def delete_oldest(self):
        c = self.config
        # Deleting one record may release thousands of block references. Queue
        # their hashes atomically; process them in independent small GC batches.
        # Capture/transfer may keep using shared locks during this transaction.
        return self.execute(f"""
BEGIN;
SET LOCAL lock_timeout='250ms';
SET LOCAL statement_timeout='1s';
SET LOCAL transaction_timeout='1500ms';
SELECT pg_advisory_xact_lock_shared({GC_LOCK});
CREATE TEMP TABLE capacity_rows ON COMMIT DROP AS
 SELECT c.id,c.created_at,
  CASE WHEN c.storage_version=1 THEN c.request_body->'_refs' ELSE '[]'::jsonb END AS req,
  CASE WHEN c.storage_version=1 THEN c.response_body->'_refs' ELSE '[]'::jsonb END AS resp
 FROM conversation_archives c
 WHERE c.created_at < NOW()-make_interval(days=>{c['protect_days']})
  AND c.local_archive_device=''
  AND NOT EXISTS(SELECT 1 FROM conversation_archive_blocks b
   WHERE b.last_checked_at>NOW() AND c.storage_version=1
    AND (c.request_body->'_refs' ? b.hash OR c.response_body->'_refs' ? b.hash))
 ORDER BY c.created_at,c.id LIMIT {c['batch_size']} FOR UPDATE OF c;
CREATE TEMP TABLE capacity_refs ON COMMIT DROP AS
 SELECT DISTINCT jsonb_array_elements_text(
  CASE WHEN jsonb_typeof(refs)='array' THEN refs ELSE '[]'::jsonb END) AS hash
 FROM (SELECT req AS refs FROM capacity_rows UNION ALL SELECT resp FROM capacity_rows) r;
INSERT INTO conversation_archive_capacity_gc(hash) SELECT hash FROM capacity_refs
 ON CONFLICT(hash) DO NOTHING;
DELETE FROM conversation_archives c USING capacity_rows old WHERE c.id=old.id;
SELECT json_build_object('deleted_records',(SELECT count(*) FROM capacity_rows),
 'oldest_deleted',(SELECT min(created_at) FROM capacity_rows),
 'newest_deleted',(SELECT max(created_at) FROM capacity_rows),
 'queued_blocks',(SELECT count(*) FROM capacity_refs),'deleted_blocks',0);
COMMIT;
""")

    def ensure_queue(self):
        self.execute("""
SET lock_timeout='250ms';
CREATE TABLE IF NOT EXISTS conversation_archive_capacity_gc (
 hash VARCHAR(64) PRIMARY KEY, queued_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE INDEX IF NOT EXISTS idx_archive_capacity_gc_queue
 ON conversation_archive_capacity_gc(queued_at,hash);
""")

    def queue_status(self):
        return self.execute("""
SELECT json_build_object('pending',count(*),'ready',
 count(*) FILTER(WHERE b.hash IS NULL OR b.last_checked_at<=NOW()))
 FROM conversation_archive_capacity_gc q
 LEFT JOIN conversation_archive_blocks b ON b.hash=q.hash;
""")

    def collect_blocks(self):
        c = self.config
        # The exclusive lock serializes rechecking/dequeuing with every capture,
        # transfer and record deletion. Referenced blocks can leave the queue:
        # deleting their last remaining record will enqueue them again.
        return self.execute(f"""
BEGIN;
SET LOCAL lock_timeout='250ms';
SET LOCAL statement_timeout='1s';
SET LOCAL transaction_timeout='1500ms';
SELECT pg_advisory_xact_lock({GC_LOCK});
CREATE TEMP TABLE capacity_gc_batch ON COMMIT DROP AS
 SELECT q.hash FROM conversation_archive_capacity_gc q
 LEFT JOIN conversation_archive_blocks b ON b.hash=q.hash
 WHERE b.hash IS NULL OR b.last_checked_at<=NOW()
 ORDER BY q.queued_at,q.hash LIMIT {c['gc_batch_size']} FOR UPDATE OF q;
WITH removed AS (
 DELETE FROM conversation_archive_blocks b USING capacity_gc_batch refs
 WHERE b.hash=refs.hash AND b.last_checked_at<=NOW()
 AND NOT EXISTS(SELECT 1 FROM conversation_archives c WHERE c.storage_version=1
   AND (c.request_body->'_refs' ? b.hash OR c.response_body->'_refs' ? b.hash))
 RETURNING b.hash)
SELECT json_build_object('deleted_records',0,'deleted_blocks',(SELECT count(*) FROM removed),
 'processed_blocks',(SELECT count(*) FROM capacity_gc_batch));
DELETE FROM conversation_archive_capacity_gc q USING capacity_gc_batch refs WHERE q.hash=refs.hash;
COMMIT;
""")

    def vacuum(self):
        # No FULL rewrite, no database restart, and no long exclusive table lock.
        self.execute("""
SET lock_timeout='1s';
SET statement_timeout='180s';
VACUUM (ANALYZE, TRUNCATE FALSE) conversation_archives (id,created_at,storage_version,local_archive_device);
VACUUM (ANALYZE, TRUNCATE FALSE) conversation_archive_blocks (hash,last_checked_at);
""", timeout=390)


def free_bytes(path):
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def should_start(config, snapshot, free):
    return config["enabled"] and (
        snapshot["live_bytes"] > config["trigger_bytes"] or free < config["low_free_bytes"]
    ) and snapshot["live_bytes"] > config["target_bytes"]


def reached_target(config, snapshot, free):
    # Deleted PostgreSQL space can be reusable inside its existing files. Never
    # keep deleting below the archive target because unrelated files fill disk.
    return snapshot["live_bytes"] <= config["target_bytes"] or (
        snapshot["live_bytes"] <= config["trigger_bytes"] and free >= config["target_free_bytes"]
    )


def save_state(path, result):
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(target)


def run_cleanup(config, database, dry_run=False, measure_free=free_bytes):
    started = time.monotonic()
    before = database.snapshot()
    free_before = measure_free(config["data_path"])
    result = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "success": True, "dry_run": dry_run, "before": before,
              "free_before": free_before, "deleted_records": 0, "deleted_blocks": 0,
              "batches": [], "protected_recent_days": config["protect_days"]}
    after = before
    if not dry_run and config["enabled"]:
        database.ensure_queue()
        deleting = should_start(config, before, free_before)
        # Do not generate DELETE/WAL work while the filesystem is critically full.
        if (deleting or database.queue_status()["ready"]) and free_before < 512 * 1024 ** 2:
            raise RuntimeError("Free at least 512 MiB of build cache before archive cleanup")
        try:
            for attempt in range(config["max_batches"]):
                queue = database.queue_status()
                collecting = queue["ready"] > 0
                if not collecting and not deleting:
                    break
                try:
                    batch = database.collect_blocks() if collecting else database.delete_oldest()
                except RuntimeError as error:
                    # Slow/cold indexes must not hold capture's GC lock for
                    # longer than its two-second save deadline. Retry a smaller
                    # batch after the whole timed-out transaction rolled back.
                    if "database busy" not in str(error):
                        raise
                    key = "gc_batch_size" if collecting else "batch_size"
                    if database.config[key] <= 1:
                        result["deferred"] = "Database busy; retry on the next timer run"
                        break
                    database.config = {**database.config, key: max(1, database.config[key]//2)}
                    time.sleep(0.2)
                    continue
                result["batches"].append(batch)
                result["deleted_records"] += batch["deleted_records"]
                result["deleted_blocks"] += batch["deleted_blocks"]
                # Persist committed progress even if a later batch is deferred.
                save_state(config["state_path"], {**result, "in_progress": True})
                if not collecting and batch["deleted_records"] == 0:
                    deleting = False
                # The full stored-size scan is relatively expensive. Refresh
                # it every ten small transactions, and always once at the end.
                if attempt % 10 == 0 or len(result["batches"]) == 1:
                    after = database.snapshot()
                    if reached_target(config, after, measure_free(config["data_path"])):
                        deleting = False
                if measure_free(config["data_path"]) < 768 * 1024 ** 2:
                    break
                if time.monotonic()-started > 600:
                    break
        finally:
            if result["deleted_records"] or result["deleted_blocks"]:
                database.vacuum()
        after = database.snapshot()
        result["garbage_queue"] = database.queue_status()
    free_after = measure_free(config["data_path"])
    result.update({"after": after, "free_after": free_after,
                   "low_filesystem_space": free_after < config["low_free_bytes"],
                   "reusable_bytes_reclaimed": max(0, before["live_bytes"]-after["live_bytes"]),
                   "duration_seconds": round(time.monotonic()-started, 2)})
    if not dry_run:
        save_state(config["state_path"], result)
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/sub2api-archive-retention.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = validate(json.loads(Path(args.config).read_text()))
    Path(config["lock_path"]).parent.mkdir(parents=True, exist_ok=True)
    with open(config["lock_path"], "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"skipped": "cleanup already running"}))
            return
        try:
            result = run_cleanup(config, Database(config), args.dry_run)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            print(json.dumps({"success": False, "error": str(error) if isinstance(error, RuntimeError) else "Database operation timed out"}))
            sys.exit(1)
        # Only counts, timestamps and sizes leave the private state file.
        print(json.dumps({k: v for k, v in result.items() if k != "batches"}))


if __name__ == "__main__":
    main()
