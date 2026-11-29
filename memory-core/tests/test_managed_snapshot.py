from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from memory_core.adapters.ingest import source_tags
from memory_core.memory_delete import schema as delete_schema, write_log
from memory_core.memory_evidence import RETIRED_RAW, raw_session, scope_key
from memory_core.memory_pipeline import MemoryPipeline
from memory_core.rawlog import RawLog
from memory_core.source_provenance import FIELDS
from memory_core.store import Store


def run_cli(request, script=None):
    args = ["-c", script] if script else ["-m", "memory_core.managed_snapshot"]
    package_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(package_root)}
    return subprocess.run(
        [sys.executable, "-X", "utf8", *args], input=json.dumps(request),
        encoding="utf-8", capture_output=True, check=False, env=env,
    )


def originals(sample):
    return {
        json.loads(line)["id"]: line
        for shard in sample.raw.glob("*.jsonl")
        for line in shard.read_bytes().splitlines(keepends=True)
    }


_INTERRUPTED_EXPORT = """
import os
from memory_core import managed_snapshot
original = managed_snapshot._read_record
calls = 0
def stop_after_first(*args):
    global calls
    calls += 1
    if calls == 2:
        os._exit(73)
    return original(*args)
managed_snapshot._read_record = stop_after_first
raise SystemExit(managed_snapshot.main())
"""


class ManagedSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp_path = Path(temp.name).resolve()
        self.tmp_path = tmp_path
        source = tmp_path / "source"
        source.mkdir()
        db = source / "index.db"
        raw = source / "archive"
        with closing(Store(db)) as store:
            log = RawLog(raw)
            pipeline = MemoryPipeline(SimpleNamespace(store=store, raw=log, lock=threading.RLock()), model=lambda *_: None)
            scope = dict(bot_id="111", persona="synthetic-source", conv_key="private:222")
            foreign = dict(scope, persona="other-persona")
            target = dict(bot_id="333", persona="synthetic-target", conv_key="private:444")
            start = 1700000000.123
            ids = [
                log.append(
                    raw_session(scope), role, text, start + pos, strict=True,
                    extra=dict(
                        source_tags(text, role, "direct" if role == "assistant" else "forward"),
                        observed_at="2023-11-15T07:13:20.123+09:00",
                    ),
                )
                for pos, (role, text) in enumerate([
                    ("user", "SYNTHETIC \u539f\u6587 A\nsecond line"),
                    ("user", "unapproved record in the same scope"),
                    ("assistant", "SYNTHETIC original B"),
                    ("user", "foreign persona with the same raw session"),
                ])
            ]
            pipeline.notice({**scope, "raw_ids": ids[:3]})
            pipeline.notice({**foreign, "raw_ids": ids[3:]})
            store.conn.execute("PRAGMA journal_mode=DELETE")
        isolated = tmp_path / "isolated"
        area = isolated / "case" / "snapshot"
        area.mkdir(parents=True)
        request = dict(source_scope=scope, test_scope=target, area="production_snapshot_copy",
                       raw_ids=[ids[2], ids[0]])
        registry = dict(
            version=1, source_index=str(db), archive_root=str(raw), isolation_root=str(isolated),
            areas={"production_snapshot_copy": dict(test_scope=target, directory="case/snapshot")},
            approval=dict(request),
        )
        credential = "synthetic-scope-credential-only-000000000"
        creds = tmp_path / "scope.json"
        creds.write_text(json.dumps(dict(version=1, credentials=[
            dict(sha256=hashlib.sha256(credential.encode()).hexdigest(), scopes=[scope]),
        ])), encoding="utf-8")
        registry_path = tmp_path / "registration.json"
        env = patch.dict(os.environ, {
            "MEMORY_SCOPE_CREDENTIALS_FILE": str(creds),
            "MEMORY_SNAPSHOT_REGISTRY_FILE": str(registry_path),
            "MEMORY_SNAPSHOT_SCOPE_CREDENTIAL": credential,
        })
        env.start()
        self.addCleanup(env.stop)
        self.sample = SimpleNamespace(db=db, raw=raw, area=area, ids=ids, request=request, registry=registry,
                                      registry_path=registry_path, credential=credential)

    def command(self, request=None, script=None):
        sample = self.sample
        sample.registry_path.write_text(json.dumps(sample.registry), encoding="utf-8")
        return run_cli(sample.request if request is None else request, script)

    def receipt(self, run, code=0):
        self.assertEqual(run.returncode, code, run.stderr or run.stdout)
        self.assertFalse(run.stderr, run.stderr)
        return json.loads(run.stdout)

    def assert_rejected_batch(self, run, reason=None):
        outcome = self.receipt(run, 1)
        self.assertEqual(set(outcome), {"status", "reason", "record_count"})
        self.assertEqual(outcome["status"], "rejected")
        self.assertEqual(outcome["record_count"], 0)
        if reason is not None:
            self.assertEqual(outcome["reason"], reason)
        for rid in self.sample.ids:
            self.assertNotIn(rid, run.stdout)
        self.assertNotIn("SYNTHETIC", run.stdout)
        self.assertEqual(list(self.sample.area.iterdir()), [])

    def test_cli_preserves_bytes_scope_and_hash_and_retry(self):
        sample = self.sample
        before = {p: p.read_bytes() for p in (sample.db, *sample.raw.iterdir())}
        result = self.receipt(self.command())
        self.assertEqual(set(result), {"status", "record_count", "byte_count", "sha256"})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["record_count"], 2)
        (copy,) = sample.area.iterdir()
        self.assertEqual(copy.name, "production_snapshot_copy.jsonl")
        contents = copy.read_bytes()
        self.assertEqual(len(contents), result["byte_count"])
        self.assertEqual(hashlib.sha256(contents).hexdigest(), result["sha256"])
        *lines, manifest = contents.splitlines(keepends=True)
        expected = originals(sample)
        self.assertEqual(lines, [expected[rid] for rid in sample.request["raw_ids"]])
        binding = json.loads(manifest)
        self.assertEqual(binding["source_scope"], sample.request["source_scope"])
        self.assertEqual(binding["test_scope"], sample.request["test_scope"])
        self.assertEqual(binding["area"], sample.request["area"])
        self.assertEqual(binding["payload_sha256"], hashlib.sha256(b"".join(lines)).hexdigest())
        self.assertEqual([tags["ingest_source_kind"] for tags in binding["source_tags"]], ["direct", "forward"])
        self.assertEqual(self.receipt(self.command()), result)
        self.assertEqual(list(sample.area.iterdir()), [copy])
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(set(sample.db.parent.iterdir()), {sample.db, sample.raw})

    def test_archive_reads_only_approved_byte_ranges(self):
        sample = self.sample
        from memory_core import managed_snapshot

        with closing(sqlite3.connect(sample.db)) as conn, conn:
            locations = [
                conn.execute("SELECT file, offset, size FROM memory_pipeline_raw WHERE raw_id=?", (rid,)).fetchone()
                for rid in sample.request["raw_ids"]
            ]
        actual = []
        open_path = Path.open

        class TrackedReader:
            def __init__(self, file, stream):
                self.file, self.stream = file, stream

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.stream.close()

            def seek(self, offset):
                self.stream.seek(offset)

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                actual.append((self.file, self.stream.tell(), size))
                return self.stream.read(size)

        def open_exact(path, mode="r", buffering=-1, **kwargs):
            stream = open_path(path, mode, buffering, **kwargs)
            if path.parent == sample.raw:
                self.assertEqual((mode, buffering), ("rb", 0))
                return TrackedReader(path.name, stream)
            return stream

        with patch.object(Path, "open", open_exact):
            self.assertEqual(managed_snapshot.export(sample.request, sample.registry, sample.credential)["record_count"], 2)
        self.assertEqual(actual, locations)

    def test_rejects_incomplete_source_before_opening_source(self):
        self._reject_before_opening_source("incomplete_source")

    def test_rejects_incomplete_test_before_opening_source(self):
        self._reject_before_opening_source("incomplete_test")

    def test_rejects_wrong_credential_before_opening_source(self):
        self._reject_before_opening_source("wrong_credential")

    def test_rejects_unregistered_before_opening_source(self):
        self._reject_before_opening_source("unregistered")

    def test_rejects_other_scope_before_opening_source(self):
        self._reject_before_opening_source("other_scope")

    def test_rejects_unapproved_id_before_opening_source(self):
        self._reject_before_opening_source("unapproved_id")

    def test_rejects_absolute_before_opening_source(self):
        self._reject_before_opening_source("absolute")

    def test_rejects_parent_before_opening_source(self):
        self._reject_before_opening_source("parent")

    def test_rejects_alias_before_opening_source(self):
        self._reject_before_opening_source("alias")

    def test_rejects_overlaps_source_before_opening_source(self):
        self._reject_before_opening_source("overlaps_source")

    def _reject_before_opening_source(self, change):
        sample = self.sample
        if change == "incomplete_source":
            sample.request["source_scope"] = {"bot_id": "111", "conv_key": "private:222"}
        elif change == "incomplete_test":
            sample.request["test_scope"] = {"bot_id": "333", "conv_key": "private:444"}
        elif change == "wrong_credential":
            credential_override = patch.dict(os.environ, {"MEMORY_SNAPSHOT_SCOPE_CREDENTIAL": "x" * 40})
            credential_override.start()
            self.addCleanup(credential_override.stop)
        elif change == "unregistered":
            sample.registry["areas"].clear()
        elif change == "other_scope":
            sample.registry["areas"]["production_snapshot_copy"]["test_scope"] = dict(
                sample.request["test_scope"], persona="other-target",
            )
        elif change == "unapproved_id":
            sample.request["raw_ids"] = [sample.ids[1]]
        else:
            area = sample.registry["areas"]["production_snapshot_copy"]
            if change == "absolute":
                area["directory"] = str(sample.area)
            elif change == "parent":
                area["directory"] = "../source"
            elif change == "overlaps_source":
                sample.registry["isolation_root"] = str(self.tmp_path)
                area["directory"] = "source"
            else:
                link = sample.area.parent / "alias"
                try:
                    link.symlink_to(sample.raw, target_is_directory=True)
                except OSError:
                    if os.name != "nt":
                        raise
                    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(sample.raw)],
                                   capture_output=True, check=True)
                area["directory"] = "case/alias"
        unavailable = "import sqlite3; sqlite3.connect = lambda *a,**k: (_ for _ in ()).throw(AssertionError());"
        result = self.receipt(self.command(script=unavailable +
                                 "from memory_core.managed_snapshot import main; raise SystemExit(main())"), 1)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(list(sample.area.iterdir()), [])

    def test_batch_rejects_missing_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("missing")

    def test_batch_rejects_foreign_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("foreign")

    def test_batch_rejects_conflict_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("conflict")

    def test_batch_rejects_retired_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("retired")

    def test_batch_rejects_bad_hash_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("bad_hash")

    def test_batch_rejects_bad_time_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("bad_time")

    def test_batch_rejects_bad_role_and_can_retry(self):
        self._batch_failure_leaves_no_copy_and_can_retry("bad_role")

    def _batch_failure_leaves_no_copy_and_can_retry(self, fault):
        sample = self.sample
        last = sample.ids[0]
        with closing(sqlite3.connect(sample.db)) as conn, conn:
            saved = conn.execute("SELECT * FROM memory_pipeline_raw WHERE raw_id=?", (last,)).fetchone()
            if fault == "missing":
                conn.execute("DELETE FROM memory_pipeline_raw WHERE raw_id=?", (last,))
            elif fault == "foreign":
                conn.execute("UPDATE memory_pipeline_raw SET scope=? WHERE raw_id=?",
                             (scope_key(dict(sample.request["source_scope"], persona="other-persona")), last))
            elif fault == "conflict":
                conn.execute("INSERT INTO memory_pipeline_conflicts VALUES (?)", (last,))
            elif fault == "retired":
                conn.execute("UPDATE memory_pipeline_raw SET processed=? WHERE raw_id=?", (RETIRED_RAW, last))
            else:
                column, bad = {"bad_hash": ("sha256", "0" * 64), "bad_time": ("ts", 123),
                               "bad_role": ("role", "assistant")}[fault]
                conn.execute(f"UPDATE memory_pipeline_raw SET {column}=? WHERE raw_id=?", (bad, last))
        self.assert_rejected_batch(self.command())
        with closing(sqlite3.connect(sample.db)) as conn, conn:
            conn.execute("DELETE FROM memory_pipeline_conflicts WHERE raw_id=?", (last,))
            conn.execute("INSERT OR REPLACE INTO memory_pipeline_raw VALUES (" + ",".join("?" * len(saved)) + ")", saved)
        self.assertEqual(self.receipt(self.command())["record_count"], 2)
        self.assertEqual(len(list(sample.area.iterdir())), 1)

    def test_process_exit_cleans_partial_write_and_retry_publishes_once(self):
        sample = self.sample
        script = _INTERRUPTED_EXPORT
        crash = self.command(script=script)
        self.assertEqual(crash.returncode, 73)
        self.assertEqual(list(sample.area.iterdir()), [])
        first = self.receipt(self.command())
        self.assertEqual(self.receipt(self.command()), first)
        self.assertEqual(len(list(sample.area.iterdir())), 1)

    def test_existing_different_copy_is_never_overwritten(self):
        sample = self.sample
        copy = sample.area / "production_snapshot_copy.jsonl"
        copy.write_bytes(b"existing synthetic content")
        self.assertEqual(self.receipt(self.command(), 1)["reason"], "copy_conflict")
        self.assertEqual(copy.read_bytes(), b"existing synthetic content")
        self.assertEqual(list(sample.area.iterdir()), [copy])

    def test_damaged_archive_bytes_fail_and_retry(self):
        sample = self.sample
        (shard,) = sample.raw.iterdir()
        saved = shard.read_bytes()
        shard.write_bytes(saved.replace(b"original B", b"original C", 1))
        self.assertEqual(self.receipt(self.command(), 1)["reason"], "record_invalid")
        self.assertEqual(list(sample.area.iterdir()), [])
        shard.write_bytes(saved)
        self.assertEqual(self.receipt(self.command())["record_count"], 2)

    def test_closed_wal_index_does_not_create_sidecars(self):
        sample = self.sample
        with closing(sqlite3.connect(sample.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        self.assertEqual(self.receipt(self.command(), 1)["reason"], "index_unavailable")
        self.assertEqual(set(sample.db.parent.iterdir()), {sample.db, sample.raw})
        self.assertEqual(list(sample.area.iterdir()), [])

    def test_active_wal_index_checks_committed_state(self):
        sample = self.sample
        with closing(sqlite3.connect(sample.db)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("INSERT INTO memory_pipeline_conflicts VALUES (?)", (sample.ids[0],))
            conn.commit()
            wal = sample.db.with_name(sample.db.name + "-wal")
            before = {path: path.read_bytes() for path in (sample.db, wal)}
            self.assertEqual(self.receipt(self.command(), 1)["reason"], "record_unavailable")
            self.assertEqual(list(sample.area.iterdir()), [])
            self.assertEqual({path: path.read_bytes() for path in before}, before)
            conn.execute("DELETE FROM memory_pipeline_conflicts")
            conn.commit()
            self.assertEqual(self.receipt(self.command())["record_count"], 2)

    def test_existing_hardlink_cannot_act_as_registered_copy(self):
        sample = self.sample
        outside = self.tmp_path / "other-data"
        outside.write_bytes(b"outside")
        os.link(outside, sample.area / "production_snapshot_copy.jsonl")
        self.assertEqual(self.receipt(self.command(), 1)["reason"], "unsafe_path")
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_concurrent_attempts_leave_one_verified_copy(self):
        sample = self.sample
        sample.registry_path.write_text(json.dumps(sample.registry), encoding="utf-8")
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(run_cli, [sample.request, sample.request]))
        first = next(self.receipt(run) for run in runs if run.returncode == 0)
        self.assertEqual(self.receipt(self.command()), first)
        (copy,) = sample.area.iterdir()
        self.assertEqual(hashlib.sha256(copy.read_bytes()).hexdigest(), first["sha256"])

    def update_last_source(self, *, raw_update=None, index_update=None):
        sample = self.sample
        # The first approved row stays valid. Rehash the modified second row so
        # rejection depends on the source metadata, not the byte checksum.
        raw_id = sample.request["raw_ids"][1]
        with closing(sqlite3.connect(sample.db)) as conn, conn:
            file, offset, size, saved_tags = conn.execute(
                "SELECT file, offset, size, source_tags FROM memory_pipeline_raw WHERE raw_id=?",
                (raw_id,),
            ).fetchone()
            if raw_update is not None:
                with (sample.raw / file).open("r+b") as stream:
                    stream.seek(offset)
                    updated = raw_update(json.loads(stream.read(size)))
                    encoded = json.dumps(updated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    self.assertLess(len(encoded), size)
                    line = encoded.ljust(size - 1) + b"\n"
                    stream.seek(offset)
                    stream.write(line)
                conn.execute("UPDATE memory_pipeline_raw SET sha256=? WHERE raw_id=?",
                             (hashlib.sha256(line).hexdigest(), raw_id))
            if index_update is not None:
                conn.execute("UPDATE memory_pipeline_raw SET source_tags=? WHERE raw_id=?",
                             (json.dumps(index_update(json.loads(saved_tags))), raw_id))

    def test_batch_rejects_index_source_tags_that_disagree_with_original(self):
        self.update_last_source(index_update=lambda tags: dict(tags, ingest_source_kind="quote"))
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_missing_index_source_tags_for_a_tagged_original(self):
        self.update_last_source(index_update=lambda _: {})
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_non_text_provenance_fields(self):
        self.update_last_source(
            raw_update=lambda record: dict(record, classifier_version=1),
            index_update=lambda tags: dict(tags, classifier_version=True),
        )
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_matching_tags_with_invalid_send_role(self):
        def wrong_role(tags):
            return dict(tags, send_role="assistant")

        self.update_last_source(raw_update=wrong_role, index_update=wrong_role)
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_matching_forward_tags_with_claim_grade(self):
        def wrong_grade(tags):
            return dict(tags, stance="他说", support_scope="可作主张依据")

        self.update_last_source(raw_update=wrong_grade, index_update=wrong_grade)
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_matching_indirect_stance_with_claim_grade(self):
        def wrong_grade(tags):
            return dict(tags, ingest_source_kind="direct", support_scope="可作主张依据")

        self.update_last_source(raw_update=wrong_grade, index_update=wrong_grade)
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_redacted_marker_in_original(self):
        self.update_last_source(raw_update=lambda record: dict(record, redacted=True))
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_batch_rejects_redacted_marker_in_index(self):
        self.update_last_source(index_update=lambda tags: dict(tags, redacted=True))
        self.assert_rejected_batch(self.command(), "record_invalid")

    def test_legacy_original_without_source_tags_retains_empty_index_tags(self):
        self.update_last_source(
            raw_update=lambda record: {key: value for key, value in record.items() if key not in FIELDS},
            index_update=lambda _: {},
        )
        self.assertEqual(self.receipt(self.command())["record_count"], 2)
        (copy,) = self.sample.area.iterdir()
        self.assertEqual(json.loads(copy.read_bytes().splitlines()[-1])["source_tags"][-1], {})

    def test_unfinished_purge_rejects_whole_batch_until_completed(self):
        with closing(sqlite3.connect(self.sample.db)) as conn, conn:
            delete_schema(conn)
            write_log(conn, 7, "purge_pending", "synthetic-operator", {})
            write_log(conn, 8, "purge_completed", "synthetic-operator", {})
        self.assert_rejected_batch(self.command(), "purge_pending")

        with closing(sqlite3.connect(self.sample.db)) as conn, conn:
            write_log(conn, 7, "purge_completed", "synthetic-operator", {})
        self.assertEqual(self.receipt(self.command())["record_count"], 2)
        self.assertEqual(len(list(self.sample.area.iterdir())), 1)
