"""Tests for the graph-not-built guard on read tools.

A read tool run against a repo whose graph was never built must return a
``not_built`` status instead of a misleading empty result. A built graph
(even one with zero matches) must keep returning a normal response.
"""

from __future__ import annotations

import builtins
import json
import sqlite3
from pathlib import Path, PureWindowsPath

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo
from code_review_graph.tools import (
    get_architecture_overview_func,
    get_impact_radius,
    list_communities_func,
    list_flows,
    list_graph_stats,
    query_graph,
    semantic_search_nodes,
)
from code_review_graph.tools._common import (
    _get_store_for_read,
    _graph_is_built,
    _not_built_response,
)


def _make_unbuilt_repo(tmp_path: Path) -> Path:
    """A repo that looks like a project root but has never been built."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".code-review-graph").mkdir()
    return tmp_path


def _make_built_repo(tmp_path: Path, *, with_nodes: bool = True) -> Path:
    """A repo with a real graph.db that has been through a build."""
    (tmp_path / ".git").mkdir()
    db_dir = tmp_path / ".code-review-graph"
    db_dir.mkdir()
    db_path = db_dir / "graph.db"
    with GraphStore(db_path) as store:
        if with_nodes:
            store.upsert_node(
                NodeInfo(
                    kind="File",
                    name="a.py",
                    file_path=str(tmp_path / "a.py"),
                    line_start=1,
                    line_end=10,
                    language="python",
                )
            )
            store.upsert_node(
                NodeInfo(
                    kind="Function",
                    name="hello",
                    file_path=str(tmp_path / "a.py"),
                    line_start=2,
                    line_end=4,
                    language="python",
                )
            )
        else:
            # Simulate a build over an empty repo: a build marker is written
            # even though no nodes were produced.
            store.set_metadata("last_updated", "2026-01-01T00:00:00")
            store.set_metadata("last_build_type", "full")
        store.commit()
    return tmp_path


# ---------------------------------------------------------------------------
# Helper-level unit tests
# ---------------------------------------------------------------------------


def test_not_built_response_shape():
    resp = _not_built_response()
    assert resp["status"] == "not_built"
    assert "build_or_update_graph_tool" in resp["message"]
    assert resp["next_tool_suggestions"] == ["build_or_update_graph_tool"]


def test_graph_is_built_false_when_empty(tmp_path):
    db_path = tmp_path / "graph.db"
    with GraphStore(db_path) as store:
        assert _graph_is_built(store) is False


def test_graph_is_built_true_with_nodes(tmp_path):
    db_path = tmp_path / "graph.db"
    with GraphStore(db_path) as store:
        store.upsert_node(
            NodeInfo(
                kind="File",
                name="a.py",
                file_path="a.py",
                line_start=1,
                line_end=1,
                language="python",
            )
        )
        store.commit()
        assert _graph_is_built(store) is True


def test_graph_is_built_true_with_build_marker_no_nodes(tmp_path):
    db_path = tmp_path / "graph.db"
    with GraphStore(db_path) as store:
        store.set_metadata("last_updated", "2026-01-01T00:00:00")
        store.commit()
        assert _graph_is_built(store) is True


def test_get_store_for_read_missing_db(tmp_path):
    _make_unbuilt_repo(tmp_path)
    store, root, not_built = _get_store_for_read(str(tmp_path))
    assert store is None
    assert root is None
    assert not_built is not None
    assert not_built["status"] == "not_built"
    # No graph.db should have been created by the guard.
    assert not (tmp_path / ".code-review-graph" / "graph.db").exists()


def test_get_store_for_read_built(tmp_path):
    _make_built_repo(tmp_path)
    store, root, not_built = _get_store_for_read(str(tmp_path))
    try:
        assert not_built is None
        assert store is not None
        assert root is not None
    finally:
        if store is not None:
            store.close()


# ---------------------------------------------------------------------------
# Read tools on an unbuilt repo -> not_built
# ---------------------------------------------------------------------------


def test_query_graph_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = query_graph(pattern="callers_of", target="anything", repo_root=str(tmp_path))
    assert result["status"] == "not_built"
    assert "build_or_update_graph_tool" in result["next_tool_suggestions"]


def test_semantic_search_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = semantic_search_nodes("anything", repo_root=str(tmp_path))
    assert result["status"] == "not_built"


def test_impact_radius_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = get_impact_radius(changed_files=["a.py"], repo_root=str(tmp_path))
    assert result["status"] == "not_built"


def test_list_graph_stats_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = list_graph_stats(repo_root=str(tmp_path))
    assert result["status"] == "not_built"


def test_list_flows_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = list_flows(repo_root=str(tmp_path))
    assert result["status"] == "not_built"


def test_list_communities_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = list_communities_func(repo_root=str(tmp_path))
    assert result["status"] == "not_built"


def test_architecture_overview_unbuilt_returns_not_built(tmp_path):
    _make_unbuilt_repo(tmp_path)
    result = get_architecture_overview_func(repo_root=str(tmp_path))
    assert result["status"] == "not_built"


# ---------------------------------------------------------------------------
# Built graph with no match -> normal empty result (NOT the guard)
# ---------------------------------------------------------------------------


def test_query_graph_built_no_match_is_not_guarded(tmp_path):
    _make_built_repo(tmp_path)
    result = query_graph(
        pattern="callers_of",
        target="does_not_exist",
        repo_root=str(tmp_path),
    )
    assert result["status"] != "not_built"
    # Real "no node" path, not the build guard.
    assert result["status"] in ("not_found", "ok")


def test_semantic_search_built_no_match_is_not_guarded(tmp_path):
    _make_built_repo(tmp_path)
    result = semantic_search_nodes("zzz_nonexistent_zzz", repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["results"] == []


def test_semantic_search_without_embeddings_reports_lexical_mode(tmp_path):
    from code_review_graph.search import rebuild_fts_index

    _make_built_repo(tmp_path)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        rebuild_fts_index(store)
    result = semantic_search_nodes("hello", repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["search_mode"] == "fts"


def test_semantic_search_without_embeddings_does_not_import_provider(tmp_path, monkeypatch):
    _make_built_repo(tmp_path)
    real_import = builtins.__import__

    def fail_embeddings_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "code_review_graph.embeddings" or (
            level and fromlist and "EmbeddingStore" in fromlist
        ):
            raise AssertionError(
                "semantic_search_nodes must not import embedding providers when no vectors exist"
            )
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_embeddings_import)

    result = semantic_search_nodes("zzz_nonexistent_zzz", repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["results"] == []


def test_list_graph_stats_built_returns_ok(tmp_path):
    _make_built_repo(tmp_path)
    result = list_graph_stats(repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["total_nodes"] >= 1


def test_list_graph_stats_does_not_initialize_embedding_provider(tmp_path, monkeypatch):
    _make_built_repo(tmp_path)

    def fail_provider(*_args, **_kwargs):
        raise AssertionError("list_graph_stats must not initialize embedding providers")

    monkeypatch.setattr("code_review_graph.embeddings.get_provider", fail_provider)

    result = list_graph_stats(repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["embeddings_count"] == 0


def test_list_graph_stats_does_not_hide_broken_embeddings_schema(tmp_path):
    _make_built_repo(tmp_path)
    db_path = tmp_path / ".code-review-graph" / "graph.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE VIEW embeddings AS SELECT * FROM missing_embedding_table")
        conn.commit()
    finally:
        conn.close()

    try:
        list_graph_stats(repo_root=str(tmp_path))
    except sqlite3.OperationalError as exc:
        assert "missing_embedding_table" in str(exc)
    else:
        raise AssertionError("broken embeddings schema must fail loud")


def test_built_but_empty_graph_is_not_guarded(tmp_path):
    """A build over an empty repo (0 nodes + build marker) is not 'not_built'."""
    _make_built_repo(tmp_path, with_nodes=False)
    result = list_graph_stats(repo_root=str(tmp_path))
    assert result["status"] == "ok"
    assert result["total_nodes"] == 0


def test_shared_read_reports_checkout_being_prepared(tmp_path, monkeypatch):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_unbuilt_repo(tmp_path)
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CRG_WATCH_MANAGED", "1")
    queued = query_graph(pattern="callers_of", target="anything", repo_root=str(root))
    assert queued["phase"] == "awaiting-admission"
    supervisor = _WatchSupervisor(root, watch_health_path(root))
    supervisor.report_health(
        observer_alive=True, phase="waiting-for-seed", detail="profile_mismatch",
    )
    result = query_graph(pattern="callers_of", target="anything", repo_root=str(root))
    assert result["status"] == "pending"
    assert result["repo"] == str(root)
    assert result["message"] == "profile_mismatch"
    supervisor.report_health(
        observer_alive=False, phase="failed", detail="database is locked", force=True,
    )
    result = query_graph(pattern="callers_of", target="anything", repo_root=str(root))
    assert result["status"] == "error"
    assert "failed and will start again: database is locked" in result["error"]
    monkeypatch.setattr("code_review_graph.daemon.pid_alive", lambda _pid: False)
    result = query_graph(pattern="callers_of", target="anything", repo_root=str(root))
    assert "will start again" not in result["error"], "the watcher that would retry is gone"


def _make_managed_shared_graph(tmp_path, monkeypatch):
    from code_review_graph.build_state import BUILD_COMPLETE, BUILD_STATE_KEY

    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    root = _make_unbuilt_repo(repo_path)
    database = tmp_path / "shared.db"
    monkeypatch.setenv("CRG_SHARED_DB", str(database))
    monkeypatch.setenv("CRG_WATCH_MANAGED", "1")
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))
    with GraphStore(database, checkout=root) as store:
        store.set_metadata("last_build_type", "full")
        store.set_metadata("git_head_sha", "indexed-head")
        store.set_metadata(BUILD_STATE_KEY, BUILD_COMPLETE)
    return root


@pytest.mark.parametrize("indexed", [True, False])
def test_unadmitted_checkout_names_the_admitted_root_that_holds_it(
    tmp_path, monkeypatch, indexed,
):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    nested = root / "member"
    nested.mkdir()
    _make_unbuilt_repo(nested)
    if indexed:
        with GraphStore(tmp_path / "shared.db", checkout=root) as store:
            path = str(nested / "a.py")
            store.upsert_node(
                NodeInfo(
                    kind="File", name=path, file_path=path,
                    line_start=1, line_end=1, language="python",
                )
            )
            store.commit()
    _WatchSupervisor(root, watch_health_path(root)).report_health(
        observer_alive=True, phase="watching", detail="",
    )

    result = query_graph(pattern="callers_of", target="anything", repo_root=str(nested))

    assert result["phase"] == "awaiting-admission"
    assert result["repo"] == str(nested)
    assert result.get("covering_root") == (str(root) if indexed else None)
    assert (f"repo_root={root}" in result["message"]) is indexed


@pytest.mark.parametrize("parent_state", ["old-schema", "failed-watcher"])
def test_unusable_ancestor_is_not_offered_and_does_not_break_the_answer(
    tmp_path, monkeypatch, parent_state,
):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    nested = root / "member"
    nested.mkdir()
    _make_unbuilt_repo(nested)
    with GraphStore(tmp_path / "shared.db", checkout=root) as store:
        path = str(nested / "a.py")
        store.upsert_node(
            NodeInfo(
                kind="File", name=path, file_path=path,
                line_start=1, line_end=1, language="python",
            )
        )
        if parent_state == "old-schema":
            store.set_metadata("schema_version", "1")
        store.commit()
    _WatchSupervisor(root, watch_health_path(root)).report_health(
        observer_alive=parent_state != "failed-watcher",
        phase="failed" if parent_state == "failed-watcher" else "watching",
        detail="", force=True,
    )

    result = query_graph(pattern="callers_of", target="anything", repo_root=str(nested))

    assert result["status"] == "pending"
    assert result["phase"] == "awaiting-admission"
    assert "covering_root" not in result


def test_directory_membership_uses_graph_separators(tmp_path):
    """Stored paths always use ``/``, whatever the platform of the query."""
    with GraphStore(tmp_path / "graph.db") as store:
        store.upsert_node(
            NodeInfo(
                kind="File", name="C:/r/member/a.py", file_path="C:/r/member/a.py",
                line_start=1, line_end=1, language="python",
            )
        )
        store.commit()

        assert store.has_file_under(PureWindowsPath("C:/r/member"))
        assert not store.has_file_under(PureWindowsPath("C:/r/memb"))


def test_managed_stale_graph_waits_without_health_evidence(tmp_path, monkeypatch):
    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "code_review_graph.tools._common._read_live_git_head", lambda _root: "current-head",
    )

    store, resolved, result = _get_store_for_read(str(root))

    assert store is None
    assert resolved is None
    assert result["status"] == "pending"
    assert result["phase"] == "awaiting-admission"
    assert result["head"] == "current-head"
    assert result["indexed_head"] == "indexed-head"


def test_managed_stale_graph_waits_for_a_live_watcher(tmp_path, monkeypatch):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "code_review_graph.tools._common._read_live_git_head", lambda _root: "current-head",
    )
    _WatchSupervisor(root, watch_health_path(root)).report_health(
        observer_alive=True, phase="watching", watched_paths=1, force=True,
    )

    store, resolved, result = _get_store_for_read(str(root))

    assert store is None
    assert resolved is None
    assert result["status"] == "pending"
    assert result["phase"] == "watching"


def test_managed_stale_graph_reports_a_dead_watcher(tmp_path, monkeypatch):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "code_review_graph.tools._common._read_live_git_head", lambda _root: "current-head",
    )
    _WatchSupervisor(root, watch_health_path(root)).report_health(
        observer_alive=True, phase="watching", watched_paths=1, force=True,
    )
    monkeypatch.setattr("code_review_graph.daemon.pid_alive", lambda _pid: False)

    store, resolved, result = _get_store_for_read(str(root))

    assert store is None
    assert resolved is None
    assert result["status"] == "error"
    assert "stopped" in result["error"]


def test_managed_stale_graph_reports_health_for_another_root(tmp_path, monkeypatch):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "code_review_graph.tools._common._read_live_git_head", lambda _root: "current-head",
    )
    other = tmp_path / "other"
    other.mkdir()
    _WatchSupervisor(other, watch_health_path(other)).report_health(
        observer_alive=True, phase="watching", watched_paths=1, force=True,
    )
    health_file = watch_health_path(other).read_text(encoding="utf-8")
    watch_health_path(root).parent.mkdir(parents=True, exist_ok=True)
    watch_health_path(root).write_text(health_file, encoding="utf-8")

    store, resolved, result = _get_store_for_read(str(root))

    assert store is None
    assert resolved is None
    assert result["status"] == "error"
    assert "different checkout" in result["error"]


def test_managed_stale_graph_reports_stale_health(tmp_path, monkeypatch):
    from code_review_graph.daemon import watch_health_path
    from code_review_graph.incremental import _WatchSupervisor

    root = _make_managed_shared_graph(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "code_review_graph.tools._common._read_live_git_head", lambda _root: "current-head",
    )
    _WatchSupervisor(root, watch_health_path(root)).report_health(
        observer_alive=True, phase="watching", watched_paths=1, force=True,
    )
    health = json.loads(watch_health_path(root).read_text(encoding="utf-8"))
    health["updated_at"] = 0
    watch_health_path(root).write_text(json.dumps(health), encoding="utf-8")

    store, resolved, result = _get_store_for_read(str(root))

    assert store is None
    assert resolved is None
    assert result["status"] == "error"
    assert "stale" in result["error"]
