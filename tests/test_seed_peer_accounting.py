"""Every peer a shared seed considers is accounted for, selected or rejected with a reason.

Skipped peers used to vanish without a trace, so a cold build could not be
told apart from a missing peer (flext-s2ugf.2.4).
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

from code_review_graph.tools.build import build_or_update_graph

def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo_with_worktrees(tmp_path: Path) -> tuple[Path, Path, Path]:
    peer = tmp_path / "peer"
    peer.mkdir()
    _git(peer, "init", "-q", "-b", "main")
    _git(peer, "config", "user.email", "t@example.com")
    _git(peer, "config", "user.name", "t")
    (peer / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(peer, "add", "a.py")
    _git(peer, "commit", "-q", "-m", "init")
    idle = tmp_path / "idle"
    child = tmp_path / "child"
    _git(peer, "worktree", "add", "-q", "-b", "idle", str(idle))
    _git(peer, "worktree", "add", "-q", "-b", "child", str(child))
    return peer, idle, child


def test_seed_reports_every_peer(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"

    seeded = build_or_update_graph(full_rebuild=True, repo_root=str(child), seed_from="auto")

    assert seeded["seeded_from"] == str(peer.resolve())
    peers = seeded["seed_peers"]
    assert sum(peers.values()) == 2
    assert peers["selected"] == 1
    # The idle worktree is either checked (unbuilt) or skipped after the exact match.
    assert peers.get("unbuilt", 0) + peers.get("unvisited", 0) == 1


def test_cold_build_names_why_no_peer_was_usable(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    _peer, _idle, child = _repo_with_worktrees(tmp_path)

    with caplog.at_level(logging.WARNING, logger="code_review_graph.shared_seed"):
        result = build_or_update_graph(full_rebuild=True, repo_root=str(child), seed_from="auto")

    assert result["build_type"] == "full"
    assert "seeded_from" not in result
    assert "among 2 peer checkouts (unbuilt=2)" in caplog.text


def test_seed_profile_ignores_settings_that_do_not_change_the_index(tmp_path, monkeypatch):
    from code_review_graph.tools.build import _refresh_profile, _refresh_request

    _peer, _idle, child = _repo_with_worktrees(tmp_path)

    def profile() -> str:
        inputs = _refresh_profile(False, None, "full", None, None, None)
        return _refresh_request(child, None, None, inputs).seed_profile

    before = profile()
    monkeypatch.setenv("CRG_OPENAI_API_KEY", "rotated")
    monkeypatch.setenv("CRG_MAX_WATCH_SCHEDULES", "128")
    monkeypatch.setenv("CRG_GIT_TIMEOUT", "99")
    assert profile() == before
    monkeypatch.setenv("CRG_LEIDEN_SEED", "7")
    assert profile() != before


def test_plain_build_of_empty_checkout_seeds_without_seed_from(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"

    seeded = build_or_update_graph(full_rebuild=True, repo_root=str(child))

    assert seeded["build_type"] == "seed"
    assert seeded["seeded_from"] == str(peer.resolve())
    assert sum(seeded["seed_peers"].values()) == 2


def test_watch_refresh_seeds_without_a_postprocess_callback(tmp_path, monkeypatch):
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools import build as build_module
    from code_review_graph.tools.build import refresh_shared_watch

    def refuse_full_build(*_args, **_kwargs):
        raise AssertionError("an empty checkout with a compatible peer must seed")

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"

    monkeypatch.setattr(build_module, "full_build", refuse_full_build)
    with GraphStore(db, checkout=child.resolve()) as store:
        refresh_shared_watch(child.resolve(), store, None, None)
        assert store.get_metadata("git_head_sha")
        assert store.has_nodes()


def test_watch_seed_without_a_callback_keeps_seeded_from(tmp_path, monkeypatch):
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"

    with GraphStore(db, checkout=child.resolve()) as store:
        refresh_shared_watch(child.resolve(), store, None, None)

    updated = build_or_update_graph(repo_root=str(child))

    assert updated["status"] == "ok"
    assert updated["seeded_from"] == str(peer.resolve())


def test_watch_waits_for_published_compatible_peer(tmp_path, monkeypatch):
    import pytest

    from code_review_graph.graph import GraphStore
    from code_review_graph.shared_seed import SeedUnavailableError
    from code_review_graph.tools.build import refresh_shared_watch

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    primary, _, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(primary))["status"] == "ok"
    with GraphStore(db, checkout=child) as store:
        with monkeypatch.context() as settings:
            settings.setenv("CRG_LEIDEN_SEED", "789")
            with pytest.raises(SeedUnavailableError, match="profile_mismatch"):
                refresh_shared_watch(child, store, None, None, preferred=primary)
        assert not store.has_nodes()
        refresh_shared_watch(child, store, None, None, preferred=primary)
        assert store.get_metadata("generation_seeded_from") == str(primary)


def test_seed_survives_removing_the_only_indexed_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    primary, origin, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(origin))["status"] == "ok"
    _git(primary, "worktree", "remove", str(origin))
    result = build_or_update_graph(full_rebuild=True, repo_root=str(child))
    assert result["seeded_from"] == str(origin)
    assert result["files_parsed"] == 0


def test_orphan_checkout_bootstraps_when_discovered_peer_namespace_is_empty(
    tmp_path, monkeypatch,
):
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    primary, _idle, peer = _repo_with_worktrees(tmp_path)
    orphan = tmp_path / "orphan"
    _git(primary, "worktree", "add", "--detach", str(orphan))
    _git(orphan, "switch", "--orphan", "new-project")
    (orphan / "fresh.py").write_text("def fresh(): return 1\n", encoding="utf-8")
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=orphan,
                          capture_output=True).returncode != 0

    with GraphStore(db, checkout=peer) as empty_peer:
        assert not empty_peer.has_nodes()
        with GraphStore(db, checkout=orphan) as store:
            refresh_shared_watch(orphan, store, None, None)
            assert store.has_nodes()


def test_watch_admission_without_head_bootstraps_when_every_peer_is_unbuilt(
    tmp_path, monkeypatch,
):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    _peer, _indexed, child = _repo_with_worktrees(tmp_path)
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    with GraphStore(db, checkout=child) as store:
        refresh_shared_watch(child, store, None, None)
        assert store.has_nodes()


def test_watch_set_admits_new_project_without_head_when_peers_are_unbuilt(
    tmp_path, monkeypatch,
):
    import threading
    import time

    from code_review_graph.daemon import read_watch_health
    from code_review_graph.watch_set import watch_set

    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    repo = tmp_path / "new-project"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "fresh")
    (repo / "app.py").write_text("def newly_admitted(): return 1\n", encoding="utf-8")
    manifest = tmp_path / "watch.json"
    manifest.write_text(json.dumps({"repos": [{"repo": str(repo), "data_dir": str(tmp_path)}]}))
    stopping = threading.Event()
    failures: list[BaseException] = []

    def run():
        try:
            watch_set(manifest, stop_event=stopping)
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            health = read_watch_health(repo)
            if health and health.get("phase") == "watching":
                break
            if failures:
                raise failures[0]
            time.sleep(0.05)
        else:
            raise AssertionError("watcher did not admit new project")
        assert thread.is_alive()
    finally:
        stopping.set()
        thread.join(timeout=10)
    assert failures == []
def test_watch_admission_without_head_refuses_known_legacy_project(
    tmp_path, monkeypatch,
):
    import pytest

    from code_review_graph.graph import GraphStore
    from code_review_graph.shared_seed import SeedUnavailableError, record_seed_origin, seed_checkout

    root = tmp_path / "root"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    monkeypatch.setattr("code_review_graph.shared_seed.discover_worktrees", lambda _root: [])
    monkeypatch.setattr(
        "code_review_graph.shared_seed.repository_scopes",
        lambda _root: ("known-project",),
    )
    with GraphStore(db, checkout=root) as store:
        record_seed_origin(store, root)
        with pytest.raises(SeedUnavailableError, match="No compatible published graph"):
            seed_checkout(
                store, profile="", manifest="", files={}, head="", admission=True,
            )


def test_watch_admission_without_head_allows_proven_new_project(
    tmp_path, monkeypatch,
):
    from code_review_graph.graph import GraphStore
    from code_review_graph.shared_seed import seed_checkout

    root = tmp_path / "root"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    monkeypatch.setattr("code_review_graph.shared_seed.discover_worktrees", lambda _root: [])
    with GraphStore(db, checkout=root) as store:
        assert seed_checkout(
            store, profile="", manifest="", files={}, head="", admission=True,
        ) is None


def test_legacy_shared_namespace_migration_restores_seed_origin(
    tmp_path, monkeypatch,
):
    import sqlite3

    from code_review_graph.shared_sqlite import migrate_selected_database

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    root, _idle, _child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(root))["status"] == "ok"
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE crg_seed_origins")
        conn.execute("UPDATE _crg_shared SET version=3")

    previous, current, issues = migrate_selected_database()

    assert (previous, current, issues) == (3, 4, 0)
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT root FROM crg_seed_origins WHERE root=?", (str(root.resolve()),),
        ).fetchall()
    assert rows == [(str(root.resolve()),)]

    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    monkeypatch.setattr("code_review_graph.shared_seed.discover_worktrees", lambda _root: [])
    with GraphStore(db, checkout=_child.resolve()) as store:
        refresh_shared_watch(_child.resolve(), store, None, None)
        assert store.get_metadata("generation_seeded_from") == str(root.resolve())


def test_legacy_removed_worktree_blocks_full_only_for_descendant_history(
    tmp_path, monkeypatch,
):
    import sqlite3
    import pytest

    from code_review_graph.graph import GraphStore
    from code_review_graph.shared_seed import SeedUnavailableError, seed_checkout
    from code_review_graph.shared_sqlite import migrate_selected_database

    primary, origin, child = _repo_with_worktrees(tmp_path)
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    assert build_or_update_graph(full_rebuild=True, repo_root=str(origin))["status"] == "ok"
    _git(primary, "worktree", "remove", str(origin))
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE crg_seed_origins")
        conn.execute("UPDATE _crg_shared SET version=3")
    assert migrate_selected_database() == (3, 4, 1)

    monkeypatch.setattr("code_review_graph.shared_seed.discover_worktrees", lambda _root: [])
    with GraphStore(db, checkout=child) as store:
        with pytest.raises(SeedUnavailableError, match="No compatible published graph"):
            seed_checkout(store, profile="", manifest="", files={}, head="", admission=True)

    independent = tmp_path / "independent"
    independent.mkdir()
    _git(independent, "init", "-q", "-b", "main")
    _git(independent, "config", "user.email", "t@example.com")
    _git(independent, "config", "user.name", "t")
    (independent / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    _git(independent, "add", "b.py")
    _git(independent, "commit", "-q", "-m", "independent")
    with GraphStore(db, checkout=independent) as store:
        assert seed_checkout(
            store, profile="", manifest="", files={}, head="", admission=True,
        ) is None
