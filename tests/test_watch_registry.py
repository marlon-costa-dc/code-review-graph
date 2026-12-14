"""The shared watcher: one thread for every root, routed by longest prefix."""

from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path

from code_review_graph import watch_registry


def _collector() -> tuple[queue.Queue, object]:
    events: queue.Queue = queue.Queue()
    return events, events.put


def _wait_for(events: queue.Queue, suffix: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            event = events.get(timeout=remaining)
        except queue.Empty:
            return None
        if str(event.src_path).endswith(suffix):
            return event
    return None


def test_changes_reach_the_owner_of_the_longest_prefix(tmp_path: Path) -> None:
    outer, inner = tmp_path / "repo", tmp_path / "repo" / "vendored"
    inner.mkdir(parents=True)
    outer_events, outer_dispatch = _collector()
    inner_events, inner_dispatch = _collector()
    watch_registry.register("outer", outer_dispatch, [str(outer)])
    watch_registry.register("inner", inner_dispatch, [str(inner)])
    try:
        time.sleep(0.3)
        (inner / "a.py").write_text("x = 1\n")
        (outer / "b.py").write_text("y = 1\n")
        assert _wait_for(inner_events, "a.py") is not None
        assert _wait_for(outer_events, "b.py") is not None
        assert _wait_for(outer_events, "a.py", timeout=0.5) is None
    finally:
        watch_registry.unregister("inner")
        watch_registry.unregister("outer")


def test_many_roots_share_one_thread_and_none_outlives_the_last(tmp_path: Path) -> None:
    baseline = threading.active_count()
    roots = []
    for index in range(20):
        root = tmp_path / f"r{index}"
        root.mkdir()
        roots.append(root)
        watch_registry.register(f"r{index}", lambda event: None, [str(root)])
    try:
        assert watch_registry.alive()
        assert threading.active_count() - baseline <= 2
    finally:
        for index in range(20):
            watch_registry.unregister(f"r{index}")
    assert not watch_registry.alive()
    assert threading.active_count() == baseline


def test_deleted_directory_reaches_the_owner(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    events, dispatch = _collector()
    watch_registry.register("repo", dispatch, [str(root)])
    try:
        time.sleep(0.3)
        (root / "pkg").rmdir()
        event = _wait_for(events, "pkg")
        assert event is not None and event.event_type == "deleted"
    finally:
        watch_registry.unregister("repo")


def test_an_unreadable_directory_does_not_stop_the_shared_watcher(tmp_path: Path) -> None:
    import os

    import pytest

    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    root = tmp_path / "repo"
    sealed = root / "data" / "postgres"
    sealed.mkdir(parents=True)
    sealed.chmod(0)
    events, dispatch = _collector()
    watch_registry.register("sealed", dispatch, [str(root)])
    try:
        time.sleep(0.3)
        (root / "a.py").write_text("x = 1\n")
        assert _wait_for(events, "a.py") is not None
        assert watch_registry.alive()
    finally:
        watch_registry.unregister("sealed")
        sealed.chmod(0o700)


def test_alive_never_reports_the_gap_of_a_root_set_change(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    watch_registry.register("first", lambda event: None, [str(first)])
    dead: list[bool] = []
    done = threading.Event()

    def observe() -> None:
        while not done.is_set():
            if not watch_registry.alive():
                dead.append(True)

    observer = threading.Thread(target=observe)
    observer.start()
    try:
        for index in range(10):
            watch_registry.register(f"churn{index}", lambda event: None, [str(second)])
            watch_registry.unregister(f"churn{index}")
    finally:
        done.set()
        observer.join()
        watch_registry.unregister("first")
    assert not dead


def test_manifest_dispatchers_share_one_native_registration(tmp_path: Path) -> None:
    roots = [tmp_path / str(index) for index in range(3)]
    for root in roots:
        root.mkdir()
    events, dispatch = _collector()
    watch_registry.set_manifest_roots(map(str, roots))
    try:
        native = watch_registry._thread
        for root in roots:
            watch_registry.register(str(root), dispatch, [str(root)])
            assert watch_registry._thread is native
        time.sleep(0.3)
        watch_registry.unregister(str(roots[0]))
        assert watch_registry._thread is native
        (roots[1] / "live.py").touch()
        assert _wait_for(events, "live.py") is not None
    finally:
        for root in roots:
            watch_registry.unregister(str(root))
        watch_registry.set_manifest_roots(())
    assert not watch_registry.alive()


def test_directory_registration_prunes_venvs_and_follows_new_subtrees(tmp_path: Path) -> None:
    if sys.platform != "linux" or sys.version_info < (3, 11):
        return
    ignored = tmp_path / ".venv" / "lib" / "site-packages"
    ignored.mkdir(parents=True)
    nested = tmp_path / "src"
    nested.mkdir()
    events, dispatch = _collector()
    watch_registry.register("source", dispatch, [str(tmp_path)])
    try:
        watcher = watch_registry._stop
        assert isinstance(watcher, watch_registry._DirectoryWatches)
        assert set(watcher.watches) == {str(tmp_path), str(nested)}
        child = nested / "new"
        child.mkdir()
        assert _wait_for(events, "src/new") is not None
        source = child / "change.py"
        source.write_text("x = 1")
        assert _wait_for(events, "new/change.py") is not None
        child.rename(nested / "renamed")
        assert _wait_for(events, "src/renamed") is not None
        moved = nested / "renamed" / "change.py"
        moved.unlink()
        assert _wait_for(events, "renamed/change.py") is not None
    finally:
        watch_registry.unregister("source")
