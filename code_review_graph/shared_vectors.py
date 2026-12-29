"""Content-addressed vector payloads and their proven Git memberships."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager

from .errors import GraphStoreError

_PAYLOADS = """
CREATE TABLE IF NOT EXISTS crg_vector_payloads (
    id INTEGER PRIMARY KEY,
    text_hash TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    vector_sha TEXT NOT NULL,
    vector BLOB NOT NULL,
    link_count INTEGER NOT NULL DEFAULT 0,
    orphaned_at REAL
)
"""
_SCOPES = """
CREATE TABLE IF NOT EXISTS crg_vector_scopes (
    scope TEXT NOT NULL,
    provider TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    payload_id INTEGER NOT NULL REFERENCES crg_vector_payloads(id),
    PRIMARY KEY (scope, provider, text_hash)
)
"""
_LINKS = """
CREATE TABLE IF NOT EXISTS embeddings (
    qualified_name TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    payload_id INTEGER NOT NULL REFERENCES crg_vector_payloads(id)
)
"""
_ADOPT_PAYLOAD = (
    "UPDATE crg_vector_payloads SET link_count=link_count+1, orphaned_at=NULL "
    "WHERE id=NEW.payload_id;"
)
_RELEASE_PAYLOAD = (
    "UPDATE crg_vector_payloads SET link_count=link_count-1, "
    "orphaned_at=CASE WHEN link_count=1 THEN CAST(strftime('%s','now') AS INTEGER) ELSE NULL END "
    "WHERE id=OLD.payload_id;"
)


def columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(embeddings)")}


@contextmanager
def _write(conn: sqlite3.Connection) -> Generator[None, None, None]:
    # CheckoutConnection maps this to a savepoint inside the native refresh.
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _has_text_hash_unique(conn: sqlite3.Connection) -> bool:
    for row in conn.execute("PRAGMA index_list(crg_vector_payloads)"):
        if not row[2]:
            continue
        index_name = str(row[1]).replace('"', '""')
        columns = [item[2] for item in conn.execute(f'PRAGMA index_info("{index_name}")')]
        if columns == ["text_hash"]:
            return True
    return False


def _ensure_text_hash_unique(conn: sqlite3.Connection) -> None:
    """Make text_hash the one sharing key, migrating v4 tables in place."""
    if _has_text_hash_unique(conn):
        return
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS crg_vector_payloads_text_hash "
            "ON crg_vector_payloads(text_hash)"
        )
    except sqlite3.IntegrityError as exc:
        raise GraphStoreError(
            "Cannot share vectors by text_hash: the same text_hash has more than one "
            "stored vector. Reset the vector payloads before switching providers."
        ) from exc


def initialize(conn: sqlite3.Connection) -> None:
    """Migrate one checkout atomically, retaining its legacy vector bindings."""
    if "payload_id" in columns(conn):
        if not _has_text_hash_unique(conn):
            with _write(conn):
                conn.execute(_PAYLOADS)
                _ensure_text_hash_unique(conn)
        return
    with _write(conn):
        old = columns(conn)
        if "payload_id" in old:
            return
        conn.execute(_PAYLOADS)
        if old:
            conn.execute("ALTER TABLE embeddings RENAME TO embeddings_before_payloads")
        conn.execute(_LINKS)
        conn.execute("CREATE TRIGGER trg_vectors_insert AFTER INSERT ON embeddings "
                     f"BEGIN {_ADOPT_PAYLOAD} END")
        conn.execute("CREATE TRIGGER trg_vectors_delete AFTER DELETE ON embeddings "
                     f"BEGIN {_RELEASE_PAYLOAD} END")
        conn.execute("CREATE TRIGGER trg_vectors_update AFTER UPDATE OF payload_id ON embeddings "
                     "WHEN OLD.payload_id!=NEW.payload_id "
                     f"BEGIN {_RELEASE_PAYLOAD} {_ADOPT_PAYLOAD} END")
        if old:
            provider = "provider" if "provider" in old else "'unknown'"
            for name, vector, key, identity in conn.execute(
                f"SELECT qualified_name, vector, text_hash, {provider} "
                "FROM embeddings_before_payloads ORDER BY qualified_name"
            ):
                payload = _intern(conn, identity, key, vector)
                conn.execute("INSERT INTO embeddings VALUES (?, ?, ?, ?)",
                             (name, identity, key, payload))
            conn.execute("DROP TABLE embeddings_before_payloads")
        _ensure_text_hash_unique(conn)


def _intern(conn: sqlite3.Connection, provider: str, key: str, vector: bytes) -> int:
    digest = hashlib.sha256(vector).hexdigest()
    row = conn.execute(
        "SELECT id, provider, vector_sha FROM crg_vector_payloads WHERE text_hash=?",
        (key,),
    ).fetchone()
    if row is not None:
        if row[1] != provider:
            raise GraphStoreError(
                f"Cannot reuse embedding for text_hash {key}: stored provider {row[1]!r} "
                f"differs from {provider!r}. Reset the vector payloads before changing "
                "the embedding provider."
            )
        if row[2] != digest:
            raise GraphStoreError(
                f"Cannot reuse embedding for text_hash {key}: stored vector checksum differs."
            )
        return int(row[0])
    conn.execute(
        "INSERT OR IGNORE INTO crg_vector_payloads (text_hash, provider, vector_sha, vector) "
        "VALUES (?, ?, ?, ?)",
        (key, provider, digest, vector),
    )
    row = conn.execute(
        "SELECT id, provider, vector_sha FROM crg_vector_payloads WHERE text_hash=?",
        (key,),
    ).fetchone()
    if row is None or row[1] != provider or row[2] != digest:
        raise GraphStoreError(f"Could not store embedding for text_hash {key}")
    return int(row[0])


def reusable(
    conn: sqlite3.Connection, provider: str, keys: Sequence[str], scopes: Sequence[str],
) -> dict[str, bytes]:
    """Find matching payloads by text_hash, independent of checkout or scope."""
    del scopes
    if not keys:
        return {}
    marks = ",".join("?" for _ in keys)
    found: dict[str, bytes] = {}
    for key, vector, stored_provider in conn.execute(
        "SELECT text_hash, vector, provider FROM crg_vector_payloads "
        f"WHERE text_hash IN ({marks})",
        tuple(keys),
    ):
        if stored_provider != provider:
            raise GraphStoreError(
                f"Cannot reuse embedding for text_hash {key}: stored provider "
                f"{stored_provider!r} differs from {provider!r}. Reset the vector "
                "payloads before changing the embedding provider."
            )
        found[key] = vector
    return found


def link(
    conn: sqlite3.Connection,
    rows: Sequence[tuple[str, bytes, str, str]],
    scopes: Sequence[str],
    generated: set[str],
) -> None:
    """Publish symbols and their text_hash-addressed vector payloads together."""
    del scopes, generated
    with _write(conn):
        payloads: dict[tuple[str, str], int] = {}
        for name, vector, key, provider in rows:
            identity = (provider, key)
            if identity not in payloads:
                payloads[identity] = _intern(conn, provider, key, vector)
            conn.execute(
                "INSERT INTO embeddings VALUES (?, ?, ?, ?) "
                "ON CONFLICT(qualified_name) DO UPDATE SET provider=excluded.provider, "
                "text_hash=excluded.text_hash, payload_id=excluded.payload_id",
                (name, provider, key, payloads[identity]),
            )


def prune(
    conn: sqlite3.Connection, *, days: int, percent: int, max_bytes: int, apply: bool,
) -> tuple[int, int, int]:
    """Report (objects, bytes, budget) for unreachable vector payloads."""
    retained = "link_count>0"
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_generation_projection_vectors'",
    ).fetchone():
        retained += (
            " OR EXISTS (SELECT 1 FROM crg_generation_projection_vectors g "
            "WHERE g.payload_id=crg_vector_payloads.id)"
        )
    active, orphan = conn.execute(
        f"SELECT COALESCE(SUM(CASE WHEN {retained} THEN length(vector) END),0), "
        f"COALESCE(SUM(CASE WHEN NOT ({retained}) THEN length(vector) END),0) "
        "FROM crg_vector_payloads",
    ).fetchone()
    budget = min(max_bytes, active * percent // 100) if days else 0
    cutoff = time.time() - days * 86400
    victims = []
    reclaimed = 0
    for payload, size, unlinked_at in conn.execute(
        "SELECT id, length(vector), orphaned_at FROM crg_vector_payloads "
        f"WHERE NOT ({retained}) ORDER BY orphaned_at, id",
    ):
        if days and unlinked_at is not None and unlinked_at > cutoff and orphan <= budget:
            break
        victims.append((payload,))
        orphan -= size
        reclaimed += size
    if apply and victims:
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='crg_vector_scopes'"
        ).fetchone():
            conn.executemany("DELETE FROM crg_vector_scopes WHERE payload_id=?", victims)
        conn.executemany("DELETE FROM crg_vector_payloads WHERE id=? AND link_count=0", victims)
    return len(victims), reclaimed, budget
