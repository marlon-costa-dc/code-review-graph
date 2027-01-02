"""One process watches every repository a manifest names (``watch --manifest``).

Real repositories, real graphs, the real watchdog observer: the tests prove
that both repositories are watched by this one process, that an edit reaches
the right graph, that replacing the manifest stops and starts watchers live,
and that a repository that fails leaves the others watched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import code_review_graph.incremental as incremental
import code_review_graph.watch_set as watch_set_module
from code_review_graph import watch_registry
from code_review_graph.daemon import read_watch_health, watch_health_path
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.locking import WriteLock
from code_review_graph.shared_sqlite import UnbuiltCheckoutError
from code_review_graph.watch_set import load_manifest, watch_set


def cli_main_argv(argv: list[str]) -> None:
    """Run the real console entry point with ``argv``."""
    import sys
    from unittest.mock import patch

    from code_review_graph.cli import main

    with patch.object(sys, "argv", ["code-review-graph", *argv]):
        main()

_DEADLINE_SECONDS = 60.0


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")


@pytest.fixture
def quick_retries(monkeypatch):
    """Failed checkouts start again after 0.1 s, the first delay and its floor."""
    monkeypatch.setattr(watch_set_module, "_RESTART_BACKOFF_BASE", 0.1)
    monkeypatch.setattr(watch_set_module, "_RESTART_BACKOFF_MAX", 0.3)
    monkeypatch.setattr(watch_set_module, "_WATCH_TICK_SECONDS", 0.1)


def _repo(root: Path, name: str) -> tuple[Path, Path]:
    repo = root / name
    repo.mkdir()
    (repo / "app.py").write_text("def first():\n    return 1\n", encoding="utf-8")
    data_dir = root / f"{name}-graph"
    data_dir.mkdir()
    with GraphStore(data_dir / "graph.db") as store:
        full_build(repo, store)
    return repo, data_dir


def _write_manifest(path: Path, entries: list[tuple[Path, Path]]) -> None:
    staged = path.with_suffix(".tmp")
    staged.write_text(
        json.dumps({"repos": [{"repo": str(r), "data_dir": str(d)} for r, d in entries]}),
        encoding="utf-8",
    )
    os.replace(staged, path)


def _shared_seed_worktrees(tmp_path: Path, *branches: str) -> tuple[Path, tuple[Path, ...]]:
    primary = tmp_path / "primary"
    primary.mkdir()
    (primary / "app.py").write_text("def initial(): return 1\n", encoding="utf-8")
    for args in (
        ("init", "-q", "-b", "main"),
        ("add", "app.py"),
        ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"),
    ):
        subprocess.run(["git", *args], cwd=primary, check=True)
    lanes = tuple((tmp_path / branch).resolve() for branch in branches)
    for branch, lane in zip(branches, lanes, strict=True):
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", branch, str(lane)],
            cwd=primary, check=True,
        )
    cli_main_argv(["build", "--repo", str(primary)])
    return primary, lanes


def _until(predicate, what: str) -> None:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.2)


def _watching(repo: Path) -> bool:
    health = read_watch_health(repo)
    return bool(health) and health.get("phase") == "watching"


def _failure_reported(repo: Path) -> str:
    """The reason in the health file of a repository that waits to start again."""
    health = read_watch_health(repo) or {}
    return health["detail"] if health.get("phase") == "failed" else ""


@contextmanager
def _running(manifest: Path):
    """Run ``watch_set`` on a thread; yield the failures that end it."""
    stop, failures = threading.Event(), []

    def run() -> None:
        try:
            watch_set(manifest, stop_event=stop)
        except BaseException as failure:  # surfaced to the test thread
            failures.append(failure)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield failures
    finally:
        stop.set()
        thread.join(timeout=_DEADLINE_SECONDS)
    assert not thread.is_alive()


def _has_function(data_dir: Path, name: str) -> bool:
    with GraphStore(data_dir / "graph.db", read_only=True) as store:
        return any(node.name == name for node in store.get_all_nodes())


def _has_shared_function(database: Path, repo: Path, name: str) -> bool:
    with GraphStore(database, checkout=repo, read_only=True) as store:
        return any(node.name == name for node in store.get_all_nodes())


def test_record_seed_origin_does_not_hide_identity_error_for_existing_root(
    tmp_path, monkeypatch,
):
    from code_review_graph import shared_seed
    from code_review_graph.errors import GraphStoreError

    root = tmp_path / "existing"
    root.mkdir()
    database = tmp_path / "shared.db"

    def fail_identity(_root):
        raise GraphStoreError("identity read failed")

    monkeypatch.setattr(shared_seed, "repository_scopes", fail_identity)
    with GraphStore(database, checkout=root) as store:
        with pytest.raises(GraphStoreError, match="identity read failed"):
            shared_seed.record_seed_origin(store, root)


def test_repository_identity_distinguishes_missing_leaf_from_invalid_paths(tmp_path):
    from code_review_graph.errors import GraphStoreError
    from code_review_graph.repository_identity import (
        RepositoryRootRemovedError,
        repository_scopes,
    )

    removed = tmp_path / "removed"
    with pytest.raises(RepositoryRootRemovedError):
        repository_scopes(removed)

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing-target")
    with pytest.raises(GraphStoreError) as symlink_error:
        repository_scopes(dangling)
    assert not isinstance(symlink_error.value, RepositoryRootRemovedError)

    missing_parent = tmp_path / "missing-parent" / "repo"
    with pytest.raises(GraphStoreError) as ancestor_error:
        repository_scopes(missing_parent)
    assert not isinstance(ancestor_error.value, RepositoryRootRemovedError)


def test_manifest_keeps_a_missing_repository_only_if_it_was_watched(tmp_path):
    """A name that never existed is a mistake; a deleted repository may come back."""
    known, link = tmp_path / "parent" / "known", tmp_path / "link"
    known.mkdir(parents=True)
    link.symlink_to(known)
    manifest = tmp_path / "watch.json"
    _write_manifest(manifest, [(link, tmp_path / "graph")])
    watched = [target.repo for target in load_manifest(manifest)]
    shutil.rmtree(known.parent)

    with pytest.raises(FileNotFoundError):
        load_manifest(manifest)
    kept = load_manifest(manifest, previously_watched=watched)

    assert [target.repo for target in kept] == watched == [known.resolve()]


class TestWatchSet:
    def test_removed_worktree_during_refresh_does_not_stop_surviving_lane(
        self, tmp_path, monkeypatch,
    ):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        primary = tmp_path / "project"
        primary.mkdir()
        (primary / "app.py").write_text("def original(): return 1\n", encoding="utf-8")

        def git(root: Path, *args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
            ).stdout.strip()

        git(primary, "init", "-q", "-b", "main")
        git(primary, "config", "user.name", "CRG")
        git(primary, "config", "user.email", "crg@example.org")
        git(primary, "add", "app.py")
        git(primary, "commit", "-q", "-m", "initial")

        removed = tmp_path / "removed-lane"
        survivor = tmp_path / "survivor-lane"
        git(primary, "worktree", "add", "-q", "-b", "removed", str(removed))
        git(primary, "worktree", "add", "-q", "-b", "survivor", str(survivor))
        from code_review_graph.tools.build import build_or_update_graph

        assert build_or_update_graph(full_rebuild=True, repo_root=str(removed))["status"] == "ok"
        assert build_or_update_graph(full_rebuild=True, repo_root=str(survivor))["status"] == "ok"
        initial_head = git(removed, "rev-parse", "HEAD")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(removed, tmp_path / "removed-graph"),
                                  (survivor, tmp_path / "survivor-graph")])

        entered_publication = threading.Event()
        resume_publication = threading.Event()
        publication_completed = threading.Event()
        publication_failures: list[BaseException] = []
        manifest_reloaded = threading.Event()
        armed = threading.Event()
        from code_review_graph.tools import build as build_module

        real_record_origin = build_module.record_seed_origin
        real_load_manifest = watch_set_module.load_manifest

        def pause_removed_publication(store, root):
            if armed.is_set() and Path(root) == removed.resolve():
                entered_publication.set()
                try:
                    assert resume_publication.wait(_DEADLINE_SECONDS)
                    return real_record_origin(store, root)
                except BaseException as failure:
                    publication_failures.append(failure)
                    raise
                finally:
                    publication_completed.set()
            return real_record_origin(store, root)

        def signal_manifest_reload(path, **kwargs):
            targets = real_load_manifest(path, **kwargs)
            if not removed.exists() and {target.repo for target in targets} == {survivor.resolve()}:
                manifest_reloaded.set()
            return targets

        monkeypatch.setattr(build_module, "record_seed_origin", pause_removed_publication)
        monkeypatch.setattr(watch_set_module, "load_manifest", signal_manifest_reload)
        from code_review_graph.postprocessing import run_post_processing

        stop = threading.Event()
        failures: list[BaseException] = []

        def run() -> None:
            try:
                watch_set(manifest, on_files_updated=run_post_processing, stop_event=stop)
            except BaseException as failure:
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(removed) and _watching(survivor), "both watch lanes")
            with GraphStore(database, checkout=removed, read_only=True) as store:
                initial_head = store.get_metadata("git_head_sha")
            armed.set()
            (removed / "app.py").write_text(
                "def original(): return 1\ndef removed_lane_update(): return 2\n",
                encoding="utf-8",
            )
            git(removed, "add", "app.py")
            git(removed, "commit", "-q", "-m", "update removed lane")
            assert entered_publication.wait(_DEADLINE_SECONDS)

            updated_head = git(removed, "rev-parse", "HEAD")
            try:
                git(primary, "worktree", "remove", str(removed))
                assert not removed.exists()
                assert str(removed) in manifest.read_text(encoding="utf-8")
                with GraphStore(database, checkout=removed, read_only=True) as store:
                    assert store.get_metadata("git_head_sha") == initial_head
                    assert not any(
                        node.name == "removed_lane_update" for node in store.get_all_nodes()
                    )
            finally:
                resume_publication.set()
                assert publication_completed.wait(_DEADLINE_SECONDS)

            assert len(publication_failures) == 1
            from code_review_graph.errors import GraphStoreError

            assert isinstance(publication_failures[0], GraphStoreError)
            assert initial_head != updated_head
            _until(
                lambda: not watch_health_path(removed).exists(),
                "the failed refresh to roll back and close its watch",
            )
            with GraphStore(database, checkout=removed, read_only=True) as store:
                assert store.get_metadata("git_head_sha") == initial_head
                assert store.get_metadata("git_head_sha") != updated_head
                assert not any(node.name == "removed_lane_update" for node in store.get_all_nodes())

            _write_manifest(manifest, [(survivor, tmp_path / "survivor-graph")])
            _until(
                lambda: manifest_reloaded.is_set() or failures,
                "manifest reload or a watcher failure",
            )
            assert manifest_reloaded.is_set(), f"watcher failed during reload: {failures!r}"
            _until(
                lambda: not watch_health_path(removed).exists() and _watching(survivor),
                "the removed lane to retire while the survivor keeps watching",
            )

            (survivor / "app.py").write_text(
                "def original(): return 1\ndef survivor_after_removal(): return 3\n",
                encoding="utf-8",
            )
            git(survivor, "add", "app.py")
            git(survivor, "commit", "-q", "-m", "update surviving lane")
            _until(
                lambda: _has_shared_function(database, survivor, "survivor_after_removal"),
                "the survivor's committed symbol",
            )
            assert thread.is_alive()
            assert failures == []
        finally:
            resume_publication.set()
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []

    def test_shared_startup_repairs_missing_file_at_unchanged_head(self, tmp_path, monkeypatch):
        from code_review_graph.postprocessing import run_post_processing

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        repo = tmp_path / "repo"
        repo.mkdir()
        source = repo / "module.py"
        source.write_text("def indexed(): return 1\n")
        for args in (("init",), ("add", "module.py"), ("commit", "-m", "source")):
            subprocess.run(
                ["git", "-c", "user.name=CRG", "-c", "user.email=crg@example.org", *args],
                cwd=repo, check=True, capture_output=True,
            )
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])

        def start_and_stop():
            stop = threading.Event()
            watcher = threading.Thread(
                target=watch_set, args=(manifest, run_post_processing, stop),
            )
            watcher.start()
            try:
                assert watch_set_module.wait_ready(repo, 30)["head"]
            finally:
                stop.set()
                watcher.join(timeout=10)
            assert not watcher.is_alive()

        start_and_stop()
        with GraphStore(database, checkout=repo) as store:
            store.remove_file_permanently(str(source))
            store.commit()
        start_and_stop()
        with GraphStore(database, checkout=repo, read_only=True) as store:
            assert store.get_nodes_by_file(str(source))

    def test_file_in_a_new_directory_is_indexed(self, tmp_path):
        from code_review_graph.postprocessing import run_post_processing

        repo, data_dir = _repo(tmp_path, "repo")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir)])
        stop = threading.Event()
        watcher = threading.Thread(target=watch_set, args=(manifest, run_post_processing, stop))
        watcher.start()
        try:
            _until(
                lambda: (read_watch_health(repo) or {}).get("phase") == "watching",
                "watcher reports it is watching",
            )
            new_dir = repo / "new"
            new_dir.mkdir()
            (new_dir / "module.py").write_text("def added(): return 1\n")
            _until(lambda: _has_function(data_dir, "added"), "index after new directory event")
        finally:
            stop.set()
            watcher.join(timeout=10)
        assert not watcher.is_alive()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM unwinds the CLI")
    def test_shutdown_while_waiting_for_shared_writer(self, tmp_path, monkeypatch):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        existing = tmp_path / "existing"
        existing.mkdir()
        with GraphStore(database, checkout=existing):
            pass
        repo = tmp_path / "cold"
        repo.mkdir()
        manifest = tmp_path / "lock.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])
        entering = tmp_path / "entering-lock"
        child = """
import sys
from pathlib import Path
from code_review_graph.cli import main
from code_review_graph.locking import WriteLock

acquire = WriteLock.acquire
entering = Path(sys.argv[1])
def notify(lock, **options):
    entering.touch()
    return acquire(lock, **options)
WriteLock.acquire = notify
sys.argv = ['code-review-graph', 'watch', '--manifest', sys.argv[2]]
main()
"""
        writer = WriteLock(database)
        assert writer.acquire()
        try:
            argv = [sys.executable, "-c", child, str(entering), str(manifest)]
            with subprocess.Popen(argv) as cli:
                try:
                    _until(entering.is_file, "the CLI reaching the held write lock")
                    cli.terminate()
                    assert cli.wait(timeout=5) == 0
                    assert writer.holder_pid() == os.getpid()
                    with pytest.raises(UnbuiltCheckoutError):
                        GraphStore(database, checkout=repo, read_only=True)
                finally:
                    if cli.poll() is None:
                        cli.kill()
        finally:
            writer.release()

    def test_shutdown_cancels_cold_shared_build(self, tmp_path, monkeypatch):
        from code_review_graph.postprocessing import run_post_processing

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        existing = tmp_path / "existing"
        existing.mkdir()
        with GraphStore(database, checkout=existing):
            pass
        repo = tmp_path / "cold"
        repo.mkdir()
        for name in ("first", "second", "third"):
            (repo / f"{name}.py").write_text(f"def {name}(): return 1\n", encoding="utf-8")
        manifest = tmp_path / "cold.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])
        stop = threading.Event()
        entered = threading.Event()
        resume = threading.Event()
        own_stops = []
        parsed = []
        failures = []
        watch = watch_set_module.watch
        parse = incremental._parse_observation

        def own_stop(root, store, **kwargs):
            own_stops.append(kwargs["stop_event"])
            watch(root, store, **kwargs)

        def hold_first(parser, path, *args, **kwargs):
            parsed.append(path.name)
            if not entered.is_set():
                entered.set()
                assert resume.wait(10), "test never resumed the parser"
            return parse(parser, path, *args, **kwargs)

        def run():
            try:
                watch_set(manifest, on_files_updated=run_post_processing, stop_event=stop)
            except BaseException as exc:
                failures.append(exc)

        monkeypatch.setattr(watch_set_module, "watch", own_stop)
        monkeypatch.setattr(incremental, "_parse_observation", hold_first)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            assert entered.wait(10), "watch never entered the cold build"
            stop.set()
            assert own_stops[0].wait(10), "watch never received stop"
        finally:
            resume.set()
            stop.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert failures == []
        assert len(parsed) == 1
        with GraphStore(database, checkout=repo, read_only=True) as store:
            assert not store.has_nodes()
        assert not watch_health_path(repo).exists()

        stop.clear()
        restarted = threading.Thread(target=run, daemon=True)
        restarted.start()
        try:
            _until(lambda: _watching(repo), "the restarted checkout")
            with GraphStore(database, checkout=repo, read_only=True) as store:
                assert {node.name for node in store.get_all_nodes() if node.kind == "Function"} == {
                    "first", "second", "third",
                }
        finally:
            stop.set()
            restarted.join(timeout=10)
        assert not restarted.is_alive()
        assert failures == []

    def test_shutdown_keeps_the_first_manifest_failure(self, tmp_path, monkeypatch, caplog):
        repo, data_dir = _repo(tmp_path, "duplicate")
        other = tmp_path / "other"
        other.mkdir()
        (other / "graph.db").write_bytes((data_dir / "graph.db").read_bytes())
        manifest = tmp_path / "invalid.json"
        _write_manifest(manifest, [(repo, data_dir), (repo, other)])
        stop = watch_set_module.ConfigWatcher.stop

        def fail_after_stop(observer):
            stop(observer)
            raise RuntimeError("secondary observer shutdown failure")

        monkeypatch.setattr(watch_set_module.ConfigWatcher, "stop", fail_after_stop)
        with pytest.raises(ValueError, match="duplicate repository"):
            watch_set(manifest)
        assert "secondary observer shutdown failure" in caplog.text

    def test_one_process_watches_every_repo_and_follows_the_manifest(self, tmp_path, monkeypatch):
        first, first_data = _repo(tmp_path, "first")
        second, second_data = _repo(tmp_path, "second")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(first, first_data), (second, second_data)])
        stop = threading.Event()
        failures: list[BaseException] = []
        manifest_checks = []
        manifest_version = watch_set_module._manifest_version

        def count_check(path):
            manifest_checks.append(path)
            return manifest_version(path)

        monkeypatch.setattr(watch_set_module, "_manifest_version", count_check)

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop)
            except BaseException as failure:  # surfaced to the test thread
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(first) and _watching(second), "both watchers")
            pids = {read_watch_health(repo)["pid"] for repo in (first, second)}
            assert pids == {os.getpid()}

            (first / "added.py").write_text("def added_later():\n    return 2\n", encoding="utf-8")
            _until(lambda: _has_function(first_data, "added_later"), "the edit in first")
            assert not _has_function(second_data, "added_later")
            assert manifest_checks == [manifest]

            _write_manifest(manifest, [(first, first_data)])
            _until(lambda: not watch_health_path(second).exists(), "second to stop")
            assert _watching(first)

            _write_manifest(manifest, [(first, first_data), (second, second_data)])
            _until(lambda: _watching(second), "second to start again")
            assert read_watch_health(second)["pid"] == os.getpid()
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []
        assert not watch_health_path(first).exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="an open file cannot be deleted")
    @pytest.mark.usefixtures("quick_retries")
    def test_a_graph_deleted_while_it_is_watched_is_noticed(self, tmp_path):
        """SQLite goes on in the deleted file: the edits would be lost in silence."""
        lost, lost_data = _repo(tmp_path, "lost")
        other, other_data = _repo(tmp_path, "other")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(lost, lost_data), (other, other_data)])
        with _running(manifest) as failures:
            _until(lambda: _watching(lost) and _watching(other), "both watchers")
            for graph in lost_data.glob("graph.db*"):
                graph.unlink(missing_ok=True)  # SQLite removes its own files too
            _until(lambda: _failure_reported(lost), "the deleted graph")

            staged = tmp_path / "staged"
            staged.mkdir()
            with GraphStore(staged / "graph.db") as store:
                full_build(lost, store)
            (staged / "graph.db").rename(lost_data / "graph.db")
            _until(lambda: _watching(lost), "the graph that is back")
            (lost / "added.py").write_text("def added_later():\n    return 2\n", encoding="utf-8")
            _until(lambda: _has_function(lost_data, "added_later"), "the edit in the new graph")
            assert _watching(other)
        assert failures == []

    def test_a_refused_manifest_leaves_the_watch_set_as_it_was(
        self, tmp_path, caplog, quick_retries
    ):
        """A repository named by a link that is gone must not stop the others."""
        first, first_data = _repo(tmp_path, "first")
        second, second_data = _repo(tmp_path, "second")
        third, third_data = _repo(tmp_path, "third")
        link = tmp_path / "link"
        link.symlink_to(second)
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(first, first_data), (link, second_data)])
        with _running(manifest) as failures:
            _until(lambda: _watching(first) and _watching(second), "both watchers")
            link.unlink()
            _write_manifest(
                manifest, [(link, second_data), (first, first_data), (third, third_data)]
            )
            _until(lambda: "Manifest refused" in caplog.text, "the refusal")
            (first / "added.py").write_text("def added_later():\n    return 2\n", encoding="utf-8")
            _until(lambda: _has_function(first_data, "added_later"), "the edit in first")

            link.symlink_to(second)  # and nobody writes the manifest again
            _until(lambda: _watching(third), "the refused manifest to be read again")
            assert _watching(first) and _watching(second)
        assert failures == []
        assert caplog.text.count("Manifest refused") == 1

    def test_a_deleted_manifest_leaves_the_watch_set_as_it_was(
        self, tmp_path, caplog, quick_retries
    ):
        first, first_data = _repo(tmp_path, "first")
        second, second_data = _repo(tmp_path, "second")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(first, first_data)])
        with _running(manifest) as failures:
            _until(lambda: _watching(first), "the watcher")
            manifest.unlink()
            _until(lambda: "Manifest refused" in caplog.text, "the refusal")
            (first / "added.py").write_text("def added_later():\n    return 2\n", encoding="utf-8")
            _until(lambda: _has_function(first_data, "added_later"), "the edit in first")

            _write_manifest(manifest, [(first, first_data), (second, second_data)])
            _until(lambda: _watching(second), "the manifest that is back")
            assert _watching(first)
        assert failures == []
        assert caplog.text.count("Manifest refused") == 1

    @pytest.mark.parametrize("readmit", [False, True])
    def test_removed_checkout_open_does_not_block_manifest_reload(
        self, tmp_path, monkeypatch, readmit,
    ):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        first, blocked, added = (tmp_path / name for name in ("first", "blocked", "added"))
        for repo in (first, blocked, added):
            repo.mkdir()
        manifest = tmp_path / "watch.json"
        def entries(*repos):
            return [(repo, tmp_path / "unused") for repo in repos]

        _write_manifest(manifest, entries(first))
        entered = threading.Event()
        release = threading.Event()
        first_watching = threading.Event()
        added_started = threading.Event()
        blocked_watched = threading.Event()
        closed = []
        opens = []
        failures = []
        stop = threading.Event()

        class Store:
            def __init__(self, path, *, checkout, view_seed, watch_cache):
                assert watch_cache and not view_seed
                assert not WriteLock(path).acquire()
                self.checkout = checkout
                opens.append(checkout)
                if checkout == blocked and opens.count(blocked) == 1:
                    entered.set()
                    assert release.wait(10)
                elif checkout == blocked:
                    assert blocked in closed

            def close(self):
                closed.append(self.checkout)

        def fake_watch(repo, store, *, stop_event, startup_lock, **kwargs):
            assert startup_lock.acquire(timeout=10)
            startup_lock.release()
            if repo == first:
                first_watching.set()
            elif repo == blocked:
                blocked_watched.set()
                added_started.set()
            else:
                assert blocked in closed
                added_started.set()
            stop_event.wait(10)

        monkeypatch.setattr(watch_set_module, "GraphStore", Store)
        monkeypatch.setattr(watch_set_module, "watch", fake_watch)

        def run():
            try:
                watch_set(manifest, stop_event=stop)
            except BaseException as exc:
                failures.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert first_watching.wait(10)
            _write_manifest(manifest, entries(first, blocked))
            assert entered.wait(10)
            # Removing B is processed while its indivisible open is still running.
            _write_manifest(manifest, entries(first, added))
            _until(lambda: any(t.name == "crg-watch:added" for t in threading.enumerate()),
                   "new checkout admitted while old open is blocked")
            if readmit:
                _write_manifest(manifest, entries(first, blocked))
                _until(lambda: not any(t.name == "crg-watch:added" for t in threading.enumerate()),
                       "replacement retired before B is readmitted")
                assert opens.count(blocked) == 1
            assert not added_started.is_set()
            release.set()
            assert added_started.wait(10)
            assert blocked_watched.is_set() == readmit
        finally:
            release.set()
            stop.set()
            thread.join(timeout=10)
        assert not thread.is_alive()
        assert failures == []

    def test_shared_manifest_routes_edits_to_the_selected_checkout(self, tmp_path, monkeypatch):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        entries = [(tmp_path / name, tmp_path / "unused") for name in ("left", "right")]
        for repo, _ in entries:
            repo.mkdir()
            (repo / "app.py").write_text("def initial(): return 1\n", encoding="utf-8")
            cli_main_argv(["build", "--repo", str(repo)])
            with GraphStore(database, checkout=repo) as store:
                store.set_metadata("schema_version", "15")
        manifest = tmp_path / "shared.json"
        _write_manifest(manifest, entries)
        stop = threading.Event()
        failures: list[BaseException] = []
        opened: list[Path] = []
        watch = watch_set_module.watch

        def open_store(
            path: Path, *, checkout: Path, view_seed: bool, watch_cache: bool,
        ) -> GraphStore:
            assert not WriteLock(path).acquire(), "shared migration escaped the writer lock"
            assert watch_cache
            store = GraphStore(
                path, checkout=checkout, view_seed=view_seed, watch_cache=watch_cache,
            )
            assert store.get_metadata("schema_version") == "16"
            opened.append(checkout)
            return store

        def watch_after_migration(repo, store, **kwargs):
            assert repo in opened
            watch(repo, store, **kwargs)

        monkeypatch.setattr(watch_set_module, "GraphStore", open_store)
        monkeypatch.setattr(watch_set_module, "watch", watch_after_migration)

        def run() -> None:
            from code_review_graph.postprocessing import run_post_processing

            try:
                watch_set(manifest, stop_event=stop, on_files_updated=run_post_processing)
            except BaseException as failure:
                failures.append(failure)

        def names(repo: Path) -> set[str]:
            with GraphStore(database, checkout=repo, read_only=True) as store:
                return {node.name for node in store.get_all_nodes() if node.kind == "Function"}

        left, right = (repo for repo, _ in entries)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(left) and _watching(right), "shared manifest watchers")
            (left / "app.py").write_text("def changed_on_left(): return 2\n", encoding="utf-8")
            _until(lambda: names(left) == {"changed_on_left"}, "left checkout edit")
            assert names(right) == {"initial"}
            assert list(tmp_path.rglob("*.db")) == [database]
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []

    def test_ref_change_during_publication_keeps_watcher_alive(self, tmp_path, monkeypatch):
        from code_review_graph.postprocessing import run_post_processing

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        repo = tmp_path / "repo"
        repo.mkdir()
        source = repo / "app.py"
        source.write_text("def initial(): return 1\n", encoding="utf-8")

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.name=CRG", "-c", "user.email=crg@example.org", *args],
                cwd=repo, check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init")
        git("add", "app.py")
        git("commit", "-m", "initial")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])
        stop = threading.Event()
        advanced = threading.Event()
        advanced_again = threading.Event()
        failures: list[BaseException] = []

        def postprocess(store, **kwargs):
            if kwargs.get("communities") is False and not advanced.is_set():
                git("add", "app.py")
                git("commit", "-m", "advance during publication")
                advanced.set()
            elif advanced.is_set() and not kwargs and not advanced_again.is_set():
                source.write_text("def changed_again(): return 3\n", encoding="utf-8")
                git("add", "app.py")
                git("commit", "-m", "advance during warm reconciliation")
                advanced_again.set()
            return run_post_processing(store, **kwargs)

        def run():
            try:
                watch_set(manifest, stop_event=stop, on_files_updated=postprocess)
            except BaseException as error:
                failures.append(error)

        def has_current_graph():
            if not advanced_again.is_set():
                return False
            with GraphStore(database, checkout=repo, read_only=True) as store:
                return (
                    store.get_metadata("git_head_sha") == git("rev-parse", "HEAD")
                    and "changed_again" in {node.name for node in store.get_all_nodes()}
                )

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(repo), "initial watcher readiness")
            source.write_text("def changed(): return 2\n", encoding="utf-8")
            _until(lambda: failures or has_current_graph(), "graph at the new HEAD")
            assert not failures
            assert thread.is_alive()
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert not failures

    def test_added_repository_starts_ahead_of_the_cold_queue(self, tmp_path, monkeypatch):
        """A lane admitted during a cold start waits for one startup, not the queue."""
        cold = [_repo(tmp_path, f"cold{index}") for index in range(6)]
        lane = _repo(tmp_path, "lane")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, cold)
        stop = threading.Event()
        failures: list[BaseException] = []
        started: list[Path] = []
        first_started = threading.Event()
        release_first = threading.Event()
        reconcile = incremental.incremental_update

        def startup_reconciliation(repo_root, store, **kwargs):
            started.append(Path(repo_root))
            if len(started) == 1:
                first_started.set()
                release_first.wait(_DEADLINE_SECONDS)
            return reconcile(repo_root, store, **kwargs)

        monkeypatch.setattr(incremental, "incremental_update", startup_reconciliation)

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop)
            except BaseException as failure:  # surfaced to the test thread
                failures.append(failure)

        def queued(repo: Path) -> bool:
            return (read_watch_health(repo) or {}).get("phase") == "queued"

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert first_started.wait(_DEADLINE_SECONDS)
            holder = started[0]
            waiting = [repo for repo, _ in cold if repo != holder]
            _until(lambda: all(queued(repo) for repo in waiting), "the cold queue")
            _write_manifest(manifest, [*cold, lane])
            _until(lambda: queued(lane[0]), "the added lane to queue")
            release_first.set()
            _until(lambda: _watching(lane[0]), "the added lane")
            _until(lambda: all(_watching(repo) for repo, _ in cold), "the cold queue")
        finally:
            release_first.set()
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []
        assert started == [holder, lane[0], *waiting]
        assert waiting == [repo for repo, _ in cold[1:]]

    def test_added_lane_preempts_a_running_shared_cold_start(self, tmp_path, monkeypatch):
        """A new lane does not wait for another checkout's cold build to finish."""
        from code_review_graph.tools import build as build_module

        monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))

        def git_repo(name: str) -> Path:
            repo = tmp_path / name
            repo.mkdir()
            (repo / "app.py").write_text(f"def {name}():\n    return 1\n", encoding="utf-8")
            for args in (("init", "-q"), ("add", "app.py"), ("commit", "-qm", "init")):
                subprocess.run(
                    ["git", "-c", "user.name=CRG", "-c", "user.email=crg@example.org", *args],
                    cwd=repo, check=True, capture_output=True,
                )
            return repo

        cold, lane = git_repo("cold"), git_repo("lane")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(cold, tmp_path / "unused")])
        started: list[Path] = []
        first_started = threading.Event()
        release_cold = threading.Event()
        real_full_build = build_module.full_build

        def slow_cold_build(repo_root, store, **kwargs):
            started.append(Path(repo_root))
            if Path(repo_root) == cold and not release_cold.is_set():
                first_started.set()
                # A long build that, like the real one, honours cancellation.
                while not release_cold.is_set():
                    incremental._check_watch_cancelled()
                    time.sleep(0.05)
            return real_full_build(repo_root, store, **kwargs)

        monkeypatch.setattr(build_module, "full_build", slow_cold_build)
        stop = threading.Event()
        failures: list[BaseException] = []

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop)
            except BaseException as failure:  # surfaced to the test thread
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert first_started.wait(_DEADLINE_SECONDS)
            _write_manifest(manifest, [(cold, tmp_path / "unused"), (lane, tmp_path / "unused")])
            _until(lambda: _watching(lane), "the lane while the cold build is still held")
            assert not release_cold.is_set()
            release_cold.set()
            _until(lambda: _watching(cold), "the preempted checkout to start again")
        finally:
            release_cold.set()
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []
        assert started == [cold, lane, cold]

    def test_batches_defer_while_a_startup_waits_for_the_writer(self, tmp_path):
        """A waiting admission is not starved by another checkout's edit stream."""
        repo, data_dir = _repo(tmp_path, "busy")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir)])
        stop = threading.Event()
        thread = threading.Thread(target=watch_set, args=(manifest, None, stop), daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(repo), "the busy checkout")
            with incremental._ADMISSIONS:
                (repo / "app.py").write_text("def deferred():\n    return 2\n", encoding="utf-8")
                time.sleep(4 * incremental._DEBOUNCE_SECONDS + 1)
                assert not _has_function(data_dir, "deferred")
            _until(lambda: _has_function(data_dir, "deferred"), "the deferred batch")
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()

    def test_checkout_moving_during_seed_keeps_watching(self, tmp_path, monkeypatch):
        from code_review_graph.postprocessing import run_post_processing
        from code_review_graph.tools import build as build_module

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        primary = tmp_path / "primary"
        primary.mkdir()
        (primary / "app.py").write_text("def initial(): return 1\n", encoding="utf-8")
        for args in (
            ("init", "-q", "-b", "main"),
            ("-c", "user.name=t", "-c", "user.email=t@t", "add", "app.py"),
            ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"),
            ("worktree", "add", "-q", str(tmp_path / "lane")),
        ):
            subprocess.run(["git", *args], cwd=primary, check=True)
        lane = tmp_path / "lane"
        cli_main_argv(["build", "--repo", str(primary)])
        seed = build_module.seed_checkout
        seeded: list[Path] = []

        def move_checkout(store, **kwargs):
            result = seed(store, **kwargs)
            if result is not None and not seeded:
                seeded.append(store.checkout)
                (lane / "moved.py").write_text("def moved(): return 2\n", encoding="utf-8")
            return result

        monkeypatch.setattr(build_module, "seed_checkout", move_checkout)
        manifest = tmp_path / "seed.json"
        _write_manifest(manifest, [(lane, tmp_path / "unused")])
        stop = threading.Event()
        failures: list[BaseException] = []

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop, on_files_updated=run_post_processing)
            except BaseException as failure:
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(lane) or bool(failures), "the seeded lane")
            assert failures == []
            assert seeded == [lane.resolve()]
            with GraphStore(database, checkout=lane, read_only=True) as store:
                names = {node.name for node in store.get_all_nodes() if node.kind == "Function"}
            assert names == {"initial", "moved"}
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []

    def test_unbuilt_graph_is_refused_before_watching(self, tmp_path):
        repo = tmp_path / "unbuilt"
        repo.mkdir()
        empty = tmp_path / "unbuilt-graph"
        empty.mkdir()
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, empty)])

        with pytest.raises(RuntimeError, match="build it before watching"):
            watch_set(manifest, stop_event=threading.Event())
        assert not watch_health_path(repo).exists()

    def test_duplicate_repository_is_refused(self, tmp_path):
        repo, data_dir = _repo(tmp_path, "dup")
        other = tmp_path / "other-graph"
        other.mkdir()
        (other / "graph.db").write_bytes((data_dir / "graph.db").read_bytes())
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir), (repo, other)])

        with pytest.raises(ValueError, match="duplicate repository"):
            load_manifest(manifest)


class TestWatchManifestCli:
    def test_manifest_rejects_repo_and_data_dir(self, tmp_path, capsys):
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [])
        with pytest.raises(SystemExit) as exited:
            cli_main_argv(["watch", "--manifest", str(manifest), "--repo", str(tmp_path)])
        assert exited.value.code == 2
        assert "drop --repo and --data-dir" in capsys.readouterr().err

    def test_failing_watcher_exits_one(self, tmp_path, capsys):
        repo, data_dir = _repo(tmp_path, "broken")
        # A graph whose file is not a database fails when the watcher opens it.
        (data_dir / "graph.db").write_bytes(b"not a sqlite database")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir)])
        with pytest.raises(SystemExit) as exited:
            cli_main_argv(["watch", "--manifest", str(manifest)])
        assert exited.value.code == 1
        errors = capsys.readouterr().err
        assert f"watch for {repo} failed" in errors
        assert "file is not a database" in errors


class TestQueuedWatcherLiveness:
    def test_queued_checkout_cancels_without_scheduling(self, tmp_path, monkeypatch):
        """An initial build holds the only slot before observer registration."""
        from watchdog.observers import Observer

        from code_review_graph.incremental import watch

        repo, data_dir = _repo(tmp_path, "queued")
        startup_lock = threading.Lock()
        stopping = threading.Event()
        observer = Observer()
        monkeypatch.setattr("watchdog.observers.Observer", lambda: observer)
        failures: list[BaseException] = []

        def run() -> None:
            with GraphStore(data_dir / "graph.db") as store:
                try:
                    watch(repo, store, stop_event=stopping, startup_lock=startup_lock)
                except BaseException as failure:  # surfaced to the test thread
                    failures.append(failure)

        startup_lock.acquire()
        thread = threading.Thread(target=run, daemon=True)
        try:
            thread.start()
            _until(
                lambda: (read_watch_health(repo) or {}).get("phase") == "queued",
                "the watcher to queue",
            )
            assert not observer.emitters
            assert not observer.is_alive()
            stopping.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        finally:
            startup_lock.release()
        assert not thread.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], KeyboardInterrupt)


def test_a_checkout_deleted_before_it_is_watched_leaves_the_others(tmp_path, monkeypatch):
    gone, gone_data = _repo(tmp_path, "gone")
    stays, stays_data = _repo(tmp_path, "stays")
    manifest = tmp_path / "watch.json"
    _write_manifest(manifest, [(gone, gone_data), (stays, stays_data)])
    create = incremental._create_watch_handler

    def delete_after(root, *args, **kwargs):
        handler = create(root, *args, **kwargs)
        if root == gone.resolve():
            shutil.rmtree(gone)
        return handler

    monkeypatch.setattr(incremental, "_create_watch_handler", delete_after)
    with _running(manifest) as failures:
        _until(
            lambda: not gone.exists() and not watch_health_path(gone).exists(),
            "the deleted checkout to retire",
        )
        _until(lambda: _watching(stays), "the other checkout")
        (stays / "late.py").write_text("def late(): return 1\n")
        _until(lambda: _has_function(stays_data, "late"), "an edit in the other checkout")
    assert not failures


@pytest.mark.parametrize("shared", [False, True])
def test_a_checkout_deleted_once_registered_retires_and_stays_deleted(
    tmp_path, monkeypatch, caplog, quick_retries, shared,
):
    """It retires once, whether its graph went with it or is in the shared database.

    The startup still needs the write lock beside its graph. For a graph inside the
    checkout, taking that lock must not create the folder again.
    """
    if shared:
        monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    gone, stays = tmp_path / "gone", tmp_path / "stays"
    for repo in (gone, stays):
        repo.mkdir()
        (repo / "app.py").write_text("def first(): return 1\n", encoding="utf-8")
        cli_main_argv(["build", "--repo", str(repo)])
    manifest = tmp_path / "watch.json"
    _write_manifest(manifest, [(repo, repo / ".code-review-graph") for repo in (gone, stays)])
    register = watch_registry.register

    def delete_after(owner, *args):
        register(owner, *args)
        if owner == str(gone.resolve()):
            shutil.rmtree(gone)

    monkeypatch.setattr(watch_registry, "register", delete_after)
    with caplog.at_level("INFO"), _running(manifest) as failures:
        _until(lambda: failures or f"removed repository {gone}" in caplog.text, "its retirement")
        _until(lambda: failures or _watching(stays), "the other checkout")
        time.sleep(2)  # twenty checks of the watched set, each a chance to start it again
        assert failures == []
    assert caplog.text.count(f"removed repository {gone}") == 1
    assert not gone.exists()


def test_a_checkout_made_again_while_its_watcher_waits_is_watched(tmp_path, monkeypatch):
    repo, data = _repo(tmp_path, "repo")
    other, other_data = _repo(tmp_path, "other")
    manifest = tmp_path / "watch.json"
    _write_manifest(manifest, [(repo, data), (other, other_data)])
    watch = watch_set_module.watch
    waiting, made_again = threading.Event(), threading.Event()

    def put_back_once(root, store, *, startup_lock, **kwargs):
        if root == repo.resolve() and not waiting.is_set():
            assert startup_lock.acquire(timeout=10)
            startup_lock.release()
            waiting.set()
            assert made_again.wait(_DEADLINE_SECONDS)
            raise incremental._WatchPublicationSupersededError("back to the queue")
        watch(root, store, startup_lock=startup_lock, **kwargs)

    monkeypatch.setattr(watch_set_module, "watch", put_back_once)
    with _running(manifest) as failures:
        try:
            assert waiting.wait(_DEADLINE_SECONDS)
            _until(lambda: _watching(other), "the other checkout")
            shutil.rmtree(repo)
            repo.mkdir()
        finally:
            made_again.set()
        _until(lambda: _watching(repo), "the next attempt")
        (repo / "late.py").write_text("def late(): return 1\n")
        _until(lambda: _has_function(data, "late"), "an edit in the new checkout")
    assert not failures


def test_startup_queue_preemption_and_fairness_across_generations():
    queue = watch_set_module._StartupQueue(preempt=True)
    first = queue.ticket(0)
    assert first.acquire(blocking=False)
    waiting = queue.ticket(0)
    second = queue.ticket(1, admission=True)
    assert first.cancel.is_set()
    first.release()
    first.withdraw()
    retry = queue.ticket(first.generation, protected=True)
    assert second.acquire(blocking=False)
    third = queue.ticket(2, admission=True)
    assert not second.cancel.is_set()
    second.release()
    second.withdraw()
    assert waiting.acquire(blocking=False)
    fourth = queue.ticket(3, admission=True)
    assert not waiting.cancel.is_set()
    waiting.release()
    waiting.withdraw()
    assert fourth.acquire(blocking=False)
    fourth.release()
    fourth.withdraw()
    assert retry.acquire(blocking=False)
    fifth = queue.ticket(4, admission=True)
    assert not retry.cancel.is_set()
    retry.release()
    retry.withdraw()
    assert fifth.acquire(blocking=False)
    fifth.release()
    fifth.withdraw()
    assert third.acquire(blocking=False)
    third.release()
    third.withdraw()


def test_startup_opening_preserves_refresh_ticket_and_turn():
    queue = watch_set_module._StartupQueue(preempt=True)
    old = queue.ticket(0)
    assert old.acquire(blocking=False)
    waiting = queue.ticket(0)
    lane = queue.ticket(1, admission=True)
    assert old.cancel.is_set()
    old.release()
    assert queue._acquire(lane.key, 0, lane.cancel, lane.protected, opening=True)
    queue._release(requeue=lane.key)
    assert not waiting.acquire(blocking=False)
    assert lane.acquire(blocking=False)
    lane.release()
    assert waiting.acquire(blocking=False)
    waiting.release()


def test_startup_retry_does_not_preempt_but_new_admission_does():
    queue = watch_set_module._StartupQueue(preempt=True)
    holder = queue.ticket(0, admission=True)
    assert holder.acquire(blocking=False)
    retry = queue.ticket(1)
    assert not holder.cancel.is_set()
    assert not queue._preemption_debt
    admission = queue.ticket(2, admission=True)
    assert holder.cancel.is_set()
    holder.release()
    assert admission.acquire(blocking=False)
    admission.release()
    assert retry.acquire(blocking=False)
    retry.release()
