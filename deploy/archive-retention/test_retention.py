import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock

import retention


def config():
    return json.loads(Path(__file__).with_name("config.example.json").read_text())


class CapacityPolicyTests(unittest.TestCase):
    def test_low_disk_cannot_delete_everything_below_archive_target(self):
        c = config(); c["enabled"] = True
        snapshot = {"live_bytes": c["target_bytes"] - 1}
        self.assertFalse(retention.should_start(c, snapshot, 0))
        self.assertTrue(retention.reached_target(c, snapshot, 0))
        snapshot["live_bytes"] = c["trigger_bytes"] + 1
        self.assertTrue(retention.should_start(c, snapshot, c["target_free_bytes"]))
        c["enabled"] = False
        self.assertFalse(retention.should_start(c, snapshot, 0))

    def test_rejects_unsafe_or_unbounded_settings(self):
        for key, value in [("protect_days", 0), ("batch_size", 501),
                           ("max_batches", 201), ("enabled", 1),
                           ("container", "name;rm"), ("database", "bad\nname"),
                           ("target_bytes", 20 * retention.GIB)]:
            c = config(); c[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                retention.validate(c)

    def test_partial_failure_still_vacuums_committed_deletions(self):
        with tempfile.TemporaryDirectory() as directory:
            c = config(); c.update(enabled=True, state_path=directory+"/state.json")
            db = Mock()
            db.queue_status.return_value = {"ready": 0, "pending": 0}
            db.snapshot.return_value = {"live_bytes": c["trigger_bytes"]+1}
            db.delete_oldest.side_effect = [
                {"deleted_records": 250, "deleted_blocks": 10}, RuntimeError("busy")]
            with self.assertRaises(RuntimeError):
                retention.run_cleanup(c, db, measure_free=lambda _: c["target_free_bytes"])
            db.vacuum.assert_called_once()
            self.assertEqual(json.loads(Path(c["state_path"]).read_text())["deleted_records"], 250)

    def test_dry_run_never_mutates_or_writes_state(self):
        c = config(); c["enabled"] = True
        db = Mock(); db.snapshot.return_value = {"live_bytes": c["trigger_bytes"]+1}
        result = retention.run_cleanup(c, db, dry_run=True, measure_free=lambda _: retention.GIB)
        db.delete_oldest.assert_not_called(); db.vacuum.assert_not_called()
        self.assertEqual(result["deleted_records"], 0)

    def test_busy_transactions_retry_with_smaller_batches(self):
        with tempfile.TemporaryDirectory() as directory:
            c = config(); c.update(enabled=True, state_path=directory+"/state.json")
            db = Mock(); db.config = dict(c)
            db.queue_status.return_value = {"ready": 0, "pending": 0}
            db.snapshot.side_effect = [{"live_bytes": c["trigger_bytes"]+1}, {"live_bytes": c["target_bytes"]}, {"live_bytes": c["target_bytes"]}]
            db.delete_oldest.side_effect = [RuntimeError("Archive maintenance deferred: database busy"),
                {"deleted_records": 12, "deleted_blocks": 4}]
            result = retention.run_cleanup(c, db, measure_free=lambda _: c["target_free_bytes"])
            self.assertEqual(db.config["batch_size"], 12)
            self.assertEqual(result["deleted_records"], 12)
            db.vacuum.assert_called_once()


@unittest.skipUnless(os.getenv("ARCHIVE_RETENTION_TEST_DATABASE"), "Dedicated PostgreSQL test database not configured")
class PostgresRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name = os.environ["ARCHIVE_RETENTION_TEST_DATABASE"]
        if not name.startswith("archive_retention_test_") or not name.replace("_", "").isalnum():
            raise RuntimeError("Refusing retention tests outside the dedicated test database")
        cls.c = config(); cls.c.update(database=name, batch_size=1,
            container=os.getenv("ARCHIVE_RETENTION_TEST_CONTAINER", "sub2api-postgres"))
        cls.db = retention.Database(cls.c)

    def setUp(self):
        self.db.execute("""
DROP TABLE IF EXISTS conversation_archives,conversation_archive_blocks,conversation_archive_capacity_gc CASCADE;
DROP FUNCTION IF EXISTS retention_test_fail() CASCADE;
CREATE TABLE conversation_archives(id bigint PRIMARY KEY,created_at timestamptz,
 request_body jsonb,response_body jsonb,storage_version integer,
 local_archive_device text NOT NULL DEFAULT '');
CREATE TABLE conversation_archive_blocks(hash text PRIMARY KEY,payload bytea,
 search_text text,last_checked_at timestamptz);
INSERT INTO conversation_archive_blocks
 SELECT x,decode('ab','hex'),'synthetic',NOW()-interval '1 day'
 FROM unnest(ARRAY['shared','old-only','response-shared','fresh','held']) x;
UPDATE conversation_archive_blocks SET last_checked_at=NOW()+interval '2 hours' WHERE hash='held';
INSERT INTO conversation_archives VALUES
 (1,NOW()-interval '40 days','{"_refs":["shared","old-only","response-shared"]}','{"_refs":[]}',1,''),
 (2,NOW()-interval '30 days','{"_refs":["shared"]}','{"_refs":[]}',1,''),
 (3,NOW()-interval '1 day','{"_refs":["fresh"]}','{"_refs":["response-shared"]}',1,''),
 (4,NOW()-interval '50 days','{"_refs":["held"]}','{"_refs":[]}',1,''),
 (5,NOW()-interval '60 days','{"_refs":[]}','{"_refs":[]}',1,'paired-computer');
""")
        self.db.ensure_queue()

    def drain_queue(self):
        deleted = 0
        while self.db.queue_status()["ready"]:
            deleted += self.db.collect_blocks()["deleted_blocks"]
        return deleted

    def test_oldest_first_keeps_recent_shared_and_inflight_local_context(self):
        first = self.db.delete_oldest()
        self.assertEqual((first["deleted_records"], first["deleted_blocks"]), (1, 0))
        self.assertEqual(self.drain_queue(), 1)
        remaining = self.db.execute("SELECT json_build_object('ids',array_agg(id ORDER BY id)) FROM conversation_archives")
        self.assertEqual(remaining["ids"], [2, 3, 4, 5])
        blocks = self.db.execute("SELECT json_build_object('hashes',array_agg(hash ORDER BY hash)) FROM conversation_archive_blocks")
        self.assertIn("shared", blocks["hashes"]); self.assertIn("response-shared", blocks["hashes"])
        second = self.db.delete_oldest()
        self.assertEqual((second["deleted_records"], second["deleted_blocks"]), (1, 0))
        self.assertEqual(self.drain_queue(), 1)
        self.assertEqual(self.db.delete_oldest()["deleted_records"], 0)
        self.db.vacuum()
        self.assertEqual(self.db.snapshot()["records"], 3)
        broken = self.db.execute("""
SELECT json_build_object('missing',count(*)) FROM conversation_archives c
CROSS JOIN LATERAL jsonb_array_elements_text((c.request_body->'_refs')||(c.response_body->'_refs')) refs(hash)
LEFT JOIN conversation_archive_blocks b ON b.hash=refs.hash WHERE b.hash IS NULL;
""")
        self.assertEqual(broken["missing"], 0)

    def test_enqueue_failure_rolls_back_record_deletion(self):
        self.db.execute("""
CREATE FUNCTION retention_test_fail() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Synthetic test failure'; END; $$;
CREATE TRIGGER retention_test_failure BEFORE INSERT ON conversation_archive_capacity_gc
 FOR EACH ROW EXECUTE FUNCTION retention_test_fail();
""")
        with self.assertRaises(RuntimeError):
            self.db.delete_oldest()
        self.assertEqual(self.db.snapshot()["records"], 5)
        old = self.db.execute("SELECT json_build_object('present',count(*)) FROM conversation_archive_blocks WHERE hash='old-only'")
        self.assertEqual(old["present"], 1)

    def test_slow_gc_releases_capture_lock_and_preserves_retry_queue(self):
        self.db.delete_oldest()
        pending = self.db.queue_status()["pending"]
        self.db.execute("""
CREATE FUNCTION retention_test_fail() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN PERFORM pg_sleep(2); RETURN OLD; END; $$;
CREATE TRIGGER retention_test_failure BEFORE DELETE ON conversation_archive_blocks
 FOR EACH ROW EXECUTE FUNCTION retention_test_fail();
""")
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "database busy"):
            self.db.collect_blocks()
        self.assertLess(time.monotonic()-started, 2.5)
        self.assertEqual(self.db.snapshot()["records"], 4)
        self.assertEqual(self.db.queue_status()["pending"], pending)
        lock = self.db.execute("SELECT json_build_object('available',pg_try_advisory_lock(24925001))")
        self.assertTrue(lock["available"])

    def test_many_context_blocks_resume_across_gc_batches(self):
        self.db.execute("""
INSERT INTO conversation_archive_blocks
 SELECT 'large-'||n::text,decode('ab','hex'),'synthetic',NOW()-interval '1 day'
 FROM generate_series(1,250) n;
INSERT INTO conversation_archives VALUES
 (0,NOW()-interval '45 days',jsonb_build_object('_refs',
 (SELECT jsonb_agg('large-'||n::text) FROM generate_series(1,250) n)),
 '{"_refs":[]}',1,'');
""")
        self.db.delete_oldest()
        self.assertEqual(self.db.queue_status()["pending"], 250)
        first = self.db.collect_blocks()
        self.assertEqual(first["deleted_blocks"], self.c["gc_batch_size"])
        # A new process resumes the persistent queue after an interruption.
        self.db = retention.Database(self.c)
        self.assertEqual(self.drain_queue(), 250-self.c["gc_batch_size"])


if __name__ == "__main__":
    unittest.main()
