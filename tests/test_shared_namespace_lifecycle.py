"""Namespace lifecycle, retention and text_hash-only vector sharing."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from code_review_graph import shared_generations, shared_namespaces, shared_vectors
from code_review_graph.errors import GraphStoreError
from code_review_graph.prune import prune

MANIFEST = "watch-manifest.json"


def _namespace(conn: sqlite3.Connection, root: Path) -> str:
    token = shared_namespaces.checkout_hex(root)
    conn.execute(f'CREATE TABLE "crg_{token}_metadata" (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    conn.execute(
        f'INSERT INTO "crg_{token}_metadata" VALUES (?, ?)',
        ("repo_root", str(root)),
    )
    conn.execute(
        f'CREATE TABLE "crg_{token}_nodes" (id INTEGER PRIMARY KEY, kind TEXT, file_hash TEXT)'
    )
    return token


def _shared_db(tmp_path: Path, active: Path, dead: Path) -> tuple[Path, Path]:
    home = tmp_path / "crg-home"
    home.mkdir()
    (home / MANIFEST).write_text(json.dumps({"repos": [{"repo": str(active)}]}), encoding="utf-8")
    db = tmp_path / "shared.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE _crg_shared (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO _crg_shared VALUES (5)")
        shared_generations.initialize(conn)
        shared_namespaces.initialize(conn)
        active_token = _namespace(conn, active)
        dead_token = _namespace(conn, dead)
        conn.execute(
            "INSERT INTO crg_graph_generations (id, digest) VALUES (1, ?), (2, ?)",
            (b"active-generation", b"dead-generation"),
        )
        conn.execute(
            "INSERT INTO crg_generation_payloads (id, digest, data) VALUES (10, ?, '[]'), "
            "(11, ?, '[]')",
            (b"active-payload", b"dead-payload"),
        )
        conn.execute(
            "INSERT INTO crg_generation_members VALUES (1, 10, 1), (2, 11, 1)",
        )
        conn.execute(
            "INSERT INTO crg_generation_bindings VALUES (?, 'refs/heads/main', 'h', "
            "'2026-01-01T00:00:00', 1)",
            (bytes.fromhex(active_token),),
        )
        conn.execute(
            "INSERT INTO crg_generation_bindings VALUES (?, 'refs/heads/main', 'h', "
            "'2026-01-01T00:00:00', 2)",
            (bytes.fromhex(dead_token),),
        )
    return db, home


def test_prune_preserves_watched_namespace_and_removes_retired_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = tmp_path / "active"
    active.mkdir()
    dead = tmp_path / "dead"
    db, home = _shared_db(tmp_path, active, dead)
    monkeypatch.setenv("CRG_HOME", str(home))
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    monkeypatch.setattr("code_review_graph.prune.Registry", lambda: _EmptyRegistry())
    monkeypatch.setattr("code_review_graph.prune.default_config_path", lambda: home / "watch.toml")
    monkeypatch.setenv("CRG_NAMESPACE_RETENTION_DAYS", "0")
    monkeypatch.setenv("CRG_RETENTION_DAYS", "7")
    monkeypatch.setenv("CRG_RETENTION_PERCENT", "100")
    monkeypatch.setenv("CRG_RETENTION_MAX_MIB", "1")

    active_token = shared_namespaces.checkout_hex(active)
    dead_token = shared_namespaces.checkout_hex(dead)

    preview = prune(apply=False)
    assert "namespaces total 2 active 1" in preview.summary()
    assert "eligible 1 purged 0" in preview.summary()
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (f"crg_{dead_token}_nodes",)
            ).fetchone()
            is not None
        )

    applied = prune(apply=True)
    assert "eligible 1 purged 1" in applied.summary()
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (f"crg_{dead_token}_nodes",)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (f"crg_{active_token}_nodes",)
            ).fetchone()
            is not None
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM crg_generation_bindings WHERE checkout=?",
            (bytes.fromhex(dead_token),),
        ).fetchone() == (0,)
        assert (
            conn.execute("SELECT 1 FROM crg_generation_unbound WHERE generation_id=2").fetchone()
            is not None
        )


def test_recent_idle_namespace_is_kept_until_retention(tmp_path: Path) -> None:
    active = tmp_path / "active"
    active.mkdir()
    idle = tmp_path / "idle"
    idle.mkdir()
    db, _home = _shared_db(tmp_path, active, idle)
    active_token = shared_namespaces.checkout_hex(active)
    idle_token = shared_namespaces.checkout_hex(idle)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO crg_checkout_namespaces VALUES (?, ?, 'idle', ?, ?, ?)",
            (bytes.fromhex(idle_token), str(idle), 100.0, 100.0, 100.0),
        )
        report = shared_namespaces.purge_namespaces(
            conn,
            active={active_token},
            retention_days=7,
            apply=True,
            now=101.0,
        )
        assert report.purged == 0
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (f"crg_{idle_token}_nodes",)
            ).fetchone()
            is not None
        )


def test_missing_watch_manifest_refuses_namespace_purge(tmp_path: Path) -> None:
    active = tmp_path / "active"
    active.mkdir()
    dead = tmp_path / "dead"
    db, _home = _shared_db(tmp_path, active, dead)
    with sqlite3.connect(db) as conn:
        report = shared_namespaces.purge_namespaces(conn, active=None, retention_days=0, apply=True)
        assert report.purged == 0
        assert report.skipped == "watch manifest absent"


def test_vector_payload_key_is_text_hash_only(tmp_path: Path) -> None:
    db = tmp_path / "vectors.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE embeddings (qualified_name TEXT PRIMARY KEY, "
            "provider TEXT NOT NULL, text_hash TEXT NOT NULL, payload_id INTEGER NOT NULL)"
        )
        shared_vectors.initialize(conn)
        shared_vectors.link(conn, [("a.py::one", b"vec", "text-1", "provider:a")], (), set())
        assert shared_vectors.reusable(conn, "provider:a", ["text-1"], ()) == {
            "text-1": b"vec",
        }
        assert conn.execute(
            "SELECT COUNT(*) FROM crg_vector_payloads WHERE text_hash='text-1'"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT COUNT(*) FROM pragma_index_list('crg_vector_payloads') "
            "WHERE name='crg_vector_payloads_text_hash'"
        ).fetchone() == (0,)  # new table uses the UNIQUE constraint's autoindex
        with pytest.raises(GraphStoreError, match="stored provider"):
            shared_vectors.reusable(conn, "provider:b", ["text-1"], ())
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO crg_vector_payloads "
                "(text_hash, provider, vector_sha, vector) VALUES "
                "('text-1', 'provider:b', 'other', x'00')"
            )


class _EmptyRegistry:
    def list_repos(self) -> list[dict[str, str]]:
        return []

    def unregister(self, _path: str) -> bool:
        return False


def test_v4_migration_adds_namespace_owner_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from code_review_graph.shared_sqlite import migrate_selected_database

    root = tmp_path / "repo"
    root.mkdir()
    db = tmp_path / "shared.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE _crg_shared (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO _crg_shared VALUES (4)")
        shared_generations.initialize(conn)
        _namespace(conn, root)
    monkeypatch.setenv("CRG_SHARED_DB", str(db))

    assert migrate_selected_database()[:2] == (4, 5)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT version FROM _crg_shared").fetchone() == (5,)
        assert conn.execute("SELECT COUNT(*) FROM crg_checkout_namespaces").fetchone() == (1,)
