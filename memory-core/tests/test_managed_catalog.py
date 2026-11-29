from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from memory_core.managed_catalog import _runtime_identity
from memory_core.memory_evidence import scope_key


SCHEMA = """
CREATE TABLE record_catalog (
    scope TEXT NOT NULL, raw_id TEXT NOT NULL, ts REAL NOT NULL, source_kind TEXT,
    PRIMARY KEY (scope, raw_id)
);
CREATE INDEX record_catalog_scope_time ON record_catalog(scope COLLATE BINARY, ts DESC, raw_id, source_kind);
"""


@contextmanager
def readonly_source(directory, files):
    paths = [directory, *files]
    if os.name == "nt":
        sid = "*" + _runtime_identity()
        denied = []
        try:
            for path in paths:
                permissions = "(WD,AD,WEA,WA,DE,DC)" if path == directory else "(WD,AD,WEA,WA,DE)"
                subprocess.run(["icacls", str(path), "/deny", sid + ":" + permissions],
                               check=True, capture_output=True)
                denied.append(path)
            yield
        finally:
            for path in reversed(denied):
                subprocess.run(["icacls", str(path), "/remove:d", sid], check=True, capture_output=True)
    else:
        modes = {path: stat.S_IMODE(path.stat().st_mode) for path in paths}
        try:
            for path, mode in modes.items():
                path.chmod(mode & ~0o222)
            yield
        finally:
            for path, mode in modes.items():
                path.chmod(mode)


class ManagedCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source = root / "source"
        self.source.mkdir()
        self.index = self.source / "records.sqlite3"
        self.archive = self.source / "archive.jsonl"
        self.archive.write_text("SYNTHETIC_ORIGINAL_DO_NOT_READ", encoding="utf-8")
        self.control = root / "control"
        self.ledger = self.control / "audit" / "catalog.sqlite3"
        self.ledger.parent.mkdir(parents=True)
        self.scope = dict(bot_id="111", persona="synthetic-owner", conv_key="private:222")
        self.foreign = dict(self.scope, persona="synthetic-foreign")
        self.request = dict(request_id=str(uuid4()), source_scope=self.scope)
        self.registry = dict(version=1, **self.request, runtime_identity=_runtime_identity(),
                             source_index=str(self.index))
        self.register()
        credential = "synthetic-scope-credential-for-catalog"
        creds = self.control / "credentials.json"
        creds.write_text(json.dumps(dict(version=1, credentials=[
            dict(sha256=hashlib.sha256(credential.encode()).hexdigest(), scopes=[self.scope, self.foreign]),
        ])), encoding="utf-8")
        self.env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "MEMORY_CATALOG_CONTROL_DIR": str(self.control),
            "MEMORY_SCOPE_CREDENTIALS_FILE": str(creds),
            "MEMORY_CATALOG_SCOPE_CREDENTIAL": credential,
        }
        with closing(sqlite3.connect(self.index)) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO record_catalog VALUES(?,?,?,?)", [
                (scope_key(self.scope), "same-new", 1700000002.125, "forward"),
                (scope_key(self.scope), "same-old", 1700000001.0, None),
                (scope_key(self.foreign), "foreign", 1700000003.0, "direct"),
                (scope_key(dict(self.scope, bot_id="333")), "foreign-bot", 1700000004.0, "quote"),
                (scope_key(dict(self.scope, conv_key="private:444")), "foreign-conv", 1700000005.0, "direct"),
            ])

    def register(self):
        (self.control / "registration.json").write_text(json.dumps(self.registry), encoding="utf-8")

    def command(self, request=None, *, forbid_source=False):
        hook = """
import os, pathlib, sys
base = pathlib.Path(os.environ["TEST_CATALOG_SOURCE"])
def watch(event, args):
    if event not in ("open", "sqlite3.connect") or not isinstance(args[0], (str, bytes)):
        return
    from urllib.parse import unquote
    target = unquote(os.fsdecode(args[0])).replace("\\\\", "/")
    if base.as_posix() in target and (
        os.environ["TEST_CATALOG_DENIED"] == "1" or target.endswith("archive.jsonl")
    ):
        raise AssertionError("unexpected source access")
sys.addaudithook(watch)
from memory_core.managed_catalog import main
raise SystemExit(main())
"""
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", hook],
            input=json.dumps(self.request if request is None else request), encoding="utf-8",
            capture_output=True, check=False,
            env={
                **self.env, "TEST_CATALOG_SOURCE": str(self.source),
                "TEST_CATALOG_DENIED": str(int(forbid_source)),
            },
        )
        self.assertEqual(result.stderr, "")
        outcome = json.loads(result.stdout)
        self.assertEqual(result.returncode, int(outcome["status"] != "complete"))
        return outcome

    def audit(self):
        with closing(sqlite3.connect(self.ledger)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM catalog_audit ORDER BY event_id")]

    def source_bytes(self):
        return {path.name: path.read_bytes() for path in self.source.iterdir()}

    def test_module_returns_only_approved_metadata_and_keeps_audit_redacted(self):
        before = self.source_bytes()
        run = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "memory_core.managed_catalog"],
            input=json.dumps(self.request), encoding="utf-8", capture_output=True, env=self.env,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        self.assertEqual(json.loads(run.stdout), dict(
            status="complete", request_id=self.request["request_id"], records=[
                dict(raw_id="same-new", timestamp=1700000002.125, source_kind="forward"),
                dict(raw_id="same-old", timestamp=1700000001.0, source_kind="unknown"),
            ],
        ))
        self.assertEqual(self.source_bytes(), before)
        row, = self.audit()
        self.assertEqual(set(row), {"event_id", "request_id", "requested_at", "scope_check", "status",
                                    "directory_queries", "record_count", "raw_reads"})
        self.assertEqual(row["request_id"], self.request["request_id"])
        self.assertTrue(row["requested_at"].endswith("+00:00"))
        self.assertEqual([row[key] for key in ("scope_check", "status", "directory_queries", "record_count", "raw_reads")],
                         ["matched", "complete", 1, 2, 0])
        for marker in (b"synthetic-owner", b"same-new", b"foreign", b"SYNTHETIC_ORIGINAL"):
            self.assertNotIn(marker, self.ledger.read_bytes())

    def test_scope_identity_credential_and_approval_are_checked_before_source(self):
        before = self.source_bytes()
        for scope in (self.foreign, dict(self.scope, bot_id="333"),
                      dict(self.scope, conv_key="private:444")):
            with self.subTest(scope=scope):
                result = self.command(dict(self.request, source_scope=scope), forbid_source=True)
                self.assertEqual(result["status"], "scope_denied")
        actual = self.registry["runtime_identity"]
        self.registry["runtime_identity"] = "unapproved-identity"
        self.register()
        self.assertEqual(self.command(forbid_source=True)["status"], "identity_denied")
        self.registry["runtime_identity"] = actual
        self.register()
        other = dict(self.request, request_id=str(uuid4()))
        self.assertEqual(self.command(other, forbid_source=True)["status"], "approval_denied")
        self.env["MEMORY_CATALOG_SCOPE_CREDENTIAL"] = "invalid-credential-000000000000000"
        self.assertEqual(self.command(forbid_source=True)["status"], "credential_denied")
        self.assertEqual(self.source_bytes(), before)
        rows = self.audit()
        self.assertEqual([row["scope_check"] for row in rows],
                         ["mismatch"] * 3 + ["not_checked", "matched", "matched"])
        self.assertTrue(all(row["directory_queries"] == row["raw_reads"] == row["record_count"] == 0 for row in rows))

    def test_invalid_request_identifiers_are_not_logged(self):
        marker = "SYNTHETIC_FREE_TEXT"
        outcome = self.command(dict(self.request, request_id=marker), forbid_source=True)
        self.assertEqual(outcome["status"], "invalid_request")
        self.assertNotIn(marker, json.dumps(outcome))
        row, = self.audit()
        self.assertEqual(row["request_id"], outcome["request_id"])
        self.assertNotIn(marker.encode(), self.ledger.read_bytes())

    def test_unavailable_audit_stops_before_source_access(self):
        self.ledger.write_bytes(b"invalid audit database")
        self.assertEqual(self.command(forbid_source=True), dict(
            request_id=self.request["request_id"], status="control_unavailable",
        ))

    def test_concurrent_replay_spends_approval_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            completed = [pool.submit(self.command) for _ in range(2)]
            outcomes = [run.result() for run in completed]
        self.assertCountEqual([outcome["status"] for outcome in outcomes], ["complete", "approval_consumed"])
        self.assertEqual(self.command(forbid_source=True)["status"], "approval_consumed")
        rows = self.audit()
        self.assertEqual({row["request_id"] for row in rows}, {self.request["request_id"]})
        self.assertEqual(sum(row["directory_queries"] for row in rows), 1)
        self.assertEqual(sum(row["raw_reads"] for row in rows), 0)

    def test_live_wal_and_shm_remain_unchanged_with_readonly_filesystem_access(self):
        if os.name != "nt" and os.geteuid() == 0:
            self.skipTest("run as an unprivileged user to test source file permissions")
        with closing(sqlite3.connect(self.index)) as writer:
            writer.execute("PRAGMA journal_mode=WAL").fetchone()
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO record_catalog VALUES(?,?,?,?)",
                           (scope_key(self.scope), "wal-only", 1700000010.0, "quote"))
            writer.commit()
            writer.execute("SELECT * FROM record_catalog").fetchall()
            wal = self.index.with_name(self.index.name + "-wal")
            shm = self.index.with_name(self.index.name + "-shm")
            self.assertNotIn(b"wal-only", self.index.read_bytes())
            before = self.source_bytes()
            with readonly_source(self.source, [self.index, wal, shm]):
                for path in (self.index, wal, shm):
                    with self.assertRaises(PermissionError):
                        os.close(os.open(path, os.O_WRONLY))
                with self.assertRaises(PermissionError):
                    os.close(os.open(self.source / "probe", os.O_CREAT | os.O_WRONLY))
                outcome = self.command()
                self.assertEqual(outcome["status"], "complete")
                self.assertEqual(outcome["records"][0], dict(
                    raw_id="wal-only", timestamp=1700000010.0, source_kind="quote",
                ))
                self.assertEqual(self.source_bytes(), before)

    def test_missing_required_wal_sidecars_fail_closed_without_creating_them(self):
        with closing(sqlite3.connect(self.index)) as db:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
        before = self.source_bytes()
        self.assertNotIn(self.index.name + "-wal", before)
        self.assertNotIn(self.index.name + "-shm", before)
        self.assertEqual(self.command()["status"], "source_unavailable")
        self.assertEqual(self.source_bytes(), before)
        row, = self.audit()
        self.assertEqual((row["directory_queries"], row["raw_reads"]), (0, 0))

    def test_query_failure_is_counted_without_returning_partial_records(self):
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("UPDATE record_catalog SET ts='invalid' WHERE raw_id='same-old'")
        self.assertEqual(self.command(), dict(request_id=self.request["request_id"], status="source_unavailable"))
        row, = self.audit()
        self.assertEqual((row["directory_queries"], row["record_count"], row["raw_reads"]), (1, 0, 0))


if __name__ == "__main__":
    unittest.main()
