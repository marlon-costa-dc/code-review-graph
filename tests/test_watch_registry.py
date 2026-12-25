"""One watcher per root, with changes routed by longest prefix."""

from __future__ import annotations

import errno
import os
import queue
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from code_review_graph import watch_registry

_NATIVE = sys.platform == "linux" and sys.version_info >= (3, 11)
native = pytest.mark.skipif(not _NATIVE, reason="needs native directory watches")
either_way = pytest.mark.usefixtures("way_to_watch")


@pytest.fixture(params=["directories", "watchfiles"])
def way_to_watch(request, monkeypatch) -> None:
    """watchfiles is the only one off Linux and on Python 3.10."""
    if request.param == "watchfiles":
        monkeypatch.setattr(watch_registry, "_Watcher", watch_registry._RootWatcher)
    elif not _NATIVE:
        pytest.skip("needs native directory watches")


def _descriptors() -> int:
    return len(os.listdir("/proc/self/fd")) if _NATIVE else 0


@pytest.fixture(autouse=True)
def no_descriptor_left():
    """A process that watches for weeks cannot leak one per change."""
    before = _descriptors()
    yield
    deadline = time.monotonic() + 5  # watchfiles closes its own a little later
    while _descriptors() > before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _descriptors() <= before


def _collector() -> tuple[queue.Queue, watch_registry.Dispatch]:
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


def _wait_until_dead(owner: str) -> None:
    deadline = time.monotonic() + 5
    while watch_registry.alive(owner) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not watch_registry.alive(owner)


@either_way
def test_changes_reach_the_owner_of_the_longest_prefix(tmp_path: Path) -> None:
    outer, inner = tmp_path / "repo", tmp_path / "repo" / "vendored"
    sibling = outer / "vendored_too"
    inner.mkdir(parents=True)
    sibling.mkdir()
    outer_events, outer_dispatch = _collector()
    inner_events, inner_dispatch = _collector()
    watch_registry.register("outer", outer_dispatch, [str(outer)])
    watch_registry.register("inner", inner_dispatch, [str(inner)])
    try:
        time.sleep(0.3)
        (inner / "a.py").write_text("x = 1\n")
        (sibling / "b.py").write_text("y = 1\n")
        assert _wait_for(inner_events, "a.py") is not None
        assert _wait_for(outer_events, "b.py") is not None
        assert _wait_for(outer_events, "a.py", timeout=0.5) is None
        watch_registry.unregister("inner")
        (inner / "c.py").write_text("z = 1\n")
        assert _wait_for(outer_events, "c.py") is not None
    finally:
        watch_registry.unregister("inner")
        watch_registry.unregister("outer")


@either_way
def test_owners_of_one_root_each_get_its_changes(tmp_path: Path) -> None:
    first_events, first_dispatch = _collector()
    second_events, second_dispatch = _collector()
    watch_registry.register("first", first_dispatch, [str(tmp_path)])
    watch_registry.register("second", second_dispatch, [str(tmp_path)])
    try:
        time.sleep(0.3)
        (tmp_path / "a.py").touch()
        assert _wait_for(first_events, "a.py") is not None
        assert _wait_for(second_events, "a.py") is not None
        watch_registry.unregister("second")
        (tmp_path / "b.py").touch()
        assert _wait_for(first_events, "b.py") is not None
    finally:
        watch_registry.unregister("first")
        watch_registry.unregister("second")


@either_way
def test_no_thread_outlives_its_owner(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    threads = threading.active_count()
    for _ in range(3):
        watch_registry.register("owner", lambda event: None, [str(tmp_path / "a")])
        watch_registry.register("owner", lambda event: None, [str(tmp_path / "b")])
        assert watch_registry.alive("owner")
        assert threading.active_count() == threads + 1
        watch_registry.unregister("owner")
        assert not watch_registry.alive("owner")
    assert threading.active_count() == threads


@either_way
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


@either_way
def test_a_deleted_root_ends_its_watcher(tmp_path: Path) -> None:
    """The folder created there again can have the same inode number."""
    root = tmp_path / "repo"
    root.mkdir()
    watch_registry.register("repo", _collector()[1], [str(root)])
    try:
        time.sleep(0.3)
        root.rmdir()
        root.mkdir()
        _wait_until_dead("repo")
    finally:
        watch_registry.unregister("repo")


@either_way
@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_unreadable_directories_do_not_stop_the_watcher(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    root = tmp_path / "repo"
    sealed = [root / "data" / name for name in ("postgres", "redis")]
    for directory in sealed:
        directory.mkdir(parents=True)
        directory.chmod(0)
    events, dispatch = _collector()
    watch_registry.register("sealed", dispatch, [str(root)])
    try:
        time.sleep(0.3)
        (root / "a.py").write_text("x = 1\n")
        assert _wait_for(events, "a.py") is not None
        assert watch_registry.alive("sealed")
    finally:
        watch_registry.unregister("sealed")
        for directory in sealed:
            directory.chmod(0o700)


@either_way
def test_a_failure_stops_only_its_owner(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    events, dispatch = _collector()

    def fail(event: object) -> None:
        raise OSError("events were lost")

    watch_registry.register("first", fail, [str(first)])
    watch_registry.register("second", dispatch, [str(second)])
    try:
        time.sleep(0.3)
        (first / "a.py").touch()
        _wait_until_dead("first")
        assert watch_registry.alive("second")
        (second / "b.py").touch()
        assert _wait_for(events, "b.py") is not None
        watch_registry.unregister("first")
        watch_registry.register("first", dispatch, [str(first)])
        time.sleep(0.3)
        (first / "again.py").touch()
        assert _wait_for(events, "again.py") is not None
    finally:
        watch_registry.unregister("first")
        watch_registry.unregister("second")


@either_way
def test_one_dead_watcher_is_a_dead_owner(tmp_path: Path) -> None:
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()

    def fail(event: object) -> None:
        raise OSError("events were lost")

    watch_registry.register("owner", fail, [str(root) for root in roots])
    try:
        time.sleep(0.3)
        (roots[0] / "a.py").touch()
        _wait_until_dead("owner")
    finally:
        watch_registry.unregister("owner")


@either_way
def test_edits_while_other_owners_come_and_go_reach_the_owner(tmp_path: Path) -> None:
    """Lanes come and go all day; an edit elsewhere must not fall in between."""
    edited, churned = tmp_path / "edited", tmp_path / "churned"
    (edited / "src").mkdir(parents=True)
    churned.mkdir()
    seen: set[str] = set()
    done = threading.Event()

    def churn() -> None:
        while not done.is_set():
            watch_registry.register("churned", lambda event: None, [str(churned)])
            watch_registry.unregister("churned")

    def collect(event) -> None:
        seen.add(str(event.src_path))

    watch_registry.register("edited", collect, [str(edited)])
    time.sleep(0.3)
    changes = threading.Thread(target=churn)
    changes.start()
    written = {str(edited / "src" / f"m{index}.py") for index in range(300)}
    try:
        for number, path in enumerate(sorted(written)):
            if number % 50 == 0:  # the owner's own roots change as well
                own = [str(edited), str(churned)] if number % 100 else [str(edited)]
                watch_registry.register("edited", collect, own)
            Path(path).touch()
            time.sleep(0.001)
    finally:
        done.set()
        changes.join()
    deadline = time.monotonic() + 5
    while written - seen and time.monotonic() < deadline:
        time.sleep(0.05)
    watch_registry.unregister("edited")
    assert written - seen == set()


@native
@pytest.mark.parametrize("mode", [None, 0], ids=["missing", "unreadable"])
def test_a_root_that_cannot_be_watched_is_refused(tmp_path: Path, mode: int | None) -> None:
    """It would otherwise pass for a repository without changes."""
    root = tmp_path / "root"
    if mode is not None:
        if os.geteuid() == 0:
            pytest.skip("root reads every directory")
        root.mkdir(mode=mode)
    with pytest.raises(RuntimeError, match="cannot watch"):
        watch_registry.register("owner", lambda event: None, [str(root)])
    assert not watch_registry.alive("owner")
    watch_registry.unregister("owner")


@native
def test_registration_reports_a_host_limit(tmp_path: Path, monkeypatch) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    watch_registry.register("first", lambda event: None, [str(first)])

    def full(*_args) -> None:
        raise OSError(errno.ENOSPC, "inotify watch limit reached")

    monkeypatch.setattr(watch_registry.InotifyFD, "add_callback", full)
    try:
        with pytest.raises(RuntimeError, match="cannot watch") as refused:
            watch_registry.register("second", lambda event: None, [str(second)])
        assert "watch limit" in str(refused.value.__cause__)
        assert watch_registry.alive("first")
    finally:
        watch_registry.unregister("first")
        watch_registry.unregister("second")


@native
def test_lost_events_stop_the_watcher(tmp_path: Path, monkeypatch) -> None:
    from watchdog.observers.inotify_c import InotifyConstants, InotifyEvent, Mask, WatchDescriptor

    overflow = InotifyEvent(WatchDescriptor(-1), Mask(InotifyConstants.IN_Q_OVERFLOW), 0, b"")
    read_events = watch_registry.InotifyFD.read_events
    monkeypatch.setattr(
        watch_registry.InotifyFD, "read_events", lambda fd: [*read_events(fd), overflow],
    )
    watch_registry.register("owner", lambda event: None, [str(tmp_path)])
    try:
        (tmp_path / "a.py").touch()
        _wait_until_dead("owner")
    finally:
        watch_registry.unregister("owner")


@native
def test_an_owner_can_leave_while_its_events_are_handled(tmp_path: Path) -> None:
    """The descriptor stays open until then; another file can get its number."""
    busy = {name: threading.Event() for name in ("first.py", "a.py")}
    release = {name: threading.Event() for name in busy}
    seen: set[str] = set()

    def dispatch(event) -> None:
        name = os.path.basename(event.src_path)
        seen.add(name)
        if name in busy:
            busy[name].set()
            release[name].wait(5)

    watch_registry.register("owner", dispatch, [str(tmp_path)])
    watching = _descriptors()
    leaving = threading.Thread(target=watch_registry.unregister, args=("owner",))
    try:
        (tmp_path / "first.py").touch()
        assert busy["first.py"].wait(5)
        for name in ("a.py", "b.py", "c.py"):  # all in the next read
            (tmp_path / name).touch()
        release["first.py"].set()
        assert busy["a.py"].wait(5)
        leaving.start()
        leaving.join(0.2)
        assert _descriptors() == watching
    finally:
        for event in release.values():
            event.set()
        leaving.join()
    assert seen == {"first.py", "a.py"}, "nothing is delivered once the owner left"


@native
@pytest.mark.parametrize(("before", "after"), [("", "inner"), ("inner", "")])
def test_a_root_is_watched_while_another_takes_its_place(
    tmp_path: Path, monkeypatch, before: str, after: str,
) -> None:
    inner = tmp_path / "inner"
    inner.mkdir()
    events, dispatch = _collector()
    watch_registry.register("owner", dispatch, [str(tmp_path / before)])
    add_callback = watch_registry.InotifyFD.add_callback
    arrived = []

    def edit_first(*args):
        (inner / "early.py").touch()
        arrived.append(_wait_for(events, "early.py") is not None)
        return add_callback(*args)

    monkeypatch.setattr(watch_registry.InotifyFD, "add_callback", edit_first)
    try:
        watch_registry.register("owner", dispatch, [str(tmp_path / after)])
        assert arrived and all(arrived)
        assert watch_registry.watched_roots("owner") == [str(tmp_path / after)]
    finally:
        watch_registry.unregister("owner")


@native
def test_a_directory_that_takes_the_place_of_a_moved_one_is_watched(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "new" / "sub").mkdir(parents=True)
    events, dispatch = _collector()
    watch_registry.register("owner", dispatch, [str(root)])
    try:
        (root / "pkg").rename(tmp_path / "away")
        (tmp_path / "new").rename(root / "pkg")
        while (event := _wait_for(events, "/pkg")) is not None and event.event_type != "created":
            pass
        assert event is not None
        (root / "pkg" / "sub" / "a.py").touch()
        assert _wait_for(events, "pkg/sub/a.py") is not None
    finally:
        watch_registry.unregister("owner")


@native
def test_a_directory_deleted_while_in_use_is_watched_when_it_is_back(tmp_path: Path) -> None:
    """The kernel says nothing more of the old one until its last user leaves."""
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "new" / "sub").mkdir(parents=True)
    events, dispatch = _collector()
    watch_registry.register("owner", dispatch, [str(tmp_path)])
    in_use = [os.open(tmp_path / name, os.O_RDONLY) for name in ("pkg", "pkg/sub")]
    try:
        shutil.rmtree(tmp_path / "pkg")
        shutil.move(tmp_path / "new", tmp_path / "pkg")
        while (event := _wait_for(events, "/pkg")) is not None and event.event_type != "created":
            pass
        assert event is not None
        for name in ("a.py", "sub/b.py"):
            (tmp_path / "pkg" / name).touch()
            assert _wait_for(events, f"pkg/{name}") is not None
    finally:
        for descriptor in in_use:
            os.close(descriptor)
        watch_registry.unregister("owner")


@native
def test_a_directory_moved_over_an_empty_one_is_watched(tmp_path: Path) -> None:
    (tmp_path / "full" / "sub").mkdir(parents=True)
    (tmp_path / "empty").mkdir()
    events, dispatch = _collector()
    watch_registry.register("owner", dispatch, [str(tmp_path)])
    try:
        (tmp_path / "full").rename(tmp_path / "empty")
        assert _wait_for(events, "/empty") is not None
        for name in ("a.py", "sub/b.py"):
            (tmp_path / "empty" / name).touch()
            assert _wait_for(events, f"empty/{name}") is not None
    finally:
        watch_registry.unregister("owner")


@native
def test_a_walk_follows_what_moved_while_events_wait(tmp_path: Path) -> None:
    """The walk of a new directory sees a move before its event is read."""
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    events, collect = _collector()
    busy, release = threading.Event(), threading.Event()

    def dispatch(event) -> None:
        collect(event)
        busy.set()
        release.wait(5)

    watch_registry.register("owner", dispatch, [str(tmp_path)])
    try:
        (tmp_path / "first.py").touch()
        assert busy.wait(5)
        (tmp_path / "added").mkdir()
        (tmp_path / "pkg").rename(tmp_path / "added" / "moved")
        with pytest.warns(RuntimeWarning, match="already exists for watch"):
            release.set()
            assert _wait_for(events, f"{tmp_path.name}/pkg").event_type == "deleted"
        (tmp_path / "added" / "moved" / "sub" / "a.py").touch()
        assert _wait_for(events, "moved/sub/a.py") is not None
    finally:
        release.set()
        watch_registry.unregister("owner")


@native
def test_a_link_in_the_place_of_a_new_directory_is_not_followed(tmp_path: Path) -> None:
    """Its target would lose its watch with the directory that was there."""
    (tmp_path / "real").mkdir()
    events, collect = _collector()
    busy, release = threading.Event(), threading.Event()

    def dispatch(event) -> None:
        collect(event)
        busy.set()
        release.wait(5)

    watch_registry.register("owner", dispatch, [str(tmp_path)])
    try:
        (tmp_path / "first.py").touch()
        assert busy.wait(5)
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg").rmdir()
        (tmp_path / "pkg").symlink_to(tmp_path / "real")
        (tmp_path / "last.py").touch()
        release.set()
        assert _wait_for(events, "last.py") is not None
        (tmp_path / "real" / "a.py").touch()
        assert _wait_for(events, "real/a.py") is not None
    finally:
        release.set()
        watch_registry.unregister("owner")


@native
def test_a_directory_is_listed_once_it_is_watched(tmp_path: Path, monkeypatch) -> None:
    """What is created before the list is in it; what comes later sends an event."""
    scandir = os.scandir

    def scan(path):
        if path == str(tmp_path):
            (tmp_path / "late").mkdir()
        return scandir(path)

    events, dispatch = _collector()
    monkeypatch.setattr(watch_registry.os, "scandir", scan)
    watch_registry.register("owner", dispatch, [str(tmp_path)])
    try:
        assert _wait_for(events, "late") is not None
    finally:
        watch_registry.unregister("owner")


@either_way
@pytest.mark.parametrize("name", ["repo", "alias"])
def test_a_file_a_link_also_leads_to_keeps_its_own_path(tmp_path: Path, name: str) -> None:
    (tmp_path / "repo" / "app").mkdir(parents=True)
    (tmp_path / "repo" / "app" / "home").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "alias").symlink_to("repo", target_is_directory=True)
    root = tmp_path / name
    events, dispatch = _collector()
    watch_registry.register("linked", dispatch, [str(root)])
    try:
        time.sleep(0.3)
        for path in (root / "app" / "main.py", root / "top.py"):
            path.write_text("x = 1\n")
            assert _wait_for(events, str(path)) is not None
    finally:
        watch_registry.unregister("linked")


@native
def test_directory_registration_prunes_venvs_and_follows_new_subtrees(tmp_path: Path) -> None:
    ignored = tmp_path / ".venv" / "lib" / "site-packages"
    ignored.mkdir(parents=True)
    nested = tmp_path / "src"
    nested.mkdir()
    events, dispatch = _collector()
    watch_registry.register("source", dispatch, [str(tmp_path)])
    try:
        (watcher,) = watch_registry._owners["source"].values()
        assert isinstance(watcher, watch_registry._DirectoryWatcher)
        assert set(watcher.watches) == {str(tmp_path), str(nested)}
        watch_registry.register("inner", dispatch, [str(ignored)])
        (ignored / "seen.py").touch()
        assert _wait_for(events, "site-packages/seen.py") is not None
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
        watch_registry.unregister("inner")
        watch_registry.unregister("source")
