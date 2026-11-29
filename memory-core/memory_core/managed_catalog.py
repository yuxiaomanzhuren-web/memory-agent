"""One-time, scope-bound read of a managed metadata-only catalog."""
from __future__ import annotations

import csv
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from uuid import uuid4

from .managed_snapshot import _full_scope, _inspect, _local_path
from .memory_evidence import _timestamp, scope_key
from .scope_auth import ScopeError, authorize
from .source_provenance import SOURCE_KINDS


AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_audit (
    event_id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    scope_check TEXT NOT NULL,
    status TEXT NOT NULL,
    directory_queries INTEGER NOT NULL DEFAULT 0,
    record_count INTEGER NOT NULL DEFAULT 0,
    raw_reads INTEGER NOT NULL DEFAULT 0 CHECK (raw_reads = 0)
);
CREATE INDEX IF NOT EXISTS catalog_audit_request ON catalog_audit(request_id);
CREATE UNIQUE INDEX IF NOT EXISTS catalog_audit_once ON catalog_audit(request_id)
WHERE status IN ('started', 'complete', 'source_unavailable');
"""

SOURCE_QUERY = """
SELECT raw_id, ts, source_kind FROM record_catalog INDEXED BY record_catalog_scope_time
WHERE scope = ? COLLATE BINARY
ORDER BY ts DESC, raw_id
"""


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value
    ):
        raise ValueError("invalid_request_id")
    return value


def _runtime_identity():
    if os.name != "nt":
        return f"uid:{os.geteuid()}"
    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    result = subprocess.check_output(
        [str(whoami), "/user", "/fo", "csv", "/nh"], timeout=5,
        encoding="ascii", errors="replace", stderr=subprocess.DEVNULL,
    )
    _, sid = next(csv.reader(result.splitlines()), ("", ""))
    if not re.fullmatch(r"S-1-(?:[0-9]+-)*[0-9]+", sid):
        raise ValueError("invalid_runtime_identity")
    return sid


def _source_connection(path):
    index = _local_path(path)
    with index.open("rb", buffering=0) as stream:
        header = stream.read(20)
    if len(header) != 20 or not header.startswith(b"SQLite format 3\0"):
        raise ValueError("invalid_index")
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            _inspect(index.with_name(index.name + suffix))
        except FileNotFoundError:
            if header[18:20] == b"\x02\x02" and suffix != "-journal":
                raise
    return sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=5)


def _audit_event(audit, request_id, requested_at, scope_check, status):
    return audit.execute(
        """INSERT INTO catalog_audit(request_id, requested_at, scope_check, status)
           VALUES (?, ?, ?, ?)""",
        (request_id, requested_at, scope_check, status),
    ).lastrowid


def _result(request_id, status, records=None):
    result = {"request_id": request_id, "status": status}
    if records is not None:
        result["records"] = records
    return result


def _serve(audit, data, registry, requested_at):
    request_id = str(uuid4())
    scope_check = "not_checked"

    def reject(status):
        _audit_event(audit, request_id, requested_at, scope_check, status)
        return _result(request_id, status)

    try:
        request_id = _request_id(data.get("request_id")) if isinstance(data, dict) else request_id
        if not isinstance(data, dict) or data.keys() != {"request_id", "source_scope"}:
            return reject("invalid_request")
        scope = _full_scope(data["source_scope"])
    except ValueError:
        return reject("invalid_request")

    try:
        if _runtime_identity() != registry["runtime_identity"]:
            return reject("identity_denied")
        approved = _full_scope(registry["source_scope"])
        if scope != approved:
            scope_check = "mismatch"
            return reject("scope_denied")
        scope_check = "matched"
        if request_id != _request_id(registry["request_id"]):
            return reject("approval_denied")
        _local_path(os.environ["MEMORY_SCOPE_CREDENTIALS_FILE"])
        authorize({"X-Memory-Scope-Credential": os.environ["MEMORY_CATALOG_SCOPE_CREDENTIAL"]}, scope)
    except ScopeError:
        return reject("credential_denied")
    except (KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        return reject("configuration_unavailable")

    try:
        event_id = _audit_event(audit, request_id, requested_at, scope_check, "started")
    except sqlite3.IntegrityError:
        return reject("approval_consumed")

    try:
        with closing(_source_connection(registry["source_index"])) as source:
            source.execute("PRAGMA query_only=ON")
            source.execute("PRAGMA trusted_schema=OFF")
            source.execute("PRAGMA temp_store=MEMORY")
            audit.execute("UPDATE catalog_audit SET directory_queries=1 WHERE event_id=?", (event_id,))
            records = []
            for raw_id, timestamp, kind in source.execute(SOURCE_QUERY, (scope_key(scope),)):
                if not isinstance(raw_id, str) or not raw_id or not raw_id.isprintable():
                    raise ValueError("invalid_record_id")
                records.append({
                    "raw_id": raw_id, "timestamp": _timestamp(timestamp),
                    "source_kind": kind if kind in SOURCE_KINDS else "unknown",
                })
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error):
        audit.execute("UPDATE catalog_audit SET status='source_unavailable' WHERE event_id=?", (event_id,))
        return _result(request_id, "source_unavailable")
    audit.execute(
        "UPDATE catalog_audit SET status='complete', record_count=? WHERE event_id=?",
        (len(records), event_id),
    )
    return _result(request_id, "complete", records)


def main():
    requested_at = datetime.now(timezone.utc).isoformat()
    data = None
    try:
        body = sys.stdin.buffer.read(8193)
        if len(body) <= 8192 and len(sys.argv) == 1:
            data = json.loads(body.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        pass
    try:
        control = _local_path(os.environ["MEMORY_CATALOG_CONTROL_DIR"], directory=True)
        registry = json.loads(_local_path(control / "registration.json").read_text("utf-8-sig"))
        if type(registry["version"]) is not int or registry["version"] != 1:
            raise ValueError("invalid_registry")
        source = Path(registry["source_index"])
        if (not source.is_absolute() or ".." in source.parts
                or source.is_relative_to(control) or control.is_relative_to(source.parent)):
            raise ValueError("overlapping_source_and_control")
        audit_path = control / "audit" / "catalog.sqlite3"
        _local_path(audit_path.parent, directory=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                _inspect(audit_path.with_name(audit_path.name + suffix))
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(audit_path, isolation_level=None, timeout=5)) as audit:
            audit.executescript(AUDIT_SCHEMA)
            result = _serve(audit, data, registry, requested_at)
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        try:
            request_id = _request_id(data.get("request_id")) if isinstance(data, dict) else str(uuid4())
        except ValueError:
            request_id = str(uuid4())
        result = _result(request_id, "control_unavailable")
    print(json.dumps(result, separators=(",", ":"), allow_nan=False), flush=True)
    return int(result["status"] != "complete")


if __name__ == "__main__":
    sys.exit(main())
