"""One watcher per root; a change goes to the longest root registered around it.

Watchers share nothing, so one that comes, goes or fails costs the others no
event.
"""

from __future__ import annotations

import errno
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


def _events(change: watchfiles.Change, path: str) -> list[FileSystemEvent]:
    if change == watchfiles.Change.added:
        return [DirCreatedEvent(path) if os.path.isdir(path) else FileCreatedEvent(path)]
    if change == watchfiles.Change.modified:
        return [] if os.path.isdir(path) else [FileModifiedEvent(path)]
    # A deleted path cannot be inspected; the handler accepts both forms and
    # the directory form only adds the stored descendants.
    return [FileDeletedEvent(path), DirDeletedEvent(path)]


def _is_below(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


class _RootWatcher(threading.Thread):
    """Dispatch the changes below one root."""

    def __init__(self, root: str, dispatch: Dispatch) -> None:
        super().__init__(name="crg-watchfiles", daemon=True)
        self.root = root
        self.dispatch = dispatch
        self.failure: BaseException | None = None
        self.armed = threading.Event()
        self.halted = threading.Event()

    def halt(self) -> None:
        self.halted.set()
        self.join()

    def run(self) -> None:
        try:
            self.follow()
        except BaseException as failure:
            self.failure = failure
            # A deleted root is for its owner to judge: a closed checkout is no error.
            level = logging.INFO if isinstance(failure, FileNotFoundError) else logging.ERROR
            logger.log(level, "The file watcher of %s ended: %s", self.root, failure)
        finally:
            self.armed.set()

    def follow(self) -> None:
        """Deliver changes until halted, setting ``armed`` once none is missed."""
        self.armed.set()  # watchfiles does not say when it is ready
        top = os.path.realpath(self.root)
        # One unreadable directory anywhere under the root (a container's data
        # directory, say) would otherwise stop the watcher. It holds no file
        # this graph can parse, so it is left unwatched.
        for changes in watchfiles.watch(
            self.root, stop_event=self.halted, recursive=True, debounce=0, step=50,
            yield_on_timeout=False, raise_interrupt=False,
            ignore_permission_denied=True,
        ):
            for change, path in changes:
                # watchfiles follows links, and names a file it reaches both
                # ways by the link alone.
                folder = os.path.realpath(os.path.dirname(path))
                if _is_below(folder, top):
                    path = os.path.normpath(os.path.join(
                        self.root, os.path.relpath(folder, top), os.path.basename(path),
                    ))
                self.deliver(change, path)

    def deliver(self, change: watchfiles.Change, path: str) -> None:
        if change == watchfiles.Change.deleted and path == self.root:
            # Nothing more arrives, also when the folder is created again. A new
            # one can even get the inode number of the old one.
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        with _lock:
            closer = any(
                len(root) > len(self.root) and _is_below(path, root)
                for watchers in _owners.values() for root in watchers
            )
        if not closer:
            for event in _events(change, path):
                self.dispatch(event)


_lock = threading.Lock()  # guards the table only
_owners: dict[str, dict[str, _RootWatcher]] = {}
_Watcher: type[_RootWatcher] = _RootWatcher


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
    _MASK = Mask(
        InotifyConstants.IN_CREATE
        | InotifyConstants.IN_DELETE
        | InotifyConstants.IN_MODIFY
        | InotifyConstants.IN_CLOSE_WRITE
        | InotifyConstants.IN_MOVED_FROM
        | InotifyConstants.IN_MOVED_TO
        | InotifyConstants.IN_DELETE_SELF
        | InotifyConstants.IN_ONLYDIR
    )

    class _DirectoryWatcher(_RootWatcher):
        """Watch the directories that are not ignored, each before it is listed."""

        fd: InotifyFD

        def __init__(self, root: str, dispatch: Dispatch) -> None:
            super().__init__(root, dispatch)
            self.paths: dict[WatchDescriptor, str] = {}
            self.watches: dict[str, WatchDescriptor] = {}
            # Another file can get the number of a closed descriptor, so it
            # stays open while events are handled.
            self.handling = threading.Lock()

        def halt(self) -> None:
            self.halted.set()
            with self.handling:
                self.fd.close()
            self.join()

        def follow(self) -> None:
            self.fd = InotifyFD()
            # Closing leaves the descriptors to a read in progress, and
            # watchdog presumes one before the first.
            self.fd._is_reading = False
            try:
                self.add_tree(self.root)
                self.armed.set()
                while not self.halted.is_set():
                    events = self.fd.read_events()
                    with self.handling:
                        for event in events:
                            if self.halted.is_set():
                                break
                            self.fd.handle_event(event)
            finally:
                self.fd.close()

        def add_tree(self, top: str) -> None:
            pending = [top]
            while pending and not self.halted.is_set():
                path = pending.pop()
                if path in self.watches:
                    continue
                # Only the root can be a link: a folder can move and leave one.
                no_link = 0 if path == self.root else InotifyConstants.IN_DONT_FOLLOW
                try:
                    wd = self.fd.add_callback(
                        os.fsencode(path), Mask(_MASK | no_link), self, CallbackId(0),
                    )
                    if wd < 0:  # The one error watchdog does not raise.
                        self.fd.remove_callbacks([(wd, CallbackId(0))])
                        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
                    # A moved directory keeps its descriptor. Its old path goes
                    # before the queued move can remove both.
                    self.watches.pop(self.paths.get(wd, ""), None)
                    self.watches[path] = wd
                    self.paths[wd] = path
                    with os.scandir(path) as entries:
                        pending.extend(
                            entry.path
                            for entry in entries
                            if entry.name not in _PRUNED and entry.is_dir(follow_symlinks=False)
                        )
                except (FileNotFoundError, NotADirectoryError, PermissionError):
                    if path == self.root:
                        raise

        def forget(self, directories: list[str]) -> None:
            removed = [
                (self.watches.pop(path), CallbackId(0))
                for path in directories if path in self.watches
            ]
            for wd, _ in removed:
                del self.paths[wd]
            self.fd.remove_callbacks(removed)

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
            if parent is None:
                return
            name = os.fsdecode(event.name)
            path = os.path.join(parent, name) if name else parent
            if event.is_directory and name in _PRUNED:
                return
            if event.is_directory and name and not event.is_create:
                # The directory watched at this path is not there any more. It
                # can live on, moved or in use, and send no other sign.
                self.forget(
                    [known for known in self.watches if _is_below(known, path)]
                    if event.is_moved_from else [path]
                )
            if event.is_delete or event.is_moved_from or event.is_delete_self:
                change = watchfiles.Change.deleted
            elif event.is_create or event.is_moved_to:
                if event.is_directory:
                    self.add_tree(path)
                change = watchfiles.Change.added
            else:
                change = watchfiles.Change.modified
            self.deliver(change, path)

    _Watcher = _DirectoryWatcher


def register(owner: str, dispatch: Dispatch, roots: Iterable[str]) -> None:
    """Watch *roots* for *owner*, keeping the watchers it already has for them.

    With native directory watches every root is watched on return.

    Raises:
        RuntimeError: if a root cannot be watched.
    """
    wanted = {os.path.abspath(root) for root in roots}
    with _lock:
        watchers = _owners.setdefault(owner, {})
    for root in sorted(wanted - watchers.keys()):
        watcher = _Watcher(root, dispatch)
        watcher.start()
        watcher.armed.wait()
        if watcher.failure is not None:
            raise RuntimeError(f"cannot watch {root}") from watcher.failure
        # Only now does it take changes from the root around it.
        with _lock:
            watchers[root] = watcher
    # Last: a root dropped for the one around it is always watched by either.
    with _lock:
        dropped = [watchers.pop(root) for root in watchers.keys() - wanted]
    for watcher in dropped:
        watcher.halt()


def unregister(owner: str) -> None:
    """Stop watching for *owner*."""
    with _lock:
        watchers = _owners.pop(owner, {})
    for watcher in watchers.values():
        watcher.halt()


def alive(owner: str) -> bool:
    """True while every watcher of *owner* runs."""
    with _lock:
        watchers = list(_owners.get(owner, {}).values())
    return bool(watchers) and all(watcher.is_alive() for watcher in watchers)


def deleted(owner: str) -> list[str]:
    """Roots of *owner* whose folder was deleted while it was watched."""
    with _lock:
        return [
            root for root, watcher in _owners.get(owner, {}).items()
            if isinstance(watcher.failure, FileNotFoundError)
        ]


def watched_roots(owner: str) -> list[str]:
    """Roots currently registered for *owner*."""
    with _lock:
        return sorted(_owners.get(owner, ()))
