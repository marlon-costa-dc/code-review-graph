"""Lifecycle and retention for checkout namespaces in the shared SQLite file."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .constants import crg_home
from .errors import GraphStoreError

_NAMESPACE = re.compile(r"^crg_([0-9a-f]{64})_")
_SAFE_TABLE = re.compile(r"^crg_[0-9a-f]{64}_[a-z0-9_]+$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS crg_checkout_namespaces (
    checkout BLOB PRIMARY KEY,
    root TEXT,
    state TEXT NOT NULL CHECK (state IN ('active','idle','retired')),
    first_seen REAL NOT NULL,
    last_used REAL NOT NULL,
    unused_since REAL
) WITHOUT ROWID
"""


@dataclass(frozen=True)
class NamespacePurgeReport:
    """Facts of one namespace retention pass."""

    total: int = 0
    active: int = 0
    idle: int = 0
    retired: int = 0
    eligible: int = 0
    purged: int = 0
    tables_dropped: int = 0
    bindings_removed: int = 0
    projections_removed: int = 0
    input_bindings_removed: int = 0
    skipped: str = ""

    def summary(self) -> str:
        if self.skipped:
            return f"namespaces skipped ({self.skipped})"
        return (
            f"namespaces total {self.total} active {self.active} idle {self.idle} "
            f"retired {self.retired} eligible {self.eligible} purged {self.purged} "
            f"tables -{self.tables_dropped} bindings -{self.bindings_removed} "
            f"projections -{self.projections_removed} "
            f"input-bindings -{self.input_bindings_removed}"
        )


def checkout_hex(root: Path | str) -> str:
    """Return the namespace token for one canonical checkout path."""
    checkout = os.path.normcase(str(Path(root).resolve()))
    return hashlib.sha256(os.fsencode(checkout)).hexdigest()


def initialize(conn: sqlite3.Connection, active: set[str] | None = None) -> None:
    """Create the namespace owner table and backfill existing namespaces.

    Only active checkouts are resolved through their metadata tables; every
    other existing namespace starts as retired so the retention pass can age
    or purge it without preparing a query against every legacy table.
    """
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_SCHEMA)
        existing = {row[0] for row in conn.execute("SELECT checkout FROM crg_checkout_namespaces")}
        live = read_active_checkouts() if active is None else active
        now = time.time()
        for hex_hash in sorted(_namespace_hashes(conn)):
            key = bytes.fromhex(hex_hash)
            if key in existing:
                continue
            if live is not None and hex_hash in live:
                root = _root(conn, hex_hash)
                last_used = _last_used(conn, hex_hash, root) or now
                state = "active"
                unused_since = None
            else:
                root = None
                last_used = now
                state = "retired"
                unused_since = now
            conn.execute(
                "INSERT OR IGNORE INTO crg_checkout_namespaces "
                "(checkout, root, state, first_seen, last_used, unused_since) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, root, state, now, last_used, unused_since),
            )
        if started:
            conn.commit()
    except BaseException:
        if started:
            conn.rollback()
        raise

def _namespace_hashes(conn: sqlite3.Connection) -> set[str]:
    return {
        match.group(1)
        for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        if (match := _NAMESPACE.match(name))
    }


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _root(conn: sqlite3.Connection, hex_hash: str) -> str | None:
    table = f"crg_{hex_hash}_metadata"
    if not _has_table(conn, table):
        return None
    row = conn.execute(f'SELECT value FROM "{table}" WHERE key=?', ("repo_root",)).fetchone()
    return row[0] if row and row[0] else None


def _parse_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _last_used(conn: sqlite3.Connection, hex_hash: str, root: str | None) -> float | None:
    table = f"crg_{hex_hash}_metadata"
    last: float | None = None
    if _has_table(conn, table):
        row = conn.execute(f'SELECT value FROM "{table}" WHERE key=?', ("last_updated",)).fetchone()
        last = _parse_time(row[0] if row else None)
    if _has_table(conn, "crg_generation_bindings"):
        row = conn.execute(
            "SELECT MAX(built_at) FROM crg_generation_bindings WHERE checkout=?",
            (bytes.fromhex(hex_hash),),
        ).fetchone()
        parsed = _parse_time(row[0] if row else None)
        if parsed is not None and (last is None or parsed > last):
            last = parsed
    if last is None and root:
        try:
            last = Path(root).stat().st_mtime
        except OSError:
            last = None
    return last


def read_active_checkouts(manifest_path: Path | None = None) -> set[str] | None:
    """Return the hashes in the active watcher manifest, or None if absent."""
    path = manifest_path or (crg_home() / "watch-manifest.json")
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        entries = document["repos"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise GraphStoreError(f"Invalid CRG watch manifest {path}: {exc}") from exc
    active: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise GraphStoreError(f"Invalid CRG watch manifest entry in {path}: {entry!r}")
        repo = entry.get("repo")
        if not isinstance(repo, str) or not repo:
            raise GraphStoreError(f"CRG watch manifest entry has no repo path: {entry!r}")
        active.add(checkout_hex(repo))
    return active


def _space_in_use(conn: sqlite3.Connection, checkout: bytes) -> bool:
    """Whether this checkout still owns any shared reference."""
    for table in (
        "crg_generation_bindings",
        "crg_graph_input_bindings",
        "crg_generation_projections",
        "crg_generation_projection_vectors",
    ):
        if (
            _has_table(conn, table)
            and conn.execute(
                f"SELECT 1 FROM {table} WHERE checkout=? LIMIT 1", (checkout,)
            ).fetchone()
            is not None
        ):
            return True
    return False


def _purge_one(
    conn: sqlite3.Connection, hex_hash: str, root: str | None
) -> tuple[int, int, int, int]:
    checkout = bytes.fromhex(hex_hash)
    prefix = f"crg_{hex_hash}_"
    if _has_table(conn, prefix + "embeddings"):
        conn.execute(f'DELETE FROM "{prefix}embeddings"')

    bindings = 0
    projections = 0
    inputs = 0
    if _has_table(conn, "crg_generation_bindings"):
        bindings = conn.execute(
            "DELETE FROM crg_generation_bindings WHERE checkout=?", (checkout,)
        ).rowcount
    if _has_table(conn, "crg_graph_input_bindings"):
        inputs = conn.execute(
            "DELETE FROM crg_graph_input_bindings WHERE checkout=?", (checkout,)
        ).rowcount
    if _has_table(conn, "crg_generation_projections"):
        projections = conn.execute(
            "DELETE FROM crg_generation_projections WHERE checkout=?", (checkout,)
        ).rowcount
    if _has_table(conn, "crg_generation_projection_vectors"):
        projections += conn.execute(
            "DELETE FROM crg_generation_projection_vectors WHERE checkout=?", (checkout,)
        ).rowcount
    if root and _has_table(conn, "crg_seed_origins"):
        conn.execute("DELETE FROM crg_seed_origins WHERE root=?", (root,))
    if _has_table(conn, "crg_checkout_namespaces"):
        conn.execute("DELETE FROM crg_checkout_namespaces WHERE checkout=?", (checkout,))

    tables = [
        name
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name LIKE ?",
            (prefix + "%",),
        )
        if _SAFE_TABLE.match(name)
    ]
    fts = prefix + "nodes_fts"
    ordered = ([fts] if fts in tables else []) + [name for name in tables if name != fts]
    dropped = 0
    for name in ordered:
        if not _SAFE_TABLE.match(name):
            raise GraphStoreError(f"Refusing to drop unexpected CRG table {name!r}")
        conn.execute(f'DROP TABLE IF EXISTS "{name}"')
        dropped += 1
    return dropped, bindings, projections, inputs


def _state(
    conn: sqlite3.Connection,
    hex_hash: str,
    active: set[str],
    now: float,
) -> tuple[bytes, str | None, str, float, float | None]:
    key = bytes.fromhex(hex_hash)
    row = None
    if _has_table(conn, "crg_checkout_namespaces"):
        row = conn.execute(
            "SELECT root, state, first_seen, last_used, unused_since "
            "FROM crg_checkout_namespaces WHERE checkout=?",
            (key,),
        ).fetchone()
    if row is not None:
        root, _state, _first_seen, last_used, unused_since = row
    else:
        root = _root(conn, hex_hash)
        last_used = _last_used(conn, hex_hash, root) or now
        unused_since = None
    root = root or _root(conn, hex_hash)
    if hex_hash in active:
        return key, root, "active", now, None
    state = "idle" if root and Path(root).is_dir() else "retired"
    since = unused_since if unused_since is not None else min(last_used, now)
    return key, root, state, last_used, since


def purge_namespaces(
    conn: sqlite3.Connection,
    *,
    active: set[str] | None,
    retention_days: int,
    apply: bool,
    now: float | None = None,
    batch_size: int = 50,
) -> NamespacePurgeReport:
    """Report and optionally drop inactive checkout namespaces after retention."""
    if active is None:
        return NamespacePurgeReport(skipped="watch manifest absent")
    if retention_days < 0:
        raise ValueError(f"Invalid namespace retention days: {retention_days}")
    hashes = _namespace_hashes(conn)
    if hashes and not _has_table(conn, "crg_checkout_namespaces") and apply:
        initialize(conn)
    moment = time.time() if now is None else now

    records = {}
    counts = {"active": 0, "idle": 0, "retired": 0}
    eligible: list[tuple[str, str | None]] = []
    cutoff = moment - retention_days * 86_400
    for hex_hash in sorted(hashes):
        key, root, state, last_used, since = _state(conn, hex_hash, active, moment)
        records[hex_hash] = (key, root, state, last_used, since)
        counts[state] += 1
        if state != "active" and (since is None or since <= cutoff):
            eligible.append((hex_hash, root))

    if not apply:
        return NamespacePurgeReport(
            total=len(hashes),
            active=counts["active"],
            idle=counts["idle"],
            retired=counts["retired"],
            eligible=len(eligible),
        )

    if not _has_table(conn, "crg_checkout_namespaces"):
        conn.execute(_SCHEMA)
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for hex_hash, (key, root, state, last_used, since) in records.items():
            conn.execute(
                "INSERT INTO crg_checkout_namespaces "
                "(checkout, root, state, first_seen, last_used, unused_since) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(checkout) DO UPDATE SET root=excluded.root, "
                "state=excluded.state, last_used=excluded.last_used, "
                "unused_since=excluded.unused_since",
                (key, root, state, moment, last_used, since),
            )
        if started:
            conn.commit()
    except BaseException:
        if started:
            conn.rollback()
        raise

    dropped = bindings = projections = inputs = purged = 0
    size = max(1, batch_size)
    for start in range(0, len(eligible), size):
        batch = eligible[start : start + size]
        try:
            conn.execute("BEGIN IMMEDIATE")
            for hex_hash, root in batch:
                d, b, p, i = _purge_one(conn, hex_hash, root)
                dropped += d
                bindings += b
                projections += p
                inputs += i
                purged += 1
            conn.execute(
                "INSERT OR IGNORE INTO crg_generation_unbound(generation_id, since) "
                "SELECT g.id, ? FROM crg_graph_generations g "
                "WHERE NOT EXISTS (SELECT 1 FROM crg_generation_bindings b "
                "WHERE b.generation_id=g.id)",
                (moment,),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    return NamespacePurgeReport(
        total=len(hashes),
        active=counts["active"],
        idle=counts["idle"],
        retired=counts["retired"],
        eligible=len(eligible),
        purged=purged,
        tables_dropped=dropped,
        bindings_removed=bindings,
        projections_removed=projections,
        input_bindings_removed=inputs,
    )
