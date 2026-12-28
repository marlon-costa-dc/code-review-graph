"""One process watching every repository a manifest names.

``code-review-graph watch --manifest PATH`` runs :func:`incremental.watch` for
each listed repository on its own thread inside a single process, instead of
one ``watch`` process per repository.  Manifest changes wake reconciliation:
a repository added to it starts watching, a removed one stops, and the others
keep their observers.  Initial builds run one at a time, so a host with many
repositories never parses all of them at once; a repository added by a later
manifest change starts ahead of those still queued from an earlier one.

A repository whose watcher fails is logged, reports the ``failed`` phase in its
health file and starts again after a growing delay; the others stay watched.
A failure that belongs to the process, every repository failing at once, or a
watcher that ends without a reason stops every watcher and exits non-zero, as
the single-repository ``watch`` does for any failure: the supervisor restarts
the process instead of letting graphs go quietly stale.

Manifest format (JSON, written atomically by its owner)::

    {"repos": [{"repo": "/abs/repo", "data_dir": "/abs/data"}]}
"""

from __future__ import annotations

import bisect
import itertools
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constants import release_os_memory
from .daemon import (
    _RESTART_BACKOFF_BASE,
    _RESTART_BACKOFF_MAX,
    _RESTART_HEALTHY_SECONDS,
    ConfigWatcher,
    clear_watch_health,
    pid_alive,
    read_watch_health,
    watch_health_path,
)
from .graph import _CORRUPTION_MESSAGES, GraphStore
from .incremental import (
    _WATCH_STOP_TIMEOUT,
    _WATCH_TICK_SECONDS,
    _wait_for_watch_write_lock,
    _WatchPublicationSupersededError,
    watch,
)
from .locking import WriteLock
from .repository_identity import repository_root_is_removed
from .shared_sqlite import shared_database

logger = logging.getLogger(__name__)

_DATABASE_NAME = "graph.db"


@dataclass(frozen=True)
class WatchTarget:
    """One repository and the directory holding its graph database."""

    repo: Path
    data_dir: Path
    seed_from: Path | None = None


def load_manifest(
    path: Path, *, previously_watched: Collection[Path] = (),
) -> tuple[WatchTarget, ...]:
    """Parse the manifest into canonical, unique watch targets.

    Raises:
        ValueError: if the document is not the declared shape, a path is not
            absolute, or a repository or data directory appears twice.
        FileNotFoundError: if a repository that was not watched does not exist.
    """
    observed = frozenset(root.resolve(strict=False) for root in previously_watched)
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or set(document) != {"repos"}:
        raise ValueError(f"watch manifest {path} must be an object with only 'repos'")
    entries = document["repos"]
    if not isinstance(entries, list):
        raise ValueError(f"watch manifest {path}: 'repos' must be a list")
    shared = shared_database()
    targets: list[WatchTarget] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"seed_from"} != {"repo", "data_dir"}:
            raise ValueError(
                f"watch manifest {path}: every entry needs exactly 'repo' and 'data_dir'"
            )
        repo, data_dir = Path(entry["repo"]), Path(entry["data_dir"])
        if not repo.is_absolute() or not data_dir.is_absolute():
            raise ValueError(f"watch manifest {path}: paths must be absolute: {entry}")
        origin = entry.get("seed_from")
        if origin is not None and (not isinstance(origin, str) or not Path(origin).is_absolute()):
            raise ValueError(f"watch manifest {path}: seed_from must be an absolute checkout path")
        resolved_repo = repo.resolve()
        try:
            repo.resolve(strict=True)
        except OSError as failure:
            # The watcher of an unreadable or deleted repository waits for it.
            if isinstance(failure, FileNotFoundError) and resolved_repo not in observed:
                raise
        targets.append(WatchTarget(resolved_repo, data_dir.resolve(),
                                   Path(origin).resolve() if origin else None))
    for name, values in (
        ("repository", [target.repo for target in targets]),
        ("data directory", [target.data_dir for target in targets] if shared is None else []),
    ):
        if len(set(values)) != len(values):
            raise ValueError(f"watch manifest {path}: duplicate {name}")
    return tuple(targets)


def _manifest_version(path: Path) -> tuple[int, int, int]:
    """Return the identity that changes whenever the manifest is replaced."""
    stat = path.stat()
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def wait_ready(repo: Path, timeout: int) -> dict[str, str]:
    """Wait on the native health publication and verify the selected graph."""
    from .build_state import BUILD_COMPLETE, BUILD_STATE_KEY
    from .constants import normalize_file_path
    from .errors import GraphStoreError
    from .incremental import (
        _git_branch_info,
        _observe_source,
        collect_all_files,
        cpp_identity_needs_update,
        get_db_path,
    )
    from .shared_sqlite import UnbuiltCheckoutError

    root = repo.resolve(strict=True)
    health_path = watch_health_path(root)
    deadline = time.monotonic() + timeout
    timeout_message = f"Watch for {root} did not become ready within {timeout}s"

    def ready() -> dict[str, str] | None:
        health = read_watch_health(root)
        if (
            not health or health.get("repo") != str(root) or health.get("stalled")
            or health.get("phase") != "watching" or health.get("observer_alive") is not True
            or not health.get("watched_paths")
            or type(health.get("pid")) is not int or health["pid"] <= 0
            or not isinstance(health.get("age"), (float, int)) or health["age"] < 0
            or not pid_alive(health["pid"])
        ):
            return None
        path = get_db_path(root, read_only=True)
        if not path.is_file():
            return None
        try:
            with (
                GraphStore(path, checkout=root, read_only=True, view_seed=False) as store,
                store.read_snapshot(strict=True),
            ):
                branch, head = _git_branch_info(root)
                if (
                    head and store.get_metadata(BUILD_STATE_KEY) == BUILD_COMPLETE
                    and store.get_metadata("git_head_sha") == head
                    and store.get_metadata("git_branch") == branch
                    and not cpp_identity_needs_update(store)
                ):
                    # A worktree edit or revert need not change the Git anchor.
                    # Compare the native inventory to the bytes in the File nodes.
                    indexed = store.get_file_hashes()
                    files = collect_all_files(root)
                    if len(indexed) != len(files):
                        return None
                    for file in files:
                        source = root / file
                        if _observe_source(source).sha256 != indexed.get(
                            normalize_file_path(source),
                        ):
                            return None
                    if _git_branch_info(root) == (branch, head):
                        return {"repo": str(root), "head": head, "branch": branch}
        except (UnbuiltCheckoutError, FileNotFoundError):
            return None
        return None

    if (result := ready()) and time.monotonic() <= deadline:
        return result
    if time.monotonic() >= deadline:
        raise GraphStoreError(timeout_message)
    health_path.parent.mkdir(parents=True, exist_ok=True)
    notified = threading.Event()
    observer = ConfigWatcher(health_path, notified.set)
    observer.start()
    try:
        while True:
            notified.clear()
            if (result := ready()) and time.monotonic() <= deadline:
                return result
            if not observer.is_alive():
                raise GraphStoreError(f"Readiness notification backend stopped for {root}")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not notified.wait(remaining):
                if not observer.is_alive():
                    raise GraphStoreError(f"Readiness notification backend stopped for {root}")
                raise GraphStoreError(timeout_message)
    finally:
        observer.stop()


class _StartupQueue:
    """Hand the single startup slot to the newest manifest admission first.

    Alternate the newest admission with the oldest queued ticket so sustained
    admissions cannot starve older checkouts. Only a new admission may preempt
    a shared startup; retries keep their generation without preempting the holder.
    """

    def __init__(self, *, preempt: bool) -> None:
        # Only a shared refresh rolls back as a unit when cancelled; a
        # standalone startup would finish anyway and then run again.
        self._preempt = preempt
        self._changed = threading.Condition()
        self._queued: list[tuple[int, int]] = []
        self._holder: tuple[tuple[int, int], threading.Event, bool] | None = None
        self._oldest_next = False
        self._preemption_debt = False
        self._sequence = itertools.count()

    def ticket(
        self, generation: int, *, protected: bool = False, admission: bool = False,
    ) -> _StartupTicket:
        """Queue a startup, allowing only new admissions to preempt the holder."""
        key = (-generation, next(self._sequence))
        with self._changed:
            bisect.insort(self._queued, key)
            if (admission and not self._preemption_debt and self._holder is not None
                    and key[0] < self._holder[0][0]):
                if self._preempt and not self._holder[2]:
                    self._holder[1].set()
                self._preemption_debt = True
                self._oldest_next = False
            self._changed.notify_all()
        return _StartupTicket(self, key, protected=protected)

    def _acquire(self, key: tuple[int, int], timeout: float, cancel: threading.Event,
                 protected: bool, *, opening: bool = False) -> bool:
        with self._changed:
            if not self._changed.wait_for(
                lambda: self._holder is None and bool(self._queued) and key == (
                    min(self._queued, key=lambda item: item[1])
                    if self._oldest_next else self._queued[0]
                ),
                None if timeout < 0 else timeout,
            ):
                return False
            self._queued.remove(key)
            self._holder = key, cancel, protected or self._preemption_debt
            if not opening:
                if self._preemption_debt and self._oldest_next:
                    self._preemption_debt = False
                self._oldest_next = not self._oldest_next
            return True

    def _release(self, *, requeue: tuple[int, int] | None = None) -> None:
        with self._changed:
            if requeue is not None:
                bisect.insort(self._queued, requeue)
            self._holder = None
            self._changed.notify_all()

    def _withdraw(self, key: tuple[int, int]) -> None:
        with self._changed:
            if key in self._queued:
                self._queued.remove(key)
                self._changed.notify_all()


@dataclass(frozen=True)
class _StartupTicket:
    """One checkout's place in the startup queue, used as its startup slot."""

    queue: _StartupQueue
    key: tuple[int, int]
    # Set to stop this checkout's watch: by its owner, or by the queue when a
    # newer admission preempts this startup.
    cancel: threading.Event = field(default_factory=threading.Event)
    protected: bool = False

    @property
    def generation(self) -> int:
        return -self.key[0]

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self.queue._acquire(
            self.key, timeout if blocking else 0, self.cancel, self.protected,
        )

    def release(self) -> None:
        self.queue._release()

    def withdraw(self) -> None:
        """Leave the queue without starting; a no-op once the slot was taken."""
        self.queue._withdraw(self.key)


@dataclass
class _Watcher:
    """One repository's watch thread and the event that stops it."""

    target: WatchTarget
    slot: _StartupTicket
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    failure: BaseException | None = None
    removed: bool = False
    #: Why this repository waits to start again. Text only: the exception would
    #: keep the frames, and the open cursors, of a closed store.
    failing: str = ""
    retry_delay: float = 0.0

    def halt(self) -> None:
        self.stop.set()
        self.slot.cancel.set()


def _causes(failure: BaseException | None) -> Iterator[BaseException]:
    while failure is not None:
        yield failure
        failure = failure.__cause__ or failure.__context__


def stops_every_watcher(failure: BaseException, shared: Path | None) -> bool:
    """True when *failure* belongs to the process, not to one repository.

    ``KeyboardInterrupt`` as a cause does not count: it cancels one watcher, and
    an error in the cleanup that follows carries it.
    """
    return not isinstance(failure, Exception) or any(
        not isinstance(cause, (Exception, KeyboardInterrupt)) or isinstance(cause, MemoryError)
        or (shared and any(known in str(cause).lower() for known in _CORRUPTION_MESSAGES))
        for cause in _causes(failure)
    )


def watch_set(
    manifest: Path,
    on_files_updated: Callable[[GraphStore], Any] | None = None,
    stop_event: threading.Event | None = None,
    *,
    initialize_embeddings: bool = False,
) -> None:
    """Watch every repository the manifest names from this one process.

    Args:
        manifest: JSON manifest of ``{"repo", "data_dir"}`` entries.
        on_files_updated: Post-processing callback handed to each watcher.
        stop_event: Optional event that ends every watcher cleanly.
        initialize_embeddings: Initialize indices of already-current checkouts.

    Raises:
        RuntimeError: if a failure belongs to the process, every repository is
            failing, or a watcher ends without a reason; every other watcher is
            stopped first.
    """
    manifest = manifest.resolve(strict=True)
    stopping = stop_event if stop_event is not None else threading.Event()
    shared = shared_database()
    startup = _StartupQueue(preempt=shared is not None)
    generation = 0
    watchers: dict[Path, _Watcher] = {}
    # Removed from the manifest but still unwinding. Reap on a later tick so
    # waiting for a parser batch cannot stall or tear down the other watches.
    retiring: list[_Watcher] = []
    desired: dict[Path, WatchTarget] = {}
    changed = threading.Event()
    observer = ConfigWatcher(manifest, changed.set)

    from .incremental import _watch_health_path, _WatchSupervisor
    from .shared_seed import SeedUnavailableError

    def report(watcher: _Watcher, phase: str, detail: str, *, observer_alive: bool) -> None:
        repo = watcher.target.repo
        _WatchSupervisor(repo, health_path=_watch_health_path(repo)).report_health(
            observer_alive=observer_alive, phase=phase, detail=detail, force=True,
        )

    def settle(watcher: _Watcher) -> None:
        """Publish why *watcher* waits, or drop the health file once it ended.

        The holder of the owner lock publishes that file: another process, when
        it watches the same repository.
        """
        repo = watcher.target.repo
        owner = WriteLock(repo, owner_path=watch_health_path(repo).with_suffix(".lock"))
        try:
            if not owner.acquire():
                return
            if watcher.failing:
                report(watcher, "failed", watcher.failing, observer_alive=False)
            else:
                clear_watch_health(repo)
        except OSError as failure:
            logger.warning("Watch health of %s not updated: %s", repo, failure)
        finally:
            owner.release()

    def run(watcher: _Watcher) -> None:
        """Watch one repository, starting again after each failure of its own."""
        attempt(watcher)
        while watcher.failing:
            settle(watcher)
            # The failure and its frames are a cycle that holds open cursors.
            release_os_memory()
            watcher.stop.wait(watcher.retry_delay)
            watcher.failing = ""
            if not watcher.stop.is_set():
                watcher.slot = startup.ticket(watcher.slot.generation)
                attempt(watcher)
        if watcher.failure is None:
            settle(watcher)

    def attempt(watcher: _Watcher) -> None:
        store: GraphStore | None = None
        started_at = time.monotonic()
        try:
            # Opening a store creates what is missing: a retry must not bring
            # back a deleted checkout, or an empty graph in place of a lost one.
            watcher.target.repo.resolve(strict=True)
            if shared is not None:
                # Opening can migrate a checkout. Keep it off the manifest
                # thread, under the same startup and writer locks as refresh.
                while store is None and not watcher.stop.is_set():
                    slot = watcher.slot
                    while not startup._acquire(
                        slot.key, _WATCH_TICK_SECONDS, slot.cancel, slot.protected, opening=True,
                    ):
                        if watcher.stop.is_set() or slot.cancel.is_set():
                            break
                    else:
                        try:
                            lock = WriteLock(shared)
                            if not slot.cancel.is_set() and _wait_for_watch_write_lock(
                                lock, slot.cancel,
                            ):
                                try:
                                    if not slot.cancel.is_set():
                                        store = GraphStore(
                                            shared, checkout=watcher.target.repo,
                                            view_seed=False, watch_cache=True,
                                        )
                                        if watcher.stop.is_set():
                                            retired, store = store, None
                                            retired.close()
                                finally:
                                    lock.release()
                        finally:
                            startup._release(
                                requeue=slot.key if store is not None and not slot.cancel.is_set()
                                else None,
                            )
                    if watcher.stop.is_set():
                        slot.withdraw()
                        return
                    if store is None or slot.cancel.is_set():
                        slot.withdraw()
                        watcher.slot = startup.ticket(
                            slot.generation, protected=slot.protected or slot.cancel.is_set(),
                        )
            else:
                graph = watcher.target.data_dir / _DATABASE_NAME
                if not graph.is_file() or not graph.stat().st_size:
                    raise FileNotFoundError(f"no graph at {graph}; build it before watching")
                store = GraphStore(graph)
            while store is not None and not watcher.stop.is_set():
                slot = watcher.slot
                try:
                    watch(
                        watcher.target.repo,
                        store,
                        on_files_updated=on_files_updated,
                        stop_event=slot.cancel,
                        startup_lock=slot,
                        initialize_embeddings=initialize_embeddings,
                        seed_from=watcher.target.seed_from,
                        yield_on_superseded_startup=shared is not None,
                    )
                except SeedUnavailableError as exc:
                    logger.warning("%s", exc)
                    report(watcher, "waiting-for-seed", str(exc), observer_alive=True)
                    if watcher.stop.wait(30):
                        break
                    watcher.slot = startup.ticket(
                        slot.generation, protected=slot.protected,
                    )
                    continue
                except _WatchPublicationSupersededError:
                    if not watcher.stop.is_set():
                        logger.info("Startup of %s changed before publication; requeued",
                                    watcher.target.repo)
                        watcher.slot = startup.ticket(slot.generation, protected=slot.protected)
                        continue
                if watcher.stop.is_set() or not slot.cancel.is_set():
                    break
                # A newer admission preempted this startup; its refresh rolled
                # back. Queue again behind it, in this checkout's own load.
                logger.info("Startup of %s yielded to a newer checkout", watcher.target.repo)
                watcher.slot = startup.ticket(slot.generation, protected=True)
        except BaseException as failure:
            repo = watcher.target.repo
            if isinstance(failure, KeyboardInterrupt) and watcher.stop.is_set():
                pass
            elif stops_every_watcher(failure, shared):
                watcher.failure = failure  # recorded for the main loop to raise
            elif repository_root_is_removed(repo):
                watcher.removed = True
                logger.info("Stopped watching removed repository %s", repo)
            elif watcher.stop.is_set():
                logger.error("Watch for %s failed while it stopped", repo, exc_info=failure)
            else:
                health = read_watch_health(repo) or {}
                # As for a watcher process, its whole life counts, and only a
                # long one starts a new series of delays.
                recovered = (
                    health.get("pid") == os.getpid() and health.get("phase") == "watching"
                    and time.monotonic() - started_at >= _RESTART_HEALTHY_SECONDS
                )
                watcher.retry_delay = max(_WATCH_TICK_SECONDS, min(
                    _RESTART_BACKOFF_MAX,
                    max(_RESTART_BACKOFF_BASE, 0.0 if recovered else watcher.retry_delay * 2),
                ))
                logger.error("Watch for %s failed; next attempt in %.0fs", repo,
                             watcher.retry_delay, exc_info=failure)
                watcher.failing = ": ".join(
                    str(cause) or repr(cause) for cause in _causes(failure)
                )
        finally:
            # A watcher stopped or failed while queued must not block the rest.
            watcher.slot.withdraw()
            if store is not None:
                store.close()

    def start(target: WatchTarget) -> None:
        watcher = _Watcher(target=target, slot=startup.ticket(generation, admission=True))
        watcher.thread = threading.Thread(
            target=run,
            args=(watcher,),
            name=f"crg-watch:{target.repo.name}",
            daemon=True,
        )
        watcher.thread.start()
        watchers[target.repo] = watcher
        logger.info("Watching %s (graph %s)", target.repo, target.data_dir)

    def start_shared(targets: list[WatchTarget], path: Path) -> None:
        # Opening a writable store can migrate both the file and its checkout
        # schema. Finish every open under the native writer lock before any
        # of these observers can queue a write or spawn parser workers.
        opened: dict[WatchTarget, GraphStore] = {}
        lock = WriteLock(path)
        if not _wait_for_watch_write_lock(lock, stopping):
            return
        try:
            try:
                for target in targets:
                    if stopping.is_set():
                        return
                    try:
                        opened[target] = GraphStore(path, checkout=target.repo, view_seed=False)
                    except Exception as exc:
                        raise RuntimeError(
                            f"watch for {target.repo} failed to open {path}",
                        ) from exc
            finally:
                lock.release()
            for target in targets:
                if stopping.is_set():
                    return
                start(target, opened[target])
                del opened[target]
        finally:
            for store in opened.values():
                store.close()

    def raise_failure(watcher: _Watcher) -> None:
        if watcher.failure is not None:
            raise RuntimeError(f"watch for {watcher.target.repo} failed") from watcher.failure

    def reap() -> None:
        for watcher in [item for item in retiring if not item.thread or not item.thread.is_alive()]:
            retiring.remove(watcher)
            raise_failure(watcher)
            logger.info("Stopped watching %s", watcher.target.repo)

    def reconcile() -> None:
        for repo, watcher in tuple(watchers.items()):
            target = desired.get(repo)
            returned = watcher.removed and target == watcher.target and os.path.exists(repo)
            if target != watcher.target or returned:
                watchers.pop(repo)
                watcher.halt()
                retiring.append(watcher)
        reap()
        unwinding = {watcher.target.repo for watcher in retiring}
        # A repository still unwinding keeps its graph until it is reaped.
        pending = [target for repo, target in desired.items()
                   if repo not in watchers and repo not in unwinding]
        for target in pending:
            start(target)

    def stop_all(*, report_failures: bool) -> BaseException | None:
        """Stop and join every watcher; return the first problem found.

        Every watcher gets the stop signal before joins use a shared deadline.
        A failure of the process takes precedence over timeouts during shutdown.
        """
        everyone = [*watchers.values(), *retiring]
        for watcher in everyone:
            watcher.halt()
        deadline = time.monotonic() + _WATCH_STOP_TIMEOUT * 2
        timed_out = []
        for watcher in everyone:
            if watcher.thread is not None:
                watcher.thread.join(timeout=max(0.0, deadline - time.monotonic()))
                if watcher.thread.is_alive():
                    timed_out.append(str(watcher.target.repo))
        timeout = (
            TimeoutError(f"Watchers did not stop: {', '.join(timed_out)}") if timed_out else None
        )
        if report_failures:
            for watcher in everyone:
                if watcher.failure is not None:
                    first = RuntimeError(f"watch for {watcher.target.repo} failed")
                    first.__cause__ = watcher.failure
                    if timeout is not None:
                        logger.error("Stopping the watchers also failed: %s", timeout)
                    return first
        return timeout

    previous_handler = None
    if threading.current_thread() is threading.main_thread():
        previous_handler = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    try:
        observer.start()
        version = _manifest_version(manifest)
        read_again_at, refusal = math.inf, ""
        desired = {target.repo: target for target in load_manifest(manifest)}
        reconcile()
        logger.info("Watching %d repositories from one process", len(watchers))
        while not stopping.is_set():
            notified = changed.wait(_WATCH_TICK_SECONDS)
            if stopping.is_set():
                break
            if not observer.is_alive():
                raise RuntimeError(f"Manifest notification backend stopped: {manifest}")
            for watcher in watchers.values():
                ended = watcher.thread is not None and not watcher.thread.is_alive()
                raise_failure(watcher)
                if ended and not watcher.removed:
                    raise RuntimeError(f"watch for {watcher.target.repo} ended without a reason")
            live = [watcher for watcher in watchers.values() if not watcher.removed]
            if live and all(watcher.failing for watcher in live):
                raise RuntimeError(f"watch for {live[0].target.repo} failed: {live[0].failing}")
            if notified or time.monotonic() >= read_again_at:
                changed.clear()
                read_again_at = math.inf
                current = _manifest_version(manifest)
                if current != version:
                    observed = {*watchers, *(item.target.repo for item in retiring)}
                    try:
                        listed = load_manifest(manifest, previously_watched=observed)
                    except (OSError, ValueError) as failure:
                        # Its cause may pass without another write of the file.
                        read_again_at = time.monotonic() + _RESTART_BACKOFF_BASE
                        if str(failure) != refusal:
                            logger.exception("Manifest refused; the watch set stays as it was")
                        refusal = str(failure)
                    else:
                        version, refusal = current, ""
                        desired = {target.repo: target for target in listed}
                        generation += 1
                        logger.info("Manifest reloaded: %d repositories", len(desired))
            reconcile()
    except KeyboardInterrupt:
        stopping.set()
    finally:
        active = sys.exc_info()[1]
        try:
            problem = stop_all(report_failures=active is None)
            try:
                observer.stop()
            except Exception:
                if active is None and problem is None:
                    raise
                logger.exception("Stopping the manifest observer also failed")
            if problem is not None:
                if active is None:
                    raise problem
                # The original failure stays the one raised; this one is
                # logged so it is not lost.
                logger.error("Stopping the watchers also failed: %s", problem)
        finally:
            if previous_handler is not None:
                signal.signal(signal.SIGTERM, previous_handler)
