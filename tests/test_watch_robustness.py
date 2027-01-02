"""Watch-mode robustness: ignore-aware scheduling and observer liveness.

Covers issue #811, where one recursive watch on the repository root made the
OS register a watch inside every ignored tree.  A build tool churning through
``target/`` then killed a watchdog thread, the process stayed up, and the graph
silently stopped updating while ``crg-daemon status`` still said "alive".

Every test here is deterministic: observers are fakes, and a "dead" watchdog
thread is a real thread that has been joined, never a crash we tried to
provoke through the filesystem.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph.daemon import (
    DaemonConfig,
    WatchRepo,
    read_watch_health,
    watch_health_path,
    watcher_status,
)
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    _WatchSupervisor,
    clear_nested_ignore_cache,
    incremental_update,
    watch,
)
from code_review_graph.parser import NodeInfo


@pytest.fixture(autouse=True)
def _fresh_nested_ignore_cache():
    """Nested build-output patterns are cached per repo; tests build repos."""
    clear_nested_ignore_cache()
    yield
    clear_nested_ignore_cache()


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeWatch:
    """Stand-in for watchdog's ObservedWatch."""

    def __init__(self, path: str, recursive: bool) -> None:
        self.path = path
        self.is_recursive = recursive


class FakeEmitter:
    """Stand-in for a watchdog emitter that owns a backend reader thread.

    inotify keeps its buffer thread exactly like this, and that buffer thread
    is the one that dies in #811 — the emitter itself stays alive.
    """

    def __init__(self, reader: threading.Thread | None = None, root: str | None = None) -> None:
        self._inotify = reader
        self.watch = FakeWatch(root, True) if root is not None else None


class FakeObserver:
    """Records what would have been handed to the OS."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[str, bool]] = []
        self.unscheduled: list[str] = []
        self.emitters: list[object] = []
        self.handler = None
        self.started = False
        self.stopped = False

    def schedule(self, handler, path, *, recursive=False, event_filter=None):
        self.handler = handler
        self.scheduled.append((path, recursive))
        return FakeWatch(path, recursive)

    def unschedule(self, watch_handle) -> None:
        self.unscheduled.append(watch_handle.path)
        # watchdog drops the emitter (and its threads) with the watch; the
        # liveness check depends on that, so the double must do it too.
        self.emitters = [
            emitter
            for emitter in self.emitters
            if getattr(getattr(emitter, "watch", None), "path", None) != watch_handle.path
        ]

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def join(self, timeout=None) -> None:
        return None


def _registry_double(observer: FakeObserver) -> dict[str, object]:
    """The registry functions, routed through *observer* instead of the OS.

    ``register`` starts the observer and hands it the watched handler, so a
    test injects events with ``observer.handler.process([...])``; ``alive``
    reports the observer's reader threads, so a joined reader is a dead watcher.
    """

    def register(owner, dispatch, roots):
        observer.handler = dispatch.__self__
        observer.scheduled = [(root, True) for root in roots]
        observer.start()

    def unregister(owner):
        observer.stop()
        observer.join()

    def alive(owner):
        readers = [getattr(emitter, "_inotify", None) for emitter in observer.emitters]
        return observer.started and all(r is None or r.is_alive() for r in readers)

    return {"register": register, "unregister": unregister, "alive": alive}


@contextmanager
def fake_registry(observer: FakeObserver):
    """Patch the registry with :func:`_registry_double` for a block."""
    double = _registry_double(observer)
    with (
        patch("code_review_graph.watch_registry.register", double["register"]),
        patch("code_review_graph.watch_registry.unregister", double["unregister"]),
        patch("code_review_graph.watch_registry.alive", double["alive"]),
    ):
        yield observer


def install_fake_registry(monkeypatch, observer: FakeObserver) -> None:
    """Patch the registry with :func:`_registry_double` for a whole test."""
    from code_review_graph import watch_registry

    for name, function in _registry_double(observer).items():
        monkeypatch.setattr(watch_registry, name, function)


def _live_thread() -> tuple[threading.Thread, threading.Event]:
    """A thread that stays alive until its event is set."""
    gate = threading.Event()
    thread = threading.Thread(target=gate.wait, name="fake-inotify-buffer", daemon=True)
    thread.start()
    return thread, gate



class _TickDriver:
    """``stop_event`` for ``watch()`` that runs one scripted action per tick.

    The loop waits on its stop event once per tick, so each ``wait`` is one
    tick.  After the script is exhausted the loop is stopped with a
    KeyboardInterrupt, which is how a real ``Ctrl+C`` leaves it.

    Only the watch loop calls this.  Patching ``time.sleep`` instead also
    caught the sleeps inside ``subprocess.run(timeout=...)``, so on a busy
    machine a git call could run a tick early or raise the interrupt itself.
    """

    def __init__(self, *actions):
        self._actions = actions
        self._tick = 0

    def wait(self, _timeout=None):
        index = self._tick
        self._tick += 1
        if index >= len(self._actions):
            raise KeyboardInterrupt
        self._actions[index]()
        return False


class TestWatchLoop:
    def _watch_with(self, tmp_path, store, observer, ticks, health_interval=0.0, **kwargs):
        with (
            fake_registry(observer),
            patch(
                "code_review_graph.incremental._WATCH_HEALTH_INTERVAL",
                health_interval,
            ),
        ):
            watch(tmp_path, store, stop_event=ticks, **kwargs)

    def test_dead_observer_exits_loudly_instead_of_stalling(self, tmp_path, caplog):
        """The whole point of #811: never keep running with a dead watcher."""
        (tmp_path / "src").mkdir()
        thread, gate = _live_thread()
        observer = FakeObserver()
        observer.emitters = [FakeEmitter(thread)]
        store = GraphStore(tmp_path / "graph.db")

        def kill_the_reader():
            gate.set()
            thread.join(timeout=5)

        try:
            with caplog.at_level(logging.ERROR):
                with pytest.raises(RuntimeError, match="the file watcher stopped"):
                    self._watch_with(
                        tmp_path,
                        store,
                        observer,
                        _TickDriver(lambda: None, kill_the_reader),
                    )
        finally:
            store.close()

        assert "crg-watchfiles stopped" in caplog.text
        assert str(tmp_path) in caplog.text
        assert observer.stopped is True

        health = read_watch_health(tmp_path)
        assert health is not None
        assert health["observer_alive"] is False
        assert health["stalled"] is True
        assert health["dead_threads"] == ["crg-watchfiles"]

    def test_reader_dying_before_first_tick_stalls_watch_health(self, tmp_path):
        thread, gate = _live_thread()
        observer = FakeObserver()
        observer.emitters = [FakeEmitter(thread)]

        def die_before_first_tick():
            gate.set()
            thread.join(timeout=5)

        with GraphStore(tmp_path / "graph.db") as store:
            with pytest.raises(RuntimeError, match="the file watcher stopped"):
                self._watch_with(
                    tmp_path, store, observer, _TickDriver(die_before_first_tick),
                )

        health = read_watch_health(tmp_path)
        assert health is not None
        assert health["observer_alive"] is False
        assert health["stalled"] is True
        assert health["dead_threads"] == ["crg-watchfiles"]
        assert observer.stopped is True

    def test_reader_that_died_during_startup_is_never_reported_as_watching(
        self, tmp_path, monkeypatch,
    ):
        """``watch --wait-ready`` would take that report for a ready watcher."""
        thread, gate = _live_thread()
        gate.set()
        thread.join(timeout=5)
        observer = FakeObserver()
        observer.emitters = [FakeEmitter(thread)]
        reports = []
        monkeypatch.setattr(
            _WatchSupervisor, "report_health", lambda self, **health: reports.append(health),
        )

        with GraphStore(tmp_path / "graph.db") as store:
            with pytest.raises(RuntimeError, match="the file watcher stopped"):
                self._watch_with(tmp_path, store, observer, _TickDriver())

        assert {health.get("phase") for health in reports[:-1]} == {"initial-build"}
        assert reports[-1]["observer_alive"] is False

    def test_failed_update_leaves_no_healthy_report(self, tmp_path, monkeypatch):
        """The process can live on, as the MCP server does."""
        from watchdog.events import FileCreatedEvent

        from code_review_graph import incremental

        thread, gate = _live_thread()
        observer = FakeObserver()
        observer.emitters = [FakeEmitter(thread)]

        def fail_an_update():
            monkeypatch.setattr(
                incremental, "incremental_update", MagicMock(side_effect=OSError("disk")),
            )
            handler = observer.handler
            handler.process([FileCreatedEvent(str(tmp_path / "app.py"))])

        (tmp_path / "app.py").write_text("X = 1\n")
        try:
            with GraphStore(tmp_path / "graph.db") as store:
                with pytest.raises(RuntimeError, match="watch update failed"):
                    self._watch_with(tmp_path, store, observer, _TickDriver(fail_an_update))
        finally:
            gate.set()

        health = read_watch_health(tmp_path)
        assert health is not None
        assert health["observer_alive"] is False
        assert health["dead_threads"] == []

    def test_cli_watch_turns_a_dead_observer_into_exit_code_1(self):
        """The daemon restarts on process exit, so the exit code has to be non-zero."""
        from code_review_graph import cli

        argv = ["code-review-graph", "watch", "--repo", "repo-root"]
        with (
            patch.object(sys, "argv", argv),
            patch("code_review_graph.graph.GraphStore", return_value=MagicMock()),
            patch("code_review_graph.incremental.get_db_path", return_value=MagicMock()),
            patch(
                "code_review_graph.incremental.watch",
                side_effect=RuntimeError("watch observer stopped: dead thread(s) Thread-3"),
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            cli.main()

        assert exit_info.value.code == 1

    def test_live_observer_publishes_health_for_daemon_status(self, tmp_path):
        (tmp_path / "src").mkdir()
        thread, gate = _live_thread()
        observer = FakeObserver()
        observer.emitters = [FakeEmitter(thread)]
        store = GraphStore(tmp_path / "graph.db")
        seen: list[dict] = []

        try:
            self._watch_with(
                tmp_path,
                store,
                observer,
                _TickDriver(
                    lambda: seen.append(read_watch_health(tmp_path) or {}),
                ),
            )
        finally:
            gate.set()
            store.close()

        assert seen and seen[0]["observer_alive"] is True
        assert seen[0]["stalled"] is False
        assert seen[0]["watched_paths"] >= 1
        # A clean Ctrl+C removes the file it published.
        assert not watch_health_path(tmp_path).exists()

    def test_normal_file_change_still_updates_the_graph(self, tmp_path):
        """End to end: scheduling changes must not break ordinary updates."""
        from watchdog.events import FileCreatedEvent

        (tmp_path / "src").mkdir()
        for index in range(6):
            (tmp_path / "node_modules" / f"pkg{index}").mkdir(parents=True)
        source = tmp_path / "src" / "app.py"
        source.write_text("def handler():\n    return 1\n", encoding="utf-8")

        observer = FakeObserver()
        store = GraphStore(tmp_path / "graph.db")
        callbacks: list[int] = []
        health: dict[str, object] = {}

        def deliver_event():
            observer.handler.process([FileCreatedEvent(str(source))])

        def capture_health():
            health.update(json.loads(watch_health_path(tmp_path).read_text("utf-8")))

        try:
            self._watch_with(
                tmp_path,
                store,
                observer,
                _TickDriver(deliver_event, capture_health),
                on_files_updated=lambda _store, **_batch: callbacks.append(1),
            )
            assert store.get_nodes_by_file(str(source)), "watch never parsed the change"
        finally:
            store.close()

        assert callbacks, "the post-processing callback never ran"
        assert health["observer_alive"] is True
        assert isinstance(health["last_event_at"], float)
        assert health["events_seen"] == 1
        # src is watched, node_modules is not.
        assert observer.scheduled == [(str(tmp_path.resolve()), True)]

    def test_relative_repo_keeps_a_graph_built_with_an_absolute_root(
        self, tmp_path, monkeypatch
    ):
        """`watch --repo .` used to reconcile every file away on startup.

        Stored paths are spelled by whoever built the graph, and reconciliation
        deletes anything it cannot place under the current root — so a
        relative root deleted the lot.
        """
        (tmp_path / "src").mkdir()
        source = tmp_path / "src" / "app.py"
        source.write_text("def handler():\n    return 1\n", encoding="utf-8")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["src/app.py"])
        assert store.get_all_files(), "precondition: the graph has files"

        monkeypatch.chdir(tmp_path)
        try:
            self._watch_with(Path("."), store, FakeObserver(), _TickDriver())
            survivors = store.get_all_files()
        finally:
            store.close()

        assert survivors, "the relative root reconciled the whole graph away"

    def test_a_graph_from_another_root_is_refused_not_emptied(self, tmp_path):
        """A total mismatch is a misconfiguration, not a mass deletion."""
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path / "elsewhere", store, changed_files=[])
        store.store_file_nodes_edges(
            "/somewhere/else/mod.py",
            [
                NodeInfo(
                    kind="File",
                    name="mod.py",
                    file_path="/somewhere/else/mod.py",
                    line_start=1,
                    line_end=2,
                    language="python",
                )
            ],
            [],
            "hash",
        )
        store.commit()

        try:
            with (
                patch("code_review_graph.watch_registry.register") as register,
                pytest.raises(RuntimeError, match="different repository root"),
            ):
                watch(repo, store)
            assert store.get_all_files() == ["/somewhere/else/mod.py"], "nothing was deleted"
            # Refused before any watch is registered: a watch registered first
            # could queue a batch that writes to the refused graph.
            register.assert_not_called()
        finally:
            store.close()

    def test_event_queued_during_startup_cannot_write_to_a_refused_graph(
        self, tmp_path, monkeypatch,
    ):
        """A foreign graph is refused before anything can queue a write to it.

        From the Copilot review of PR #1108.  The observer starts before startup
        reconciliation, and an event it captures becomes a batch that waits on
        the processing lock startup holds.  If the root check runs only inside
        that reconciliation, startup refuses the graph and releases the lock,
        and the waiting batch then runs ``incremental_update`` with
        ``reconcile_stale=False`` (which skips the root check) against the graph
        that was just refused.

        Every step is recorded by instrumentation as it happens; the barriers
        are events with bounded waits, never sleeps.
        """
        from watchdog.events import FileModifiedEvent

        from code_review_graph import incremental

        repo = tmp_path / "repo"
        other = tmp_path / "other"
        for root, name in ((repo, "app"), (other, "lib")):
            (root / "src").mkdir(parents=True)
            (root / "src" / f"{name}.py").write_text(
                f"def {name}_fn():\n    return 1\n", encoding="utf-8",
            )
        db_path = tmp_path / "foreign.db"
        with GraphStore(db_path) as builder:
            assert incremental.full_build(other, builder)["errors"] == []

        trace: list[str] = []
        writes: list[str] = []
        trace_lock = threading.Lock()

        def record(step: str) -> None:
            with trace_lock:
                trace.append(step)

        class RecordingStore(GraphStore):
            """The foreign graph; any write to it after the build is recorded."""

            def _attempt(self, method: str) -> None:
                with trace_lock:
                    if not writes:
                        trace.append("batch_write_attempted")
                    writes.append(method)

            def store_file_nodes_edges(self, *args, **kwargs):
                self._attempt("store_file_nodes_edges")
                return super().store_file_nodes_edges(*args, **kwargs)

            def remove_files_permanently(self, *args, **kwargs):
                self._attempt("remove_files_permanently")
                return super().remove_files_permanently(*args, **kwargs)

            def set_metadata(self, *args, **kwargs):
                self._attempt("set_metadata")
                return super().set_metadata(*args, **kwargs)

        store = RecordingStore(db_path)
        baseline_files = sorted(store.get_all_files())
        baseline_nodes = sorted(
            row[0] for row in store._conn.execute("SELECT qualified_name FROM nodes")
        )
        baseline_updated = store.get_metadata("last_updated")
        assert baseline_files and all(other.as_posix() in path for path in baseline_files)

        batch_waiting = threading.Event()
        debouncers: list[threading.Thread] = []
        observers: list[FakeObserver] = []

        class ImmediateDebouncer(incremental._WatchDebouncer):
            """No quiet interval, and a record of the batch reaching the lock."""

            def __init__(self, interval, callback):
                def batch(events):
                    # Startup holds the processing lock from before the
                    # observer starts, so this batch now waits on it.
                    record("batch_waiting")
                    batch_waiting.set()
                    callback(events)

                super().__init__(0, batch)
                debouncers.append(self)

        class ReleaseRecordingLock:
            def __init__(self, lock) -> None:
                self._lock = lock

            def __enter__(self):
                self._lock.acquire()
                return self

            def __exit__(self, *exc_info) -> None:
                # Recorded while still held, so a batch let in by the release
                # cannot appear in the trace ahead of it.
                record("startup_lock_released")
                self._lock.release()

        class InstrumentedHandler:
            def __init__(self, inner) -> None:
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def serialized(self):
                return ReleaseRecordingLock(self._inner.serialized())

        class EventOnStartObserver(FakeObserver):
            """Delivers one source edit the moment it starts, as inotify would."""

            def __init__(self) -> None:
                super().__init__()
                observers.append(self)

            def start(self) -> None:
                super().start()
                record("observer_started")
                edited = repo / "src" / "app.py"
                edited.write_text("def app_fn():\n    return 2\n", encoding="utf-8")
                self.handler.dispatch(FileModifiedEvent(str(edited)))
                record("event_delivered")
                if not batch_waiting.wait(timeout=10):
                    record("batch_never_reached_the_lock")

        real_assert = incremental._assert_graph_matches_root

        def recording_assert(root, graph):
            try:
                real_assert(root, graph)
            except RuntimeError:
                record("root_validation_failed")
                raise

        real_create_handler = incremental._create_watch_handler
        monkeypatch.setattr(incremental, "_WatchDebouncer", ImmediateDebouncer)
        monkeypatch.setattr(incremental, "_assert_graph_matches_root", recording_assert)
        monkeypatch.setattr(
            incremental,
            "_create_watch_handler",
            lambda *a, **kw: InstrumentedHandler(real_create_handler(*a, **kw)),
        )
        monkeypatch.setattr("watchdog.observers.Observer", EventOnStartObserver)

        outcome: dict = {}

        def run() -> None:
            try:
                incremental.watch(repo, store)
            except BaseException as exc:  # noqa: BLE001 - the test inspects it
                outcome["error"] = exc

        worker = threading.Thread(target=run, name="crg-foreign-root-watch", daemon=True)
        try:
            worker.start()
            worker.join(timeout=30)
        finally:
            batch_waiting.set()
            for owner in (worker, *debouncers):
                owner.join(timeout=30)
            alive = [t.name for t in (worker, *debouncers) if t.is_alive()]
            if alive:
                # Closing a connection under a live writer can crash the
                # interpreter, so the store is left open and the test fails.
                pytest.fail(f"still running, so the store was left open: {alive}")
            files_after = sorted(store.get_all_files())
            nodes_after = sorted(
                row[0] for row in store._conn.execute("SELECT qualified_name FROM nodes")
            )
            updated_after = store.get_metadata("last_updated")
            store.close()

        error = outcome.get("error")
        assert isinstance(error, RuntimeError), outcome
        assert "different repository root" in str(error)
        assert not writes, f"the refused graph was written to: writes={writes}, trace={trace}"
        assert trace == ["root_validation_failed"], trace
        assert not observers, "an observer was constructed for a refused graph"
        assert not debouncers, "a debouncer was created for a refused graph"
        assert files_after == baseline_files
        assert nodes_after == baseline_nodes
        assert updated_after == baseline_updated

    def test_health_is_published_before_the_first_build(self, tmp_path):
        """A repo whose first build takes minutes must not read as stalled."""
        (tmp_path / "src").mkdir()
        source = tmp_path / "src" / "app.py"
        source.write_text("def handler():\n    return 1\n", encoding="utf-8")
        store = GraphStore(tmp_path / "graph.db")
        seen: list[dict] = []

        def record_initial_health(*args, **kwargs):
            seen.append(read_watch_health(tmp_path) or {})
            return {"files_updated": 0}

        try:
            with (
                fake_registry(FakeObserver()),
                patch(
                    "code_review_graph.incremental.incremental_update",
                    side_effect=record_initial_health,
                ),
            ):
                watch(tmp_path, store, stop_event=_TickDriver())
        finally:
            store.close()

        assert seen, "incremental_update was never reached"
        assert seen[0].get("phase") == "initial-build"
        assert seen[0].get("stalled") is False

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="os.kill(SIGTERM) terminates Windows processes before the handler can run",
    )
    def test_sigterm_clears_the_health_file(self, tmp_path):
        """`crg-daemon stop` sends SIGTERM; a leftover file reads as stalled."""
        import os
        import signal

        (tmp_path / "src").mkdir()
        store = GraphStore(tmp_path / "graph.db")

        def send_sigterm():
            os.kill(os.getpid(), signal.SIGTERM)

        try:
            self._watch_with(tmp_path, store, FakeObserver(), _TickDriver(send_sigterm))
        finally:
            store.close()

        assert not watch_health_path(tmp_path).exists()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, "handler not restored"

    def test_health_is_not_rewritten_on_every_tick(self, tmp_path):
        """Watch mode runs for days; the heartbeat must stay rate-limited."""
        (tmp_path / "src").mkdir()
        supervisor = _WatchSupervisor(tmp_path, health_path=tmp_path / "health.json")
        supervisor.report_health(observer_alive=True, force=True)
        first = (tmp_path / "health.json").read_text(encoding="utf-8")

        for _ in range(30):
            supervisor.report_health(observer_alive=True, last_event_at=time.time())

        assert (tmp_path / "health.json").read_text(encoding="utf-8") == first

        supervisor.report_health(observer_alive=False, dead_threads=("Thread-3",))

        assert (tmp_path / "health.json").read_text(encoding="utf-8") != first


class TestRealObserver:
    """The one place a fake observer cannot be trusted.

    Backend semantics differ: on macOS a non-recursive watch delivers no
    directory event at all for a child, and no file event from inside it
    (``FSEventsEmitter._is_recursive_event``).  Any design that learns about
    new directories from events is silently blind there, so this drives the
    real ``Observer`` and asserts the file reaches the graph.
    """

    def _wait_for(self, predicate, timeout=20.0, interval=0.05):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return False

    def _wait_until_watching(self, repo: Path) -> bool:
        def ready() -> bool:
            health = read_watch_health(repo)
            return (
                health is not None
                and health.get("phase") == "watching"
                and not health["stalled"]
            )

        # The initial-build heartbeat is published before watches are registered.
        return self._wait_for(ready)

    def test_new_top_level_directory_is_indexed(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        # Enough ignored directories that the root is planned non-recursively;
        # a recursive root watch would hide the bug this test exists for.
        for index in range(6):
            (repo / "node_modules" / f"pkg{index}").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")

        store = GraphStore(repo / "graph.db")
        reader = GraphStore(repo / "graph.db")
        stop = threading.Event()
        failure: list[BaseException] = []

        def run_watch():
            try:
                watch(repo, store, stop_event=stop)
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions
                failure.append(exc)

        with patch("code_review_graph.incremental._WATCH_TICK_SECONDS", 0.05):
            thread = threading.Thread(target=run_watch, name="watch-under-test", daemon=True)
            thread.start()
            try:
                assert self._wait_until_watching(repo), "the watch loop never started"

                # The whole point: this directory did not exist when the
                # watches were planned.
                created = repo / "services"
                created.mkdir()
                (created / "svc.py").write_text("def service():\n    return 3\n", encoding="utf-8")

                indexed = self._wait_for(
                    lambda: any(
                        path.endswith("svc.py") for path in reader.get_all_files()
                    )
                )
            finally:
                stop.set()
                thread.join(timeout=20)
                store.close()
                reader.close()

        assert not failure, f"watch() raised: {failure[0]!r}"
        assert indexed, (
            "a top-level directory created after startup was never watched or indexed"
        )

    def test_recreated_directory_survives_and_is_reindexed(self, tmp_path):
        """`rm -rf src && mkdir src` inside one tick, on a real Observer.

        Both halves matter and only fail together: the emitter stops itself on
        the delete, so a path-keyed watch list calls it a death and exits 1,
        and nothing re-adopts the replacement, so its files never reach the
        graph — while ``crg-daemon status`` still reports ok.
        """
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        for index in range(6):
            (repo / "node_modules" / f"pkg{index}").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")

        store = GraphStore(repo / "graph.db")
        incremental_update(repo, store, changed_files=["src/app.py"])
        assert store.get_all_files(), "precondition: the graph knows the original file"
        reader = GraphStore(repo / "graph.db")
        stop = threading.Event()
        failure: list[BaseException] = []

        def run_watch():
            try:
                watch(repo, store, stop_event=stop)
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions
                failure.append(exc)

        with patch("code_review_graph.incremental._WATCH_TICK_SECONDS", 0.05):
            thread = threading.Thread(target=run_watch, name="watch-under-test", daemon=True)
            thread.start()
            try:
                assert self._wait_until_watching(repo)

                # Delete and recreate back to back, well inside one tick.
                shutil.rmtree(repo / "src")
                (repo / "src").mkdir()
                (repo / "src" / "reborn.py").write_text(
                    "def reborn():\n    return 5\n", encoding="utf-8"
                )

                reindexed = self._wait_for(
                    lambda: any(p.endswith("reborn.py") for p in reader.get_all_files())
                )
                survived = thread.is_alive()
            finally:
                stop.set()
                thread.join(timeout=20)
                store.close()
                reader.close()

        assert not failure, f"delete-and-recreate killed the watcher: {failure[0]!r}"
        assert survived, "the watcher exited on a recreated directory"
        assert reindexed, "the recreated directory's files never reached the graph"

    def test_deleting_a_watched_directory_does_not_kill_the_watcher(self, tmp_path):
        """The emitter stops itself when its root vanishes; that is not a death."""
        repo = tmp_path / "repo"
        (repo / "lib").mkdir(parents=True)
        for index in range(6):
            (repo / "node_modules" / f"pkg{index}").mkdir(parents=True)
        (repo / "lib" / "mod.py").write_text("def mod():\n    return 1\n", encoding="utf-8")

        store = GraphStore(repo / "graph.db")
        stop = threading.Event()
        failure: list[BaseException] = []

        def run_watch():
            try:
                watch(repo, store, stop_event=stop)
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions
                failure.append(exc)

        with patch("code_review_graph.incremental._WATCH_TICK_SECONDS", 0.05):
            thread = threading.Thread(target=run_watch, name="watch-under-test", daemon=True)
            thread.start()
            try:
                assert self._wait_until_watching(repo)
                shutil.rmtree(repo / "lib")
                time.sleep(1.0)  # several ticks
                still_running = thread.is_alive()
            finally:
                stop.set()
                thread.join(timeout=20)
                store.close()

        assert not failure, f"deleting a watched directory killed the watcher: {failure[0]!r}"
        assert still_running

    def test_an_edit_made_while_stopped_is_recovered_by_the_next_start(self, tmp_path):
        """The no-loss contract is startup reconciliation, not draining the queue.

        ``_WatchDebouncer.stop`` drops events still queued. What keeps an edit
        from being lost is that the next ``watch`` reconciles the checkout
        against its graph before serving. This edits while nothing watches and
        proves the file reaches the graph after the restart.
        """
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text(
            "def handler():\n    return 1\n", encoding="utf-8"
        )
        for command in (
            ("git", "init", "-q"),
            ("git", "config", "user.email", "test@example.invalid"),
            ("git", "config", "user.name", "Test"),
            ("git", "add", "."),
            ("git", "commit", "-qm", "init"),
        ):
            subprocess.run(command, cwd=repo, check=True)

        store = GraphStore(repo / "graph.db")
        reader = GraphStore(repo / "graph.db")
        incremental_update(repo, store, changed_files=["src/app.py"])
        assert reader.get_all_files(), "precondition: the original graph was built"
        failure: list[BaseException] = []

        def run(stop: threading.Event) -> None:
            try:
                watch(repo, store, stop_event=stop)
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions
                failure.append(exc)

        with patch("code_review_graph.incremental._WATCH_TICK_SECONDS", 0.05):
            first = threading.Event()
            thread = threading.Thread(
                target=run, args=(first,), name="watch-first", daemon=True
            )
            thread.start()
            try:
                assert self._wait_until_watching(repo)
            finally:
                first.set()
                thread.join(timeout=20)
            assert not thread.is_alive(), "the first watcher did not stop"

            # Nothing watches now: this edit produces no event for anyone.
            (repo / "src" / "late.py").write_text(
                "def late():\n    return 2\n", encoding="utf-8"
            )

            second = threading.Event()
            thread = threading.Thread(
                target=run, args=(second,), name="watch-second", daemon=True
            )
            thread.start()
            try:
                assert self._wait_until_watching(repo)
                recovered = self._wait_for(
                    lambda: any(p.endswith("late.py") for p in reader.get_all_files())
                )
            finally:
                second.set()
                thread.join(timeout=20)
                store.close()
                reader.close()

        assert not failure, f"watch() raised: {failure[0]!r}"
        assert recovered, "an edit made while stopped never reached the graph"


# ---------------------------------------------------------------------------
# Status reporting
# ---------------------------------------------------------------------------


def _write_health(repo_root: Path, **fields) -> None:
    payload = {
        "repo": str(repo_root),
        "pid": 4242,
        "started_at": time.time(),
        "updated_at": time.time(),
        "observer_alive": True,
        "last_event_at": time.time(),
        "events_seen": 3,
        "watched_paths": 4,
        "dead_threads": [],
    }
    payload.update(fields)
    path = watch_health_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")




class TestStatusSurfacesStalls:
    def test_missing_health_reads_as_unknown(self, tmp_path):
        assert read_watch_health(tmp_path) is None
        assert watcher_status(True, None) == "unknown"

    def test_corrupt_health_file_is_ignored(self, tmp_path):
        path = watch_health_path(tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        assert read_watch_health(tmp_path) is None

    def test_dead_observer_reads_as_stalled(self, tmp_path):
        _write_health(tmp_path, observer_alive=False, dead_threads=["Thread-3"])

        health = read_watch_health(tmp_path)

        assert health is not None
        assert health["stalled"] is True
        assert watcher_status(True, health) == "stalled"

    def test_frozen_heartbeat_reads_as_stalled(self, tmp_path):
        _write_health(tmp_path, updated_at=time.time() - 600)

        health = read_watch_health(tmp_path)

        assert health is not None
        assert health["stalled"] is True
        assert health["age"] > 500

    def test_fresh_heartbeat_reads_as_ok(self, tmp_path):
        _write_health(tmp_path)

        health = read_watch_health(tmp_path)

        assert health is not None
        assert health["stalled"] is False
        assert watcher_status(True, health) == "ok"

    def test_daemon_status_reports_the_stall(self, tmp_path):
        from code_review_graph.daemon import WatchDaemon

        repo = tmp_path / "repo"
        repo.mkdir()
        _write_health(repo, observer_alive=False, dead_threads=["Thread-3"])
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = WatchDaemon(config=config, config_path=tmp_path / "watch.toml")

        with patch(
            "code_review_graph.daemon.load_state",
            return_value={"repo": {"pid": 4242, "path": str(repo)}},
        ), patch("code_review_graph.daemon._is_pid_alive", return_value=True):
            entry = daemon.status()["repos"][0]

        assert entry["alive"] is True, "the process really is still running"
        assert entry["watcher"] == "stalled"
        assert entry["observer_alive"] is False

    def test_daemon_cli_status_prints_a_stalled_watcher(self, tmp_path):
        from code_review_graph.daemon_cli import _handle_status

        repo = tmp_path / "repo"
        repo.mkdir()
        _write_health(repo, observer_alive=False, dead_threads=["Thread-3"])
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=True),
            patch("code_review_graph.daemon.load_config", return_value=config),
            patch("code_review_graph.daemon.read_pid", return_value=4242),
            patch(
                "code_review_graph.daemon.load_state",
                return_value={"repo": {"pid": 4242, "path": str(repo)}},
            ),
            patch("code_review_graph.daemon.pid_alive", return_value=True),
            patch("builtins.print") as printer,
        ):
            _handle_status(MagicMock())

        printed = "\n".join(str(call) for call in printer.call_args_list)
        assert "stalled" in printed
        assert "alive" in printed, "the process column still says alive"

    def test_restart_backs_off_instead_of_looping(self, tmp_path, caplog):
        """A watcher that keeps dying must not repay a full build every 30s."""
        from code_review_graph.daemon import WatchDaemon

        repo = tmp_path / "repo"
        repo.mkdir()
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = WatchDaemon(config=config, config_path=tmp_path / "watch.toml")
        daemon._current_repos = {"repo": config.repos[0]}
        dead = MagicMock()
        dead.poll.return_value = 1

        with patch.object(WatchDaemon, "_start_watcher") as restart:
            daemon._children = {"repo": dead}
            daemon._check_health()
            assert restart.call_count == 1, "the first death restarts immediately"
            assert daemon.restart_count("repo") == 1

            daemon._children = {"repo": dead}
            daemon._check_health()
            assert restart.call_count == 1, "the second death inside the window waits"
            assert daemon.restart_count("repo") == 1

            daemon._restarts["repo"]["next_attempt"] = 0.0  # window elapsed
            daemon._children = {"repo": dead}
            daemon._check_health()
            assert restart.call_count == 2
            assert daemon.restart_count("repo") == 2

    def test_restart_counter_resets_after_a_healthy_run(self, tmp_path):
        from code_review_graph.daemon import WatchDaemon

        repo = tmp_path / "repo"
        repo.mkdir()
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = WatchDaemon(config=config, config_path=tmp_path / "watch.toml")
        daemon._current_repos = {"repo": config.repos[0]}
        daemon._restarts["repo"] = {
            "count": 5,
            "next_attempt": 0.0,
            "started_at": time.monotonic() - 100000,
        }
        dead = MagicMock()
        dead.poll.return_value = 1

        with patch.object(WatchDaemon, "_start_watcher"):
            daemon._children = {"repo": dead}
            daemon._check_health()

        assert daemon.restart_count("repo") == 1, "a long healthy run clears the history"

    @pytest.mark.parametrize("spawns", [True, False], ids=["dies-at-once", "cannot-spawn"])
    def test_restart_delay_stays_at_its_maximum(self, tmp_path, spawns):
        """Waiting for the next attempt is not uptime and must not clear the count."""
        from code_review_graph import daemon as daemon_module

        repo = tmp_path / "repo"
        repo.mkdir()
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = daemon_module.WatchDaemon(config=config, config_path=tmp_path / "watch.toml")
        daemon._state_path = tmp_path / "state.json"
        daemon._current_repos = {"repo": config.repos[0]}
        dead = MagicMock(pid=999)
        dead.poll.return_value = 1
        daemon._children = {"repo": dead}
        # The first death ends a healthy run, which may clear the count only once.
        daemon._restarts["repo"] = {"count": 5, "next_attempt": 0.0, "started_at": -100000.0}

        now = 0.0
        attempts: list[float] = []

        def spawn(*_args, **_kwargs):
            attempts.append(now)
            if not spawns:
                raise OSError("no process")
            return dead

        clock = MagicMock(wraps=time)
        clock.monotonic.side_effect = lambda: now
        with (
            patch.object(daemon_module, "time", clock),
            patch.object(daemon_module.subprocess, "Popen", side_effect=spawn),
        ):
            while len(attempts) < 9:
                daemon._check_health()
                now += daemon_module._HEALTH_CHECK_INTERVAL

        delays = [after - before for before, after in zip(attempts, attempts[1:])]
        assert delays == [30, 60, 120, 240, 480, 900, 900, 900]

    def test_missing_checkout_is_not_spawned(self, tmp_path, caplog):
        """A watcher cannot run in a directory that is gone; it starts when it returns."""
        from code_review_graph.daemon import WatchDaemon

        repo = tmp_path / "repo"
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = WatchDaemon(config=config, config_path=tmp_path / "watch.toml")
        daemon._state_path = tmp_path / "state.json"
        daemon._current_repos = {"repo": config.repos[0]}
        dead = MagicMock()
        dead.poll.return_value = 1
        daemon._children = {"repo": dead}

        with patch(
            "code_review_graph.daemon.subprocess.Popen", return_value=MagicMock(pid=999)
        ) as popen:
            daemon._check_health()
            popen.assert_not_called()
            assert "is missing" in caplog.text

            repo.mkdir()
            daemon._restarts["repo"]["next_attempt"] = 0.0  # window elapsed
            daemon._check_health()
            popen.assert_called_once()

    def test_reaping_a_child_clears_its_health_file(self, tmp_path):
        """A killed child cannot clear its own file; the leftover reads as stalled."""
        from code_review_graph.daemon import DaemonConfig, WatchDaemon, WatchRepo

        repo = tmp_path / "repo"
        repo.mkdir()
        _write_health(repo)
        assert watch_health_path(repo).exists()

        daemon = WatchDaemon(config=DaemonConfig(log_dir=tmp_path / "logs"))
        daemon._current_repos = {"repo": WatchRepo(path=str(repo), alias="repo")}
        proc = MagicMock()
        proc.poll.return_value = 0
        daemon._stop_children({"repo": proc})

        assert not watch_health_path(repo).exists()

    def test_daemon_health_check_warns_about_a_stalled_watcher(self, tmp_path, caplog):
        from code_review_graph.daemon import WatchDaemon

        repo = tmp_path / "repo"
        repo.mkdir()
        _write_health(repo, observer_alive=False)
        config = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="repo")],
            log_dir=tmp_path / "logs",
        )
        daemon = WatchDaemon(config=config, config_path=tmp_path / "watch.toml")
        child = MagicMock()
        child.poll.return_value = None
        daemon._current_repos = {"repo": config.repos[0]}
        daemon._children = {"repo": child}

        with caplog.at_level(logging.WARNING):
            with patch.object(WatchDaemon, "_start_watcher") as restart:
                daemon._check_health()

        assert "stalled" in caplog.text
        restart.assert_not_called()


class TestUnstattablePaths:
    """Issue #897: an event on a path the OS cannot stat must not end the loop.

    ``collect_all_files`` already skips paths past the OS name limits
    (``incremental.py``), but the watch path walked them with a bare
    ``Path.exists()``, which propagates ``ENAMETOOLONG`` instead of answering
    ``False``.  The exception reached ``process``'s ``except BaseException``,
    set ``failure`` and turned the next ``raise_if_failed`` into the end of the
    watch loop.
    """

    @staticmethod
    def _overlong(tmp_path: Path) -> str:
        # One component past NAME_MAX (255 bytes) is enough; the path never
        # has to exist, since stat fails before the lookup.
        return str(tmp_path / ("a" * 300) / "module.py")

    def test_path_the_os_cannot_stat_is_dropped_not_raised(self, tmp_path):
        from watchdog.events import FileModifiedEvent

        from code_review_graph.incremental import _create_watch_handler

        store = GraphStore(tmp_path / "graph.db")
        try:
            handler = _create_watch_handler(tmp_path, store, None)
            handler.process([FileModifiedEvent(self._overlong(tmp_path))])
            handler.raise_if_failed()

            assert store.get_all_files() == []
        finally:
            store.close()

    def test_an_overlong_event_does_not_hide_a_real_one(self, tmp_path):
        """The bad event is dropped; the good one in the same batch still lands."""
        from watchdog.events import FileModifiedEvent

        from code_review_graph.incremental import _create_watch_handler

        real = tmp_path / "real.py"
        real.write_text("def hi():\n    return 1\n", encoding="utf-8")

        store = GraphStore(tmp_path / "graph.db")
        try:
            handler = _create_watch_handler(tmp_path, store, None)
            handler.process(
                [
                    FileModifiedEvent(self._overlong(tmp_path)),
                    FileModifiedEvent(str(real)),
                ]
            )
            handler.raise_if_failed()
            assert any(
                Path(file_path).name == "real.py" for file_path in store.get_all_files()
            )
        finally:
            store.close()
