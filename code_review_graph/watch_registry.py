"""One shared notification thread with longest-prefix routing and pruned Linux watches."""

from __future__ import annotations

import logging
import os
import sys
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


if sys.platform == "linux" and sys.version_info >= (3, 11):
    from watchdog.observers.inotify_c import (
        CallbackId,
        InotifyConstants,
        InotifyEvent,
        InotifyFD,
        Mask,
        WatchDescriptor,
    )

    from .incremental import DEFAULT_IGNORE_PATTERNS

    _PRUNED = frozenset(
        pattern[3:-3]
        for pattern in DEFAULT_IGNORE_PATTERNS
        if pattern.startswith("**/")
        and pattern.endswith("/**")
        and "/" not in pattern[3:-3]
        and pattern != "**/vendor/**"
    )

    class _DirectoryWatches(threading.Event):
        """Register a directory before enumerating its eligible children."""

        def __init__(self) -> None:
            super().__init__()
            self.fd = InotifyFD()
            self.ready = threading.Event()
            self.paths: dict[WatchDescriptor, str] = {}
            self.watches: dict[str, WatchDescriptor] = {}
            flags = InotifyConstants
            self.mask = Mask(
                flags.IN_CREATE
                | flags.IN_DELETE
                | flags.IN_MODIFY
                | flags.IN_CLOSE_WRITE
                | flags.IN_MOVED_FROM
                | flags.IN_MOVED_TO
                | flags.IN_DELETE_SELF
                | flags.IN_ONLYDIR
                | flags.IN_DONT_FOLLOW
            )

        def set(self) -> None:
            super().set()
            self.fd.close()

        def add_tree(self, root: str) -> None:
            pending = [root]
            while pending and not self.is_set():
                path = pending.pop()
                if path in self.watches:
                    continue
                try:
                    # Opening first rejects unreadable directories before watchdog
                    # can register a negative descriptor. Read only after subscribing.
                    with os.scandir(path) as entries:
                        wd = self.fd.add_callback(os.fsencode(path), self.mask, self, CallbackId(0))
                        if wd < 0:
                            continue
                        self.watches[path] = wd
                        self.paths[wd] = path
                        pending.extend(
                            entry.path
                            for entry in entries
                            if entry.name not in _PRUNED and entry.is_dir(follow_symlinks=False)
                        )
                except (FileNotFoundError, NotADirectoryError, PermissionError):
                    continue

        def on_watch_deleted(self, wd: WatchDescriptor) -> None:
            path = self.paths.pop(wd, None)
            if path is not None:
                self.watches.pop(path, None)

        def on_queue_overflow(self) -> None:
            raise RuntimeError("inotify overflow: repository reconciliation required")

        def on_events_lost(self) -> None:
            self.on_queue_overflow()

        def on_event(self, event: InotifyEvent) -> None:
            parent = self.paths.get(event.wd)
            if parent is None or self.is_set():
                return
            name = os.fsdecode(event.name)
            path = os.path.join(parent, name) if name else parent
            if event.is_directory and name in _PRUNED:
                return
            if event.is_delete or event.is_moved_from or event.is_delete_self:
                if event.is_directory and event.is_moved_from:
                    removed = [
                        (wd, CallbackId(0))
                        for directory, wd in self.watches.items()
                        if directory == path or directory.startswith(path + os.sep)
                    ]
                    for wd, _ in removed:
                        self.on_watch_deleted(wd)
                    self.fd.remove_callbacks(removed)
                change = watchfiles.Change.deleted
            elif event.is_create or event.is_moved_to:
                if event.is_directory:
                    self.add_tree(path)
                change = watchfiles.Change.added
            else:
                change = watchfiles.Change.modified
            with _lock:
                dispatch = _route(path)
            if dispatch is not None:
                for item in _events(change, path):
                    dispatch(item)

        def run(self, roots: list[str]) -> None:
            try:
                for root in roots:
                    self.add_tree(root)
                self.ready.set()
                while not self.is_set():
                    for event in self.fd.read_events():
                        self.fd.handle_event(event)
            finally:
                self.ready.set()
                self.fd.close()


def _run(roots: list[str], stop: threading.Event) -> None:
    global _failure
    try:
        if (
            sys.platform == "linux"
            and sys.version_info >= (3, 11)
            and isinstance(stop, _DirectoryWatches)
        ):
            stop.run(roots)
            return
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
        _stop = (
            _DirectoryWatches()
            if sys.platform == "linux" and sys.version_info >= (3, 11)
            else threading.Event()
        )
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
        if (
            sys.platform == "linux"
            and sys.version_info >= (3, 11)
            and isinstance(_stop, _DirectoryWatches)
        ):
            _stop.ready.wait()
            if _failure is not None:
                raise RuntimeError("Watch registration failed") from _failure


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
