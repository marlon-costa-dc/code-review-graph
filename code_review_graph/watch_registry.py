"""One process-wide watchfiles watcher shared by every watched root.

Each root registers a dispatcher. A single thread runs ``watchfiles.watch``
over all registered roots and routes every change to the dispatcher whose
root is the longest prefix of the changed path. watchfiles watches
recursively in native code, so the thread count does not grow with the
number of roots or directories.

watchfiles cannot add a path to a running watcher, so changing the root set
restarts the thread. The manifest reserves its roots in one batch so attaching
or detaching individual dispatchers does not rescan the other roots.
A newly registered root must reconcile from disk after
``register`` returns; the caller owns that.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterable

import watchfiles
from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileSystemEvent,
)

logger = logging.getLogger(__name__)

Dispatch = Callable[[FileSystemEvent], None]

_lock = threading.Lock()  # guards the route tables only
_restart_lock = threading.Lock()  # serializes watcher restarts
_routes: dict[str, Dispatch] = {}
_owners: dict[str, set[str]] = {}
_manifest_roots: set[str] = set()
_active_roots: set[str] = set()
_thread: threading.Thread | None = None
_stop: threading.Event | None = None
_failure: BaseException | None = None


def _events(change: watchfiles.Change, path: str) -> list[FileSystemEvent]:
    if change == watchfiles.Change.added:
        return [DirCreatedEvent(path) if os.path.isdir(path) else FileCreatedEvent(path)]
    if change == watchfiles.Change.modified:
        return [] if os.path.isdir(path) else [FileModifiedEvent(path)]
    # A deleted path cannot be inspected; the handler accepts both forms and
    # the directory form only adds the stored descendants.
    return [FileDeletedEvent(path), DirDeletedEvent(path)]


def _route(path: str) -> Dispatch | None:
    best = ""
    for root in _routes:
        if (path == root or path.startswith(root + os.sep)) and len(root) > len(best):
            best = root
    return _routes.get(best)


def _run(roots: list[str], stop: threading.Event) -> None:
    global _failure
    try:
        # One unreadable directory anywhere under any root (a container's data
        # directory, say) would otherwise stop the watcher for every root. It
        # holds no file this graph can parse, so it is left unwatched.
        for changes in watchfiles.watch(
            *roots, stop_event=stop, recursive=True, debounce=0, step=50,
            yield_on_timeout=False, raise_interrupt=False,
            ignore_permission_denied=True,
        ):
            for change, path in changes:
                with _lock:
                    dispatch = _route(path)
                if dispatch is not None:
                    for event in _events(change, path):
                        dispatch(event)
    except BaseException as failure:
        _failure = failure
        logger.error("Shared file watcher failed: %s", failure)


def _restart() -> None:
    """Replace the watcher thread with one over the current root set.

    Called without ``_lock``: the running thread takes it per change, so
    joining that thread while holding it would deadlock.
    """
    global _thread, _stop, _failure, _active_roots
    roots = _manifest_roots.union(_routes)
    if roots == _active_roots:
        return
    if _stop is not None and _thread is not None:
        _stop.set()
        _thread.join()
    _thread = _stop = None
    _failure = None
    _active_roots = roots
    if roots:
        _stop = threading.Event()
        _thread = threading.Thread(
            target=_run, args=(sorted(roots), _stop), name="crg-watchfiles", daemon=True,
        )
        _thread.start()


def set_manifest_roots(roots: Iterable[str]) -> None:
    """Reserve native watches for the process manifest independently of dispatch."""
    global _manifest_roots
    with _restart_lock:
        _manifest_roots = set(roots)
        _restart()


def register(owner: str, dispatch: Dispatch, roots: Iterable[str]) -> None:
    """Route changes under *roots* to *dispatch*, replacing *owner*'s roots."""
    with _restart_lock:
        with _lock:
            for root in _owners.pop(owner, set()):
                _routes.pop(root, None)
            resolved = {os.path.abspath(root) for root in roots}
            for root in resolved:
                _routes[root] = dispatch
            _owners[owner] = resolved
        _restart()


def unregister(owner: str) -> None:
    """Stop routing *owner*'s roots; the thread ends with the last root."""
    with _restart_lock:
        with _lock:
            removed = _owners.pop(owner, set())
            for root in removed:
                _routes.pop(root, None)
        if removed:
            _restart()


def alive() -> bool:
    """True while the shared watcher thread runs and has not failed.

    A root-set change replaces the thread; between stopping the old one and
    starting the new one there is no thread. The answer waits for the
    replacement, so a watcher never reads that gap as a dead watcher.
    """
    with _restart_lock:
        return _thread is not None and _thread.is_alive() and _failure is None


def watched_roots(owner: str) -> list[str]:
    """Roots currently registered for *owner*."""
    with _lock:
        return sorted(_owners.get(owner, ()))
