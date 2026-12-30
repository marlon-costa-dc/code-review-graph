"""Every peer a shared seed considers is accounted for, selected or rejected with a reason.

Skipped peers used to vanish without a trace, so a cold build could not be
told apart from a missing peer (flext-s2ugf.2.4).
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import pytest

from code_review_graph.tools.build import build_or_update_graph


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_watch_repairs_deleted_index_entry_even_when_request_matches(tmp_path, monkeypatch):
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import incremental_update
    from code_review_graph.tools.build import refresh_shared_watch

    root, _, _ = _repo_with_worktrees(tmp_path)
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    with GraphStore(db, checkout=root) as store:
        refresh_shared_watch(root, store, None, None)
        stale = root / "removed.py"
        stale.write_text("def removed(): return 1\n", encoding="utf-8")
        with store.refresh():
            incremental_update(root, store, changed_files=["removed.py"], reconcile_stale=False)
        assert store.get_nodes_by_file(str(stale))
        stale.unlink()

        refresh_shared_watch(root, store, None, None)

        assert not store.get_nodes_by_file(str(stale))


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
    with GraphStore(db, checkout=child.resolve(), read_only=True) as store:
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


@pytest.mark.e2e
def test_divergent_seed_publishes_complete_generations_across_payload_batches(
    tmp_path, monkeypatch,
):
    from code_review_graph.graph import GraphStore

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    primary, _, child = _repo_with_worktrees(tmp_path)
    names = {f"indexed_{index}" for index in range(300)}
    (primary / "bulk.py").write_text(
        "\n".join(f"def {name}(): return 1\n" for name in sorted(names)), encoding="utf-8",
    )
    _git(primary, "add", "bulk.py")
    _git(primary, "commit", "-qm", "index stable payloads")
    _git(child, "merge", "--ff-only", "main")
    (child / "a.py").write_text("def revised(): return 2\n", encoding="utf-8")
    _git(child, "commit", "-qam", "change one file")

    assert build_or_update_graph(full_rebuild=True, repo_root=str(primary))["status"] == "ok"
    seeded = build_or_update_graph(full_rebuild=True, repo_root=str(child), seed_from=str(primary))
    assert seeded["seeded_from"] == str(primary.resolve())
    for checkout, branch, changed in ((primary, "main", "a"), (child, "child", "revised")):
        with GraphStore(db, checkout=checkout, read_only=True) as store:
            with store.open_generation(f"refs/heads/{branch}") as published:
                functions = {node.name for node in published.get_nodes_by_kind(["Function"])}
        assert functions == names | {changed}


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
    from code_review_graph.shared_seed import (
        SeedUnavailableError,
        record_seed_origin,
        seed_checkout,
    )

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

    assert (previous, current, issues) == (3, 5, 0)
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


@pytest.mark.concurrency
def test_legacy_removed_worktree_blocks_full_only_for_descendant_history(
    tmp_path, monkeypatch,
):
    import sqlite3

    from code_review_graph.graph import GraphStore
    from code_review_graph.shared_seed import SeedUnavailableError, seed_checkout
    from code_review_graph.shared_sqlite import migrate_selected_database
    from code_review_graph.tools.build import refresh_shared_watch

    primary, origin, child = _repo_with_worktrees(tmp_path)
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    assert build_or_update_graph(full_rebuild=True, repo_root=str(origin))["status"] == "ok"
    _git(primary, "worktree", "remove", str(origin))
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE crg_seed_origins")
        conn.execute("UPDATE _crg_shared SET version=3")
    assert migrate_selected_database() == (3, 5, 1)
    with sqlite3.connect(db) as conn:
        # A retained diagnostic outlives the materialization after namespace purge.
        conn.execute(
            "INSERT INTO crg_shared_migration_issues VALUES (?, ?)",
            ("crg_" + "0" * 64 + "_", "unresolved legacy origin"),
        )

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

    # An authoritative peer now satisfies admission without probing the same
    # unresolved legacy ancestry. Trace real Git rather than replacing it.
    assert build_or_update_graph(full_rebuild=True, repo_root=str(primary))["status"] == "ok"
    trace = tmp_path / "git.trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    with GraphStore(db, checkout=child) as store:
        refresh_shared_watch(child, store, None, None)
        assert store.get_metadata("generation_seeded_from") == str(primary.resolve())
    assert "merge-base --is-ancestor" not in trace.read_text(encoding="utf-8")


@pytest.mark.parametrize("supersede_again", [False, True])
def test_watch_catches_up_once_before_atomic_publication(tmp_path, monkeypatch, supersede_again):
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import _WatchPublicationSupersededError
    from code_review_graph.postprocessing import run_post_processing

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    source = root / "a.py"
    source.write_text("def original(): return 0\n", encoding="utf-8")
    _git(root, "add", "a.py")
    _git(root, "commit", "-q", "-m", "init")
    _watch(db, root, run_post_processing)
    source.write_text("def intermediate(): return 1\n", encoding="utf-8")
    calls = []

    def edit_during_refresh(store, **kwargs):
        calls.append(kwargs.get("changed_files"))
        result = run_post_processing(store, **kwargs)
        if len(calls) == 1:
            source.write_text("def current(): return 2\n", encoding="utf-8")
        elif supersede_again:
            source.write_text("def newer(): return 3\n", encoding="utf-8")
        return result

    if supersede_again:
        with pytest.raises(_WatchPublicationSupersededError):
            _watch(db, root, edit_during_refresh)
    else:
        _watch(db, root, edit_during_refresh)
    assert calls == [None, ["a.py"]]
    with GraphStore(db, checkout=root, read_only=True) as reader:
        expected = "original" if supersede_again else "current"
        assert {node.name for node in reader.get_all_nodes()} == {expected}
        assert reader.search_nodes(expected)
        assert not reader.search_nodes("intermediate")


def _watch(db: Path, checkout: Path, callback=None) -> None:
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    with GraphStore(db, checkout=checkout.resolve()) as store:
        refresh_shared_watch(checkout.resolve(), store, None, callback)


def _metadata(db: Path, checkout: Path, *keys: str) -> list[str | None]:
    from code_review_graph.graph import GraphStore

    with GraphStore(db, checkout=checkout.resolve(), read_only=True) as store:
        return [store.get_metadata(key) for key in keys]


def test_callbackless_watch_publishes_a_pending_seed_peer(tmp_path, monkeypatch):
    import json

    from code_review_graph.build_state import REFRESH_REQUEST_KEY

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, child = _repo_with_worktrees(tmp_path)

    _watch(db, peer)

    state, level, record = _metadata(
        db, peer, "build_state", "postprocess_level", REFRESH_REQUEST_KEY,
    )
    assert (state, level) == ("postprocess-pending", "none")
    published = json.loads(record)["result"]
    assert published["generation_sha256"]
    assert published["postprocess_level"] == "none"

    seeded = build_or_update_graph(full_rebuild=True, repo_root=str(child))

    assert seeded["build_type"] == "seed"
    assert seeded["seeded_from"] == str(peer.resolve())
    assert seeded["postprocess_level"] == "full"
    assert _metadata(db, child, "build_state", "postprocess_level") == ["complete", "full"]


def test_watch_with_callback_does_not_reuse_a_pending_refresh(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, _child = _repo_with_worktrees(tmp_path)
    _watch(db, peer)
    calls: list[dict] = []

    def postprocess(_store, **kwargs):
        calls.append(kwargs)
        return {}

    _watch(db, peer, postprocess)

    assert calls == [{}]
    assert _metadata(db, peer, "build_state", "postprocess_level") == ["complete", "full"]


def test_seed_that_reparses_files_does_not_claim_full_postprocessing(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    (child / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    seen: list[tuple[str | None, str | None]] = []

    def postprocess(store, **_kwargs):
        seen.append((store.get_metadata("build_state"), store.get_metadata("postprocess_level")))
        return {}

    _watch(db, child, postprocess)

    assert seen == [("postprocess-pending", "none")]
    assert _metadata(db, child, "generation_seeded_from") == [str(peer.resolve())]


_CHAIN = (
    "def leaf():\n    return 1\n\n\n"
    "def mid():\n    return leaf()\n\n\n"
    "def main():\n    return mid()\n"
)


def _chain_repo(tmp_path: Path) -> tuple[Path, Path]:
    peer, _idle, child = _repo_with_worktrees(tmp_path)
    for checkout in (peer, child):
        (checkout / "a.py").write_text(_CHAIN, encoding="utf-8")
        _git(checkout, "commit", "-q", "-am", "chain")
    return peer, child


def _derived(db: Path, checkout: Path) -> tuple[int, int]:
    from code_review_graph.graph import GraphStore

    with GraphStore(db, checkout=checkout.resolve(), read_only=True) as store:
        return store.count_flows(), len(store.get_communities_list())


def test_callbackless_watch_after_a_flow_node_is_deleted_publishes(tmp_path, monkeypatch):
    import json

    from code_review_graph.build_state import REFRESH_REQUEST_KEY

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _child = _chain_repo(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    assert _derived(db, peer)[0] > 0
    (peer / "a.py").write_text(
        "def leaf():\n    return 1\n\n\ndef main():\n    return leaf()\n", encoding="utf-8",
    )
    _git(peer, "commit", "-q", "-am", "drop mid")

    _watch(db, peer)

    state, level, record = _metadata(
        db, peer, "build_state", "postprocess_level", REFRESH_REQUEST_KEY,
    )
    assert (state, level) == ("postprocess-pending", "none")
    assert json.loads(record)["result"]["generation_sha256"]


def test_update_does_not_reuse_a_callbackless_watch_refresh(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, _child = _repo_with_worktrees(tmp_path)
    _watch(db, peer)

    updated = build_or_update_graph(full_rebuild=False, repo_root=str(peer))

    assert not updated.get("refresh_reused")
    assert updated["postprocess_level"] == "full"
    assert _metadata(db, peer, "build_state", "postprocess_level") == ["complete", "full"]


def test_skip_postprocess_update_reuses_its_pending_refresh(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, _child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    (peer / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    _git(peer, "commit", "-q", "-am", "change")
    first = build_or_update_graph(repo_root=str(peer), postprocess="none")
    assert _metadata(db, peer, "build_state") == ["postprocess-pending"]

    again = build_or_update_graph(repo_root=str(peer), postprocess="none")

    assert again["refresh_reused"] is True
    assert again["generation_sha256"] == first["generation_sha256"]


def test_seed_from_a_pending_peer_recomputes_derived_data(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, child = _chain_repo(tmp_path)
    _watch(db, peer)

    seeded = build_or_update_graph(full_rebuild=True, repo_root=str(child))

    assert seeded["build_type"] == "seed"
    flows, communities = _derived(db, child)
    assert flows > 0
    assert communities > 0


def _published_flows(db: Path) -> list[int]:
    import json
    import sqlite3

    with sqlite3.connect(db) as conn:
        return [len(json.loads(data)["flows"]) for (data,) in conn.execute(
            "SELECT data FROM crg_generation_projections ORDER BY ref",
        )]


def test_callbackless_watch_with_no_change_keeps_a_full_build(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _child = _chain_repo(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    derived = _derived(db, peer)
    published = _published_flows(db)
    assert derived[0] > 0
    assert published and all(published)

    _watch(db, peer)

    assert _metadata(db, peer, "build_state", "postprocess_level") == ["complete", "full"]
    assert _derived(db, peer) == derived
    assert _published_flows(db) == published


def test_callbackless_watch_seed_from_a_complete_peer_keeps_its_full_level(
    tmp_path, monkeypatch,
):
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, child = _chain_repo(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"

    _watch(db, child)
    _watch(db, child)

    assert _metadata(db, child, "build_state", "postprocess_level", "generation_seeded_from") == [
        "complete", "full", str(peer.resolve()),
    ]
    assert _metadata(db, child, "generation_seed_ref")[0]
    published = _published_flows(db)
    assert len(published) == 2
    assert all(published)


def test_callbackless_watch_event_does_not_keep_a_full_claim(tmp_path, monkeypatch):
    import threading
    import time

    from code_review_graph.daemon import read_watch_health
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import start_watch_thread

    def until(predicate, what: str) -> None:
        deadline = time.monotonic() + 30
        while not predicate():
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            time.sleep(0.2)

    def has_b() -> bool:
        with GraphStore(db, checkout=peer.resolve(), read_only=True) as reader:
            return any(node.name == "b" for node in reader.get_all_nodes())

    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    peer, _idle, _child = _repo_with_worktrees(tmp_path)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    stop = threading.Event()
    with GraphStore(db, checkout=peer.resolve()) as store:
        watcher = start_watch_thread(peer.resolve(), store, stop_event=stop)
        try:
            until(lambda: (read_watch_health(peer) or {}).get("phase") == "watching", "watching")
            assert _metadata(db, peer, "build_state", "postprocess_level") == ["complete", "full"]
            (peer / "a.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
            until(has_b, "the watcher to index b")
        finally:
            stop.set()
            watcher.join(timeout=10)
    assert not watcher.is_alive()

    assert _metadata(db, peer, "build_state", "postprocess_level") == [
        "postprocess-pending", "none",
    ]


def test_watch_cpp_identity_migration_publishes_only_after_callback(tmp_path, monkeypatch):
    import pytest

    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import CPP_IDENTITY_VERSION
    from code_review_graph.parser import NodeInfo
    from code_review_graph.tools.build import refresh_shared_watch

    root, _, _ = _repo_with_worktrees(tmp_path)
    cpp = root / "legacy.cpp"
    cpp.write_text("void run(int value) {}\n", encoding="utf-8")
    _git(root, "add", "legacy.cpp")
    _git(root, "commit", "-q", "-m", "add cpp")
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    with GraphStore(db, checkout=root) as store:
        refresh_shared_watch(root, store, None, None)
        with store.refresh():
            store.store_file_nodes_edges(str(cpp), [NodeInfo(
                kind="Function", name="run", file_path=str(cpp),
                line_start=1, line_end=1, language="cpp",
            )], [])
            store.set_metadata("cpp_identity_version", "old")

        def failed_callback(_store):
            raise RuntimeError("callback failed")

        with pytest.raises(RuntimeError, match="callback failed"):
            refresh_shared_watch(root, store, None, failed_callback)
        assert store.get_metadata("cpp_identity_version") == "old"
        assert store.get_node(f"{cpp}::run") is not None
        calls = []

        def callback(graph):
            calls.append(graph.get_node(f"{cpp}::run(int)") is not None)
            return {}

        refresh_shared_watch(root, store, None, callback)
        assert calls == [True]
        assert store.get_metadata("cpp_identity_version") == CPP_IDENTITY_VERSION
        assert store.get_node(f"{cpp}::run") is None


def test_watch_refuses_interrupted_full_build_until_explicit_recovery(tmp_path, monkeypatch):
    import pytest

    from code_review_graph.errors import GraphStoreError
    from code_review_graph.graph import GraphStore
    from code_review_graph.tools.build import refresh_shared_watch

    root, _, _ = _repo_with_worktrees(tmp_path)
    db = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    with GraphStore(db, checkout=root) as store:
        refresh_shared_watch(root, store, None, None)
        with store.refresh():
            store.set_metadata("cpp_identity_pending", "full-build-in-progress")
            store.set_metadata("build_state", "in-progress")
        monkeypatch.setattr(
            "code_review_graph.tools.build.full_build",
            lambda *_args, **_kwargs: pytest.fail("watcher must not run full build"),
        )
        with pytest.raises(GraphStoreError, match="explicit full build"):
            refresh_shared_watch(root, store, None, lambda _store: pytest.fail("published"))
        assert store.get_metadata("build_state") == "in-progress"
