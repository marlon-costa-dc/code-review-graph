"""The daemon owns every process it starts, and each checkout has one watcher.

A real daemon runs a stand-in for the ``code-review-graph`` command, which
records each call and then waits: the tests see which processes are alive, and
no graph is built.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import code_review_graph.daemon as daemon_module
from code_review_graph.daemon import DaemonConfig, WatchDaemon, WatchRepo, load_config, save_config

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in command is a script with a shebang"
)

_COMMAND = """#!{python}
import json, os, signal, sys, time
from pathlib import Path
home = Path({home!r})
if (home / "stalled").exists():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(home / "calls", "a", encoding="utf-8") as calls:
    calls.write(json.dumps([os.getpid(), *sys.argv[1:]]) + "\\n")
while not (sys.argv[1] == "build" and (home / "built").exists()):
    time.sleep(0.02)
(Path(sys.argv[3]) / ".code-review-graph" / "graph.db").touch()
"""


def _until(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


class _Host:
    """The folder of the stand-in command, and what the daemon ran with it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        command = self.bin / "code-review-graph"
        command.write_text(
            _COMMAND.format(python=sys.executable, home=str(root)), encoding="utf-8"
        )
        command.chmod(0o755)

    def repo(self, alias: str, *, graph: bool = True) -> WatchRepo:
        path = self.root / alias
        (path / ".git").mkdir(parents=True)
        (path / ".code-review-graph").mkdir()
        if graph:
            (path / ".code-review-graph" / "graph.db").touch()
        return WatchRepo(path=str(path), alias=alias)

    def config(self, *repos: WatchRepo, consolidate: bool = False) -> DaemonConfig:
        return DaemonConfig(
            log_dir=self.root / "logs", repos=list(repos), consolidate=consolidate
        )

    def daemon(self, config: DaemonConfig) -> WatchDaemon:
        path = self.root / "watch.toml"
        save_config(config, path)
        return WatchDaemon(config=config, config_path=path)

    def running(self, *args: str) -> list[int]:
        """PIDs of the live calls that start with *args*."""
        calls = self.root / "calls"
        if not calls.exists():
            return []
        lines = calls.read_text(encoding="utf-8").splitlines()
        return [
            pid for pid, *call in map(json.loads, lines)
            if tuple(call[:len(args)]) == args and _alive(pid)
        ]

    def watchers(self, repo: WatchRepo) -> int:
        """How many live processes watch *repo*, alone or from the manifest."""
        manifest = daemon_module.default_manifest_path()
        listed = manifest.is_file() and any(
            entry["repo"] == repo.path
            for entry in json.loads(manifest.read_text(encoding="utf-8"))["repos"]
        )
        return len(self.running("watch", "--repo", repo.path)) + (
            len(self.running("watch", "--manifest")) if listed else 0
        )


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        if Path("/proc/self").exists():
            return False
        return daemon_module.pid_alive(pid)
    return state.rpartition(")")[2].split()[0] != "Z"


@pytest.fixture
def host(tmp_path, monkeypatch) -> Iterator[_Host]:
    host = _Host(tmp_path)
    monkeypatch.delenv("CRG_SHARED_DB", raising=False)
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    yield host
    left = host.running()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert left == [], "the test left processes of the daemon"


def test_stop_ends_the_first_build_of_a_repository_that_came_back(host, monkeypatch):
    """Nothing else can stop that build, and it writes the graph for an hour."""
    monkeypatch.setattr(daemon_module, "_HEALTH_CHECK_INTERVAL", 0.05)
    alpha, beta = host.repo("alpha"), host.repo("beta", graph=False)
    away = Path(beta.path).rename(host.root / "away")
    daemon = host.daemon(host.config(alpha, beta))
    daemon.start()
    try:
        away.rename(beta.path)
        _until(lambda: host.running("build", "--repo", beta.path), "the first build")
    finally:
        daemon.stop()
    assert host.running() == []


def test_a_stop_signal_ends_the_first_build_of_the_start(host):
    alpha, beta = host.repo("alpha"), host.repo("beta", graph=False)
    save_config(host.config(alpha, beta))
    with subprocess.Popen(
        [sys.executable, "-m", "code_review_graph.daemon_cli", "start", "--foreground"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            _until(lambda: host.running("build", "--repo", beta.path), "the first build")
        finally:
            process.terminate()
            assert process.wait(timeout=20) == 0
    assert host.running() == []
    assert not daemon_module.default_state_path().exists()


@pytest.mark.parametrize("graph", [False, True])
def test_a_stop_signal_finds_the_child_that_is_starting(host, monkeypatch, graph):
    """It ends the main thread at once, also before a child that runs is recorded."""
    daemon = host.daemon(host.config(host.repo("alpha", graph=graph)))
    spawn, children = subprocess.Popen, []

    def signalled(*args, **kwargs):
        children.append(spawn(*args, **kwargs))
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.2)
        return children[-1]

    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    before = [signal.getsignal(signum) for signum in signals]
    daemon._setup_signal_handlers()
    monkeypatch.setattr(daemon_module.subprocess, "Popen", signalled)
    try:
        with pytest.raises(SystemExit):
            daemon.start()
    finally:
        daemon.stop()
        for signum, handler in zip(signals, before):
            signal.signal(signum, handler)
    assert [child.poll() is None for child in children] == [False]


@pytest.mark.parametrize("operation", ["start", "reconcile"])
@pytest.mark.parametrize("consolidate", [False, True])
def test_a_first_build_does_not_keep_the_others_unwatched(host, operation, consolidate):
    slow, ready = host.repo("a-slow", graph=False), host.repo("ready")
    daemon = host.daemon(host.config(slow, ready, consolidate=consolidate))
    thread = threading.Thread(target=getattr(daemon, operation), daemon=True)
    thread.start()
    try:
        _until(lambda: host.running("build", "--repo", slow.path), "the first build")
        _until(lambda: host.watchers(ready), "the repository that has its graph")
        assert host.watchers(slow) == 0
        (host.root / "built").touch()
        _until(lambda: host.watchers(slow), "the repository that was built")
        thread.join(timeout=20)
        assert not thread.is_alive()
        assert host.watchers(ready) == host.watchers(slow) == 1
    finally:
        daemon.stop()


def test_a_repository_that_comes_back_is_watched_during_a_first_build(host, monkeypatch):
    monkeypatch.setattr(daemon_module, "_HEALTH_CHECK_INTERVAL", 0.05)
    slow, back = host.repo("a-slow", graph=False), host.repo("back")
    away = host.root / "away"
    os.rename(back.path, away)
    daemon = host.daemon(host.config(slow, back))
    thread = threading.Thread(target=daemon.start, daemon=True)
    thread.start()
    try:
        _until(lambda: host.running("build", "--repo", slow.path), "the first build")
        os.rename(away, back.path)
        _until(lambda: host.watchers(back), "the repository that came back")
        assert host.watchers(slow) == 0
        (host.root / "built").touch()
        _until(lambda: host.watchers(slow), "the repository that was built")
        thread.join(timeout=20)
        assert not thread.is_alive()
        assert host.watchers(back) == host.watchers(slow) == 1
    finally:
        daemon.stop()


def test_a_first_build_that_cannot_start_is_tried_again(host, monkeypatch):
    fresh = host.repo("fresh", graph=False)
    daemon = host.daemon(host.config(fresh))
    spawn = daemon._spawn_build
    monkeypatch.setattr(daemon, "_spawn_build", MagicMock(side_effect=OSError("no process")))
    try:
        with pytest.raises(OSError, match="no process"):
            daemon.reconcile()
        monkeypatch.setattr(daemon, "_spawn_build", spawn)
        (host.root / "built").touch()
        daemon.reconcile()
        _until(lambda: host.watchers(fresh) == 1, "the watcher after the retry")
    finally:
        daemon.stop()


@pytest.mark.parametrize("consolidate", [True, False])
@pytest.mark.parametrize("moment", ["admission", "first build"])
def test_a_change_of_mode_never_gives_a_checkout_two_watchers(
    host, monkeypatch, consolidate, moment
):
    """The health check runs beside the change, and reads the mode too."""
    alpha, fresh = host.repo("alpha"), host.repo("fresh", graph=False)
    daemon = host.daemon(host.config(alpha, consolidate=not consolidate))
    daemon.reconcile()
    _until(lambda: host.watchers(alpha) == 1, "the watcher of the first mode")

    reached, go_on = threading.Event(), threading.Event()
    name = {"admission": "_admit", "first build": "_initial_build"}[moment]
    original = getattr(daemon, name)

    def wait_here(*args):
        reached.set()
        go_on.wait(20)
        (host.root / "built").touch()
        return original(*args)

    monkeypatch.setattr(daemon, name, wait_here)
    change = threading.Thread(
        target=daemon.reconcile, args=(host.config(alpha, fresh, consolidate=consolidate),),
        daemon=True,
    )
    change.start()
    try:
        assert reached.wait(20)
        for _ in range(3):
            daemon._check_health()
            time.sleep(0.2)
            assert host.watchers(alpha) <= 1
        go_on.set()
        change.join(timeout=20)
        assert not change.is_alive()
        _until(lambda: host.watchers(alpha) == host.watchers(fresh) == 1, "the second mode")
        daemon._check_health()
        time.sleep(0.2)
        assert host.watchers(alpha) == host.watchers(fresh) == 1
    finally:
        go_on.set()
        daemon.stop()


def test_a_watcher_that_cannot_be_ended_keeps_the_mode(host):
    alpha = host.repo("alpha")
    daemon = host.daemon(host.config(alpha))
    stuck = MagicMock(pid=2**22 + 1, **{
        "poll.return_value": None,
        "wait.side_effect": subprocess.TimeoutExpired("watch", 0),
    })
    daemon._children, daemon._current_repos = {"alpha": stuck}, {"alpha": alpha}
    try:
        with pytest.raises(TimeoutError, match="alpha"):
            daemon.reconcile(host.config(alpha, consolidate=True))
        daemon._check_health()
        assert daemon._children == {"alpha": stuck}
        assert daemon._manifest_child is None

        stuck.configure_mock(**{"poll.return_value": 0, "wait.side_effect": None})
        daemon.reconcile(host.config(alpha, consolidate=True))
        _until(lambda: host.watchers(alpha) == 1, "the second mode")
    finally:
        daemon.stop()


def test_a_watcher_that_fails_to_start_does_not_give_another_a_second(host, monkeypatch):
    alpha, beta = host.repo("alpha"), host.repo("beta")
    daemon = host.daemon(host.config(alpha, beta))
    start, refused = daemon._start_watcher, [beta]

    def refuse_once(repo):
        if repo in refused:
            refused.remove(repo)
            raise OSError("no process is left")
        start(repo)

    monkeypatch.setattr(daemon, "_start_watcher", refuse_once)
    try:
        with pytest.raises(OSError, match="no process is left"):
            daemon.reconcile()
        _until(lambda: host.watchers(alpha), "the watcher that started")
        daemon.reconcile()
        daemon._check_health()
        _until(lambda: host.watchers(beta), "the watcher that was refused")
        time.sleep(0.2)
        assert host.watchers(alpha) == host.watchers(beta) == 1
    finally:
        daemon.stop()


def test_repositories_that_leave_share_the_grace_periods(host, monkeypatch):
    """A closed mount stalls all its watchers, and `stop` waits for the same lock."""
    monkeypatch.setattr(daemon_module, "_CHILD_STOP_GRACE_SECONDS", 1.0)
    (host.root / "stalled").touch()
    repos = [host.repo(alias) for alias in ("alpha", "beta", "gamma", "delta")]
    daemon = host.daemon(host.config(*repos))
    daemon.reconcile()
    try:
        _until(lambda: all(map(host.watchers, repos)), "the watchers")
        started = time.monotonic()
        daemon.reconcile(host.config())
        assert time.monotonic() - started < 2.5
        assert host.running() == []
    finally:
        daemon.stop()


def test_stop_keeps_its_time_when_no_process_can_be_ended(host, monkeypatch):
    """Not even SIGKILL ends a process that waits for a dead disk."""
    clock = [100.0]
    monkeypatch.setattr(daemon_module.time, "monotonic", lambda: clock[0])
    daemon = host.daemon(host.config())

    def child() -> MagicMock:
        def wait(timeout: float) -> None:
            clock[0] += timeout
            raise subprocess.TimeoutExpired("watch", timeout)

        return MagicMock(pid=2**22 + 1, **{"poll.return_value": None, "wait.side_effect": wait})

    children = {alias: child() for alias in ("alpha", "beta", "gamma")}
    daemon._children = dict(children)
    daemon._manifest_child = children["manifest"] = child()
    daemon._unseeded_build = "/delta", child()
    with pytest.raises(TimeoutError, match="alpha, beta, gamma"):
        daemon.stop()
    assert clock[0] - 100.0 <= 2 * daemon_module._CHILD_STOP_GRACE_SECONDS
    for proc in children.values():
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()


def test_a_configured_path_that_is_a_loop_of_links_leaves_the_others_watched(host):
    """Python 3.12 and older raise RuntimeError when they resolve it."""
    ready = host.repo("ready")
    loop = host.root / "loop"
    loop.symlink_to(loop)
    path = host.root / "watch.toml"
    path.write_text(
        "".join(
            f"[[repos]]\npath = {json.dumps(str(repo))}\n" for repo in (loop, ready.path)
        ),
        encoding="utf-8",
    )
    assert [repo.path for repo in load_config(path).repos] == [str(loop), ready.path]
    daemon = WatchDaemon(config=load_config(path), config_path=path)
    daemon.reconcile()
    try:
        _until(lambda: host.watchers(ready), "the other repository")
        assert set(daemon._current_repos) == {"ready"}
    finally:
        daemon.stop()


def test_the_pool_of_a_build_ends_with_it(tmp_path, monkeypatch):
    """SIGKILL leaves the build no time to stop its parse workers."""
    if not Path("/proc/self").exists():
        pytest.skip("reads the process tree from /proc")
    monkeypatch.delenv("CRG_SERIAL_PARSE", raising=False)
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
    monkeypatch.setenv("CRG_PARSE_WORKERS", "2")
    script = (
        "import time\n"
        "from code_review_graph.incremental import _make_executor\n"
        "if __name__ == '__main__':\n"
        "    with _make_executor(2) as pool:\n"
        "        list(pool.map(time.sleep, (0.2, 0.2)))\n"
        "        print(*pool._processes, flush=True)\n"
        "        list(pool.map(time.sleep, (60, 60)))\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, text=True
    ) as build:
        try:
            workers = [int(pid) for pid in build.stdout.readline().split()]
            assert len(workers) == 2 and all(map(_alive, workers))
        finally:
            build.kill()
    try:
        _until(lambda: not any(map(_alive, workers)), "the workers to end")
    finally:
        for pid in filter(_alive, workers):
            os.kill(pid, signal.SIGKILL)
