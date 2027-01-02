"""Multi-repo watch daemon for code-review-graph.

Reads ``~/.code-review-graph/watch.toml`` to configure which repositories
to watch, then spawns one ``code-review-graph watch`` child process per
repo.  Monitors the config file for live changes (adding/removing repos)
and health-checks child processes, restarting any that die.

No external dependencies beyond Python stdlib — no tmux required.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        tomllib = None  # type: ignore[assignment]

from .constants import crg_home, env_float
from .registry import require_repository

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config file location
# ---------------------------------------------------------------------------

def default_config_path() -> Path:
    """Path to ``watch.toml`` under the per-user state directory."""
    return crg_home() / "watch.toml"


def default_pid_path() -> Path:
    """Path to the daemon PID file."""
    return crg_home() / "daemon.pid"


def default_state_path() -> Path:
    """Path to the persisted daemon state."""
    return crg_home() / "daemon-state.json"


def default_manifest_path() -> Path:
    """Path to the consolidated watch manifest under the per-user state."""
    return crg_home() / "watch-manifest.json"


def default_log_dir() -> Path:
    """Directory for per-repo daemon logs."""
    return crg_home() / "logs"


# These four were module-level constants built from Path.home(). They resolve
# per call now so $CRG_HOME can redirect them: an import-time constant is
# frozen before any caller — a test fixture, a sandboxed run — gets the chance
# to set the variable, which is how the test suite ended up writing into the
# real home directory of whoever ran it.
#
# The PEP 562 shim below keeps the old attribute names working for anything
# that already imported them: both ``daemon.CONFIG_PATH`` and
# ``from …daemon import CONFIG_PATH`` route through ``__getattr__``, and
# ``__dir__`` keeps them visible to introspection. Not covered: ``import *``
# (this module defines no ``__all__``, and adding one would change what the
# star exports for every other name) and static analysers, which cannot see
# dynamic attributes. Both are acceptable — these were never public API, and
# the alternative is deleting the names outright.
_LAZY_PATHS = {
    "CONFIG_PATH": default_config_path,
    "PID_PATH": default_pid_path,
    "STATE_PATH": default_state_path,
}


def __getattr__(name: str) -> Path:
    if name in _LAZY_PATHS:
        return _LAZY_PATHS[name]()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Include the lazy names so ``dir()`` and tab-completion still find them.

    ``__getattr__`` alone covers attribute access and ``from … import X``,
    but names absent from module globals are otherwise invisible to
    ``dir()``, ``from … import *`` and static analysers.
    """
    return sorted(set(globals()) | set(_LAZY_PATHS))


_HEALTH_CHECK_INTERVAL = 30
# Seconds a watcher gets to stop after SIGTERM, and again after SIGKILL.
_CHILD_STOP_GRACE_SECONDS = 5.0
# Longest time until no child is left: both grace periods of a removal that is
# under way, then those of what still runs.
DAEMON_STOP_SECONDS = 4 * _CHILD_STOP_GRACE_SECONDS

# Restarting a watcher costs a full initial update, so a repo that cannot stay
# up must not be restarted every health check forever.  The delay doubles per
# consecutive failure and resets once a watcher has stayed up this long.
_RESTART_BACKOFF_BASE = env_float("CRG_RESTART_BACKOFF", 30.0)
_RESTART_BACKOFF_MAX = env_float("CRG_RESTART_BACKOFF_MAX", 900.0)
_RESTART_HEALTHY_SECONDS = env_float("CRG_RESTART_HEALTHY_AFTER", 600.0)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _WindowsJob:
    """Own watcher processes so Windows cannot orphan them on daemon exit."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        ctypes_api: Any = ctypes
        self._ctypes: Any = ctypes_api
        self._kernel32 = ctypes_api.WinDLL("kernel32", use_last_error=True)
        kernel32 = self._kernel32
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        )
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        class IoCounters(ctypes.Structure):
            _fields_ = [(f"value_{index}", ctypes.c_ulonglong) for index in range(6)]

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("per_process_user_time_limit", ctypes.c_longlong),
                ("per_job_user_time_limit", ctypes.c_longlong),
                ("limit_flags", wintypes.DWORD),
                ("minimum_working_set_size", ctypes.c_size_t),
                ("maximum_working_set_size", ctypes.c_size_t),
                ("active_process_limit", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority_class", wintypes.DWORD),
                ("scheduling_class", wintypes.DWORD),
            ]

        class ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("basic_limit_information", BasicLimitInformation),
                ("io_info", IoCounters),
                ("process_memory_limit", ctypes.c_size_t),
                ("job_memory_limit", ctypes.c_size_t),
                ("peak_process_memory_used", ctypes.c_size_t),
                ("peak_job_memory_used", ctypes.c_size_t),
            ]

        self._handle = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes_api.WinError(ctypes_api.get_last_error())

        limits = ExtendedLimitInformation()
        limits.basic_limit_information.limit_flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            self._handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            error = ctypes_api.get_last_error()
            kernel32.CloseHandle(self._handle)
            raise ctypes_api.WinError(error)

    def assign(self, proc: subprocess.Popen[bytes]) -> None:
        """Assign *proc* to this job before it can outlive the daemon."""
        process_handle = getattr(proc, "_handle", None)
        if process_handle is None:
            raise RuntimeError("Windows subprocess has no process handle")
        if not self._kernel32.AssignProcessToJobObject(self._handle, process_handle):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def close(self) -> None:
        """Release the job; kill-on-close handles abnormal daemon exits."""
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class WatchRepo:
    """A single repository to watch."""

    path: str
    """Resolved absolute path to the repository root."""

    alias: str
    """Short name for this repo (derived from directory name when not specified)."""


    data_dir: str = ""
    """Per-repo graph data dir (rendered as ``CRG_DATA_DIR`` in the watcher env)."""

    recurse_submodules: bool = False
    """Watch with ``CRG_RECURSE_SUBMODULES=1``."""

    embedding: str = ""
    """Per-repo embedding model (rendered as ``CRG_EMBEDDING_MODEL``)."""

    discover_worktrees: bool = False
    """Include live linked Git worktrees in the daemon's desired watchers."""

    activity_ttl_seconds: int = 0
    """Retire idle discovered watchers; zero keeps them running."""


@dataclass(frozen=True)
class _CheckoutActivity:
    head: str
    branch_ref: str | None
    last_active: float
    last_event: float
    idle_stamp: bytes | None = None


def resolved_path(path: str) -> Path:
    """Resolve *path* like ``Path.resolve``, also when it is a loop of links.

    ``Path.resolve`` raises RuntimeError for a loop before Python 3.13.
    """
    return Path(os.path.realpath(os.path.expanduser(path)))


def repository_is_readable(path: str) -> bool:
    """True when *path* is, right now, a repository this process can read."""
    try:
        require_repository(Path(path))
    except (OSError, ValueError):
        return False
    return True


def _warn_once(said: dict[str, str], key: str, message: str) -> None:
    """Log *message* unless it is the last one *said* about *key*."""
    if said.get(key) != message:
        logger.warning("%s", message)
        said[key] = message


def _watch_targets(
    repos: list[WatchRepo],
    activity: dict[str, _CheckoutActivity],
    watched: dict[str, WatchRepo],
    said: dict[str, str],
) -> dict[str, WatchRepo]:
    """Expand opted-in roots without inheriting a parent's database directory.

    A repository whose worktrees Git cannot list keeps those already *watched*.
    """
    from .multi_worktree import MultiWorktreeError, discover_worktrees, worktree_edit_stamp

    targets = {repo.alias: repo for repo in repos}
    roots = {resolved_path(repo.path) for repo in repos}
    discovered: dict[str, _CheckoutActivity] = {}
    now = time.time()
    for repo in repos:
        if not repo.discover_worktrees:
            continue
        if os.environ.get("CRG_DATA_DIR", "").strip():
            raise ValueError("discover_worktrees cannot use a shared CRG_DATA_DIR override")
        try:
            checkouts = discover_worktrees(Path(repo.path))
        except MultiWorktreeError as failure:
            _warn_once(said, f"{repo.alias}/worktrees",
                       f"Worktrees of '{repo.alias}' are unknown now: {failure}")
            for alias, known in watched.items():
                root = Path(known.path)
                if (alias.startswith(f"{repo.alias}-wt-") and alias not in targets
                        and root not in roots):
                    targets[alias] = known
                    roots.add(root)
            discovered.update(
                (alias, state) for alias, state in activity.items()
                if alias.startswith(f"{repo.alias}-wt-")
            )
            continue
        said.pop(f"{repo.alias}/worktrees", None)
        for checkout in checkouts:
            if checkout.root in roots:
                continue
            path = str(checkout.root)
            alias = f"{repo.alias}-wt-{hashlib.sha256(os.fsencode(path)).hexdigest()[:16]}"
            if alias in targets:
                raise ValueError(f"Discovered worktree alias conflicts: {alias}")
            roots.add(checkout.root)
            if repo.activity_ttl_seconds:
                previous = activity.get(alias)
                health = read_watch_health(path) or {}
                raw_event = health.get("last_event_at")
                event = float(raw_event) if isinstance(raw_event, (int, float)) else 0.0
                if not 0 < event <= now:
                    event = 0.0
                if previous is None or (previous.head, previous.branch_ref) != (
                    checkout.head, checkout.branch_ref,
                ):
                    current = _CheckoutActivity(checkout.head, checkout.branch_ref, now, event)
                elif event > previous.last_event:
                    current = replace(
                        previous, last_active=max(previous.last_active, event), last_event=event,
                        idle_stamp=None,
                    )
                else:
                    current = previous
                if now - current.last_active >= repo.activity_ttl_seconds:
                    try:
                        stamp = worktree_edit_stamp(checkout.root)
                    except (MultiWorktreeError, OSError) as failure:
                        # Not known to be idle, so it stays watched.
                        _warn_once(said, f"{alias}/edits",
                                   f"Edits of '{alias}' are unknown now: {failure}")
                        stamp = None
                    else:
                        said.pop(f"{alias}/edits", None)
                    if current.idle_stamp is None:
                        # Keep the observer through one more reconciliation.
                        # Edits after this baseline must survive retirement.
                        current = replace(current, idle_stamp=stamp)
                    elif stamp == current.idle_stamp:
                        discovered[alias] = current
                        continue
                    else:
                        current = replace(current, last_active=now, idle_stamp=None)
                discovered[alias] = current
            targets[alias] = replace(
                repo, path=path, alias=alias, data_dir="", discover_worktrees=False,
                activity_ttl_seconds=0,
            )
    activity.clear()
    activity.update(discovered)
    return targets


def _has_committed_graph(root: Path) -> bool:
    """Check the selected checkout, not merely the shared file's existence."""
    from .graph import GraphStore
    from .incremental import get_db_path
    from .shared_sqlite import UnbuiltCheckoutError, shared_database
    from .tools._common import _graph_is_built

    path = get_db_path(root, read_only=True)
    if not path.is_file():
        return False
    if path != shared_database():
        return True
    try:
        with GraphStore(path, checkout=root, read_only=True) as store:
            return _graph_is_built(store)
    except UnbuiltCheckoutError:
        return False


def _build_command(repo: WatchRepo) -> list[str]:
    """Return the command that builds the graph of *repo*."""
    crg_bin = shutil.which("code-review-graph")
    program = [crg_bin] if crg_bin else [sys.executable, "-m", "code_review_graph"]
    return [*program, "build", "--repo", repo.path]


def watcher_env(repo: WatchRepo) -> dict[str, str]:
    """Build the child environment honoring per-repo overrides."""
    env = dict(os.environ)
    if repo.data_dir:
        env["CRG_DATA_DIR"] = repo.data_dir
    if repo.recurse_submodules:
        env["CRG_RECURSE_SUBMODULES"] = "1"
    if repo.embedding:
        env["CRG_EMBEDDING_MODEL"] = repo.embedding
    return env


@dataclass
class DaemonConfig:
    """Top-level daemon configuration."""

    session_name: str = "crg-watch"
    """Logical daemon name (used in log messages and status output)."""

    log_dir: Path = field(default_factory=default_log_dir)
    """Directory for per-repo log files."""

    repos: list[WatchRepo] = field(default_factory=list)
    """Repositories the daemon watches."""

    consolidate: bool = False
    """Run every repository as threads of one ``watch --manifest`` child.

    Off keeps one ``watch --repo`` process per repository (the historic
    behavior). On shares one interpreter and one set of imported modules
    across the whole watch set. A repository that fails starts again by
    itself; a failure of the process, or of every repository at once, stops
    every watcher.
    """

    memory_budget_mib: int = 0
    """Warn when the watcher family's PSS plus swap exceeds this; 0 disables."""

    def __post_init__(self) -> None:
        """Reject a budget no reader could honor, however it was constructed."""
        if type(self.memory_budget_mib) is not int or self.memory_budget_mib < 0:
            raise ValueError("memory_budget_mib must be a non-negative integer")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_config(path: Path | None = None, *, exclude: Collection[str] = ()) -> DaemonConfig:
    """Load daemon configuration from a TOML file.

    Args:
        path: Explicit config path.  Falls back to :func:`default_config_path`.
        exclude: Entry paths, as written, left out before aliases are resolved.

    Returns:
        A fully-validated :class:`DaemonConfig`.

    Raises:
        RuntimeError: If ``tomllib`` / ``tomli`` is unavailable on Python < 3.11.
    """
    if tomllib is None:
        raise RuntimeError(
            "TOML parsing requires the 'tomli' package on Python < 3.11. "
            "Install it with:  pip install tomli"
        )

    config_path = path or default_config_path()

    if not config_path.exists():
        logger.info("Config file not found at %s — using defaults", config_path)
        return DaemonConfig()

    with open(config_path, "rb") as fh:
        raw: dict[str, Any] = tomllib.load(fh)

    # -- [daemon] section ---------------------------------------------------
    daemon_section: dict[str, Any] = raw.get("daemon", {})
    session_name: str = daemon_section.get("session_name", "crg-watch")
    log_dir = Path(daemon_section.get("log_dir", str(DaemonConfig().log_dir)))
    consolidate = bool(daemon_section.get("consolidate", False))
    memory_budget_mib = daemon_section.get("memory_budget_mib", 0)

    # -- [[repos]] array ----------------------------------------------------
    repos: list[WatchRepo] = []
    by_alias: dict[str, int] = {}
    seen_paths: dict[Path, str] = {}

    for entry in raw.get("repos", []):
        repo_path_str: str = entry.get("path", "")
        if not repo_path_str:
            logger.warning("Skipping repo entry with empty path")
            continue
        if repo_path_str.strip() in exclude:
            continue

        repo_path = resolved_path(repo_path_str)

        try:
            require_repository(repo_path)
        except (OSError, ValueError) as failure:
            # It stays configured: a disk may not be mounted yet.
            logger.warning("Not watched until this is corrected: %s", failure)

        alias: str = entry.get("alias", "") or repo_path.name

        # A duplicated alias resolves to the primary checkout (the one owning
        # its Git directory), never to whichever linked worktree came first.
        replaced = by_alias.get(alias)
        if replaced is not None:
            kept = Path(repos[replaced].path)
            if not os.path.isfile(kept / ".git") or os.path.isfile(repo_path / ".git"):
                logger.warning(
                    "Skipping duplicate alias '%s' for repo %s (kept %s)", alias, repo_path, kept
                )
                continue
            logger.warning(
                "Alias '%s' resolves to primary checkout %s, not linked worktree %s",
                alias, repo_path, kept,
            )
            del seen_paths[kept]

        if repo_path in seen_paths:
            raise ValueError(
                f"Checkout {repo_path} is configured twice: {seen_paths[repo_path]} and {alias}"
            )
        seen_paths[repo_path] = alias
        ttl = entry.get("activity_ttl_seconds", 0)
        if type(ttl) is not int or ttl < 0:
            raise ValueError(f"Invalid activity_ttl_seconds for {alias}: expected non-negative int")
        repo = WatchRepo(
            path=str(repo_path),
            alias=alias,
            data_dir=entry.get("data_dir", ""),
            recurse_submodules=entry.get("recurse_submodules", False),
            embedding=entry.get("embedding", ""),
            discover_worktrees=entry.get("discover_worktrees", False),
            activity_ttl_seconds=ttl,
        )
        if replaced is None:
            by_alias[alias] = len(repos)
            repos.append(repo)
        else:
            repos[replaced] = repo

    return DaemonConfig(
        session_name=session_name,
        log_dir=log_dir,
        repos=repos,
        consolidate=consolidate,
        memory_budget_mib=memory_budget_mib,
    )


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


# TOML basic strings have named escapes for these; everything else in
# the control range must use the \uXXXX form.
_TOML_SHORT_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _toml_str(value: object) -> str:
    """Render *value* as a TOML basic string.

    Backslashes and double quotes are escape characters in TOML basic
    strings, so Windows paths like ``C:\\Users\\x`` must be escaped or
    the file fails to parse on the next load. Control characters
    (U+0000-U+001F, U+007F) are forbidden unescaped by the TOML spec,
    so they are escaped too — ``tomllib`` rejects the file otherwise.
    """
    chars: list[str] = []
    for ch in str(value):
        esc = _TOML_SHORT_ESCAPES.get(ch)
        if esc is not None:
            chars.append(esc)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            chars.append(f"\\u{ord(ch):04X}")
        else:
            chars.append(ch)
    return '"' + "".join(chars) + '"'


def _serialize_toml(config: DaemonConfig) -> str:
    """Serialize a :class:`DaemonConfig` to TOML text.

    ``tomllib`` is read-only, so we build the TOML manually.
    """
    lines: list[str] = [
        "[daemon]",
        f"session_name = {_toml_str(config.session_name)}",
        f"log_dir = {_toml_str(config.log_dir)}",
    ]
    if config.consolidate:
        lines.append("consolidate = true")
    if config.memory_budget_mib:
        lines.append(f"memory_budget_mib = {config.memory_budget_mib}")
    for repo in config.repos:
        lines.append("")
        lines.append("[[repos]]")
        lines.append(f"path = {_toml_str(repo.path)}")
        lines.append(f"alias = {_toml_str(repo.alias)}")
        if repo.data_dir:
            lines.append(f"data_dir = {_toml_str(repo.data_dir)}")
        if repo.recurse_submodules:
            lines.append("recurse_submodules = true")
        if repo.embedding:
            lines.append(f"embedding = {_toml_str(repo.embedding)}")
        if repo.discover_worktrees:
            lines.append("discover_worktrees = true")
        if repo.activity_ttl_seconds:
            lines.append(f"activity_ttl_seconds = {repo.activity_ttl_seconds}")
    lines.append("")  # trailing newline
    return "\n".join(lines)


def save_config(config: DaemonConfig, path: Path | None = None) -> None:
    """Write *config* back to a TOML file.

    Creates parent directories if they do not exist.

    Args:
        config: The daemon configuration to persist.
        path:   Explicit config path.  Falls back to :func:`default_config_path`.
    """
    config_path = path or default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(_serialize_toml(config), encoding="utf-8")
    logger.info("Config saved to %s", config_path)


# ---------------------------------------------------------------------------
# Convenience helpers (used by CLI commands)
# ---------------------------------------------------------------------------


def add_repo_to_config(
    repo_path: str,
    alias: str | None = None,
    config_path: Path | None = None,
) -> DaemonConfig:
    """Add a repository to the daemon config and persist the change.

    Args:
        repo_path:   Path to the repository (will be resolved to absolute).
        alias:       Optional short name.  Derived from dirname if *None*.
        config_path: Explicit config file path.  Falls back to :func:`default_config_path`.

    Returns:
        The updated :class:`DaemonConfig`.

    Raises:
        ValueError: If the path is not a valid repository directory.
    """
    resolved = resolved_path(repo_path)
    require_repository(resolved)

    effective_alias = alias or resolved.name

    config = load_config(config_path)

    # Check for duplicate path or alias
    for existing in config.repos:
        if existing.path == str(resolved):
            logger.warning("Repo %s is already configured — skipping", resolved)
            return config
        if existing.alias == effective_alias:
            raise ValueError(f"Alias '{effective_alias}' is already in use by {existing.path}")

    config.repos.append(WatchRepo(path=str(resolved), alias=effective_alias))
    save_config(config, config_path)
    return config


def remove_repo_from_config(
    path_or_alias: str,
    config_path: Path | None = None,
) -> DaemonConfig:
    """Remove a repository from the daemon config by path or alias.

    Args:
        path_or_alias: Either the absolute/relative repo path or its alias.
        config_path:   Explicit config file path.  Falls back to :func:`default_config_path`.

    Returns:
        The updated :class:`DaemonConfig`.
    """
    config = load_config(config_path)
    resolved = str(resolved_path(path_or_alias))

    original_count = len(config.repos)
    config.repos = [r for r in config.repos if r.path != resolved and r.alias != path_or_alias]

    if len(config.repos) == original_count:
        logger.warning(
            "No repo matching '%s' found in config — nothing removed",
            path_or_alias,
        )
    else:
        save_config(config, config_path)

    return config


# ---------------------------------------------------------------------------
# PID file management
# ---------------------------------------------------------------------------


# A PID on its own is not an identity.  PIDs are recycled, so a stale
# ``daemon.pid`` naming a number the kernel has since handed to something else
# made ``start`` refuse to run and ``stop`` SIGTERM then SIGKILL a stranger.
#
# The identity is an exclusive advisory lock the daemon holds for its whole
# lifetime.  The kernel releases it the instant the process dies — including a
# SIGKILL or an OOM kill, where no cleanup code of ours ever runs — so "the
# lock is free" is proof that our daemon is gone, whatever the PID file says.
# ``flock`` is used rather than ``lockf`` deliberately: flock locks belong to
# the open file description, so probing with a second descriptor cannot
# silently drop a lock this process already holds.
_lock_handles: dict[str, Any] = {}


class DaemonAlreadyRunningError(RuntimeError):
    """A live process already holds the daemon lock, so this one must not run.

    ``is_daemon_running`` is a look, not a claim, and two ``crg-daemon start``
    invocations a millisecond apart both used to pass it.  The lock is the only
    thing that can decide between them, so refusing to start is expressed as an
    exception out of the call that takes it rather than a boolean a caller can
    ignore.
    """

    def __init__(self, pid: int | None, lock_path: Path) -> None:
        self.pid = pid
        self.lock_path = lock_path
        holder = f"PID {pid}" if pid is not None else "an unrecorded PID"
        super().__init__(
            f"another code-review-graph daemon ({holder}) holds {lock_path}"
        )


def daemon_lock_path(path: Path | None = None) -> Path:
    """Companion lock file for a PID file.

    Kept separate so ``daemon.pid`` stays exactly what every other tool
    expects it to be: one integer and nothing else.
    """
    return (path or default_pid_path()).with_suffix(".lock")


def _flock_supported() -> bool:
    return sys.platform != "win32"


def _flock(handle: Any, blocking: bool = False) -> bool:
    """Take an exclusive lock on *handle*. Returns False when it is held."""
    import fcntl

    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        fcntl.flock(handle.fileno(), flags)
    except OSError:
        return False
    return True


def acquire_daemon_lock(path: Path | None = None) -> bool:
    """Claim the daemon lock for this process, and hold it until it exits.

    Returns True when this process owns the lock afterwards (including when it
    already did), False when another live process holds it.  On platforms
    without ``flock`` this is a no-op that reports success, and identity falls
    back to the process command line.
    """
    if not _flock_supported():
        return True
    lock_path = daemon_lock_path(path)
    key = str(lock_path)
    if key in _lock_handles:
        return True
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")  # noqa: SIM115 - held for the process lifetime
    if not _flock(handle):
        handle.close()
        return False
    _lock_handles[key] = handle
    return True


def claim_daemon_lock(path: Path | None = None) -> None:
    """Take the daemon lock, or refuse and name the process that holds it.

    Call this before doing anything a second daemon must not do — forking,
    spawning watchers, writing the PID file.  Under ``flock`` the lock belongs
    to the open file description, so a daemon that forks after claiming keeps
    holding it once the parents exit.

    On Windows ``acquire_daemon_lock`` is a no-op that reports success, so this
    never refuses there and two simultaneous starts are still possible.
    """
    if not acquire_daemon_lock(path):
        raise DaemonAlreadyRunningError(read_pid(path), daemon_lock_path(path))


def release_daemon_lock(path: Path | None = None) -> None:
    """Drop the daemon lock this process holds, if any."""
    handle = _lock_handles.pop(str(daemon_lock_path(path)), None)
    if handle is not None:
        try:
            handle.close()  # closing the description releases the flock
        except OSError:  # pragma: no cover - best-effort cleanup
            pass


def daemon_lock_held(path: Path | None = None) -> bool:
    """True when some live process holds the daemon lock."""
    if not _flock_supported():  # pragma: no cover - POSIX in CI
        return True
    key = str(daemon_lock_path(path))
    if key in _lock_handles:
        return True  # this process is the daemon
    lock_path = daemon_lock_path(path)
    if not lock_path.exists():
        return False
    try:
        probe = open(lock_path, "a+")  # noqa: SIM115 - closed below
    except OSError:  # pragma: no cover - unreadable state dir
        return False
    try:
        if _flock(probe):
            return False  # nobody held it; our probe did, and now releases it
        return True
    finally:
        probe.close()


def _process_command(pid: int) -> str | None:
    """The command line of *pid*, or None when it cannot be determined.

    Windows returns None, and ``_looks_like_our_daemon`` reads that as "keep
    the old behaviour", so none of the PID-identity work below reaches a
    Windows user: there is no ``flock`` to fall back from either, so a PID
    file naming any live process is still adopted there. What that costs is
    written out in :func:`_looks_like_our_daemon`. Closing it needs a real
    command line, which Windows exposes only through WMI or
    ``NtQueryInformationProcess`` — neither is a change to make blind, with no
    Windows machine to test it on.
    """
    if sys.platform == "win32":  # pragma: no cover - POSIX in CI
        return None
    try:
        result = subprocess.run(
            # -ww: never truncate, so a long repository path still matches.
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no ps
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _looks_like_our_daemon(pid: int) -> bool:
    """Fallback identity check for platforms without ``flock``.

    On Windows this always returns True, because ``_process_command`` cannot
    answer there. A Windows user therefore keeps the pre-existing behaviour in
    full: ``crg-daemon status`` reports a daemon whenever ``daemon.pid`` names
    a live process, and ``crg-daemon stop`` signals it, even when the PID was
    recycled and now belongs to something unrelated. For the same reason
    ``claim_daemon_lock`` cannot exclude a second daemon on Windows — see
    :func:`acquire_daemon_lock`.
    """
    command = _process_command(pid)
    if command is None:  # pragma: no cover - cannot tell; keep old behaviour
        return True
    return "crg-daemon" in command or "code_review_graph.daemon" in command


def write_pid(pid: int | None = None, path: Path | None = None) -> None:
    """Claim the daemon lock, then write the current (or given) PID.

    The lock is the exclusion; the PID file is only a label on it.  Discarding
    the result of :func:`acquire_daemon_lock` here meant the new lock could
    identify the daemon but never exclude a second one: two ``crg-daemon
    start`` invocations that both raced past ``is_daemon_running`` each wrote
    the PID file and each went on running, one of them invisible to every
    later ``status`` and ``stop``.

    Raises:
        DaemonAlreadyRunningError: another live process holds the lock. The PID
            file is left exactly as its owner wrote it.
    """
    pid_path = path or default_pid_path()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    claim_daemon_lock(path)
    pid_path.write_text(str(pid or os.getpid()), encoding="utf-8")


def read_pid(path: Path | None = None) -> int | None:
    """Read the daemon PID from disk. Returns None if missing/invalid."""
    pid_path = path or default_pid_path()
    if not pid_path.exists():
        return None
    try:
        return int(pid_path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None


def clear_pid(path: Path | None = None) -> None:
    """Remove the PID file and release the daemon lock."""
    pid_path = path or default_pid_path()
    release_daemon_lock(path)
    try:
        pid_path.unlink(missing_ok=True)
    except OSError:
        pass


# Win32 constants for the OpenProcess-based liveness check (#511).
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5
_WAIT_OBJECT_0 = 0x0
_WAIT_FAILED = 0xFFFFFFFF


def _pid_alive_windows(
    pid: int,
    kernel32: Any,
    get_last_error: Callable[[], int] | None = None,
) -> bool:
    """Win32 PID liveness check via OpenProcess/WaitForSingleObject.

    The access mask must include SYNCHRONIZE: a handle opened with only
    PROCESS_QUERY_LIMITED_INFORMATION cannot be waited on, so
    WaitForSingleObject returns WAIT_FAILED (ERROR_ACCESS_DENIED) and
    every exited process reads as alive.

    The kernel32 interface is injected so tests can drive handle/wait
    outcomes on non-Windows platforms. *get_last_error* defaults to
    ``kernel32.GetLastError``; the real caller passes
    ``ctypes.get_last_error`` (reliable with ``use_last_error=True``).
    """
    if get_last_error is None:
        get_last_error = kernel32.GetLastError
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        # NULL handle: process is dead, or we lack access. ACCESS_DENIED
        # means it exists but is owned by another user — treat as alive.
        return get_last_error() == _ERROR_ACCESS_DENIED
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
        if result == _WAIT_FAILED:
            # The wait itself errored — we cannot prove the process dead,
            # so err alive, consistent with the ACCESS_DENIED branch.
            logger.debug(
                "WaitForSingleObject on PID %d failed (error %d); presuming alive",
                pid,
                get_last_error(),
            )
            return True
        # WAIT_OBJECT_0 means the process handle is signaled (it exited).
        return result != _WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Cross-platform check whether a process with *pid* is running.

    On Windows ``os.kill(pid, 0)`` routes to GenerateConsoleCtrlEvent and
    raises ``OSError`` (WinError 87) for alive PIDs outside the caller's
    console process group (#511), so the Win32 API is used instead.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Explicit prototypes: ctypes otherwise defaults every argument and
        # return value to c_int, which truncates 64-bit HANDLEs and returns
        # WAIT_FAILED as -1 — never equal to the unsigned 0xFFFFFFFF constant.
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        return _pid_alive_windows(pid, kernel32, ctypes.get_last_error)
    try:
        os.kill(pid, 0)  # signal 0 = existence check
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # process exists but owned by another user
    except OSError as exc:
        # Unexpected platform quirk — treat as not alive rather than crash.
        logger.debug("PID %d liveness check failed: %s", pid, exc)
        return False


def is_daemon_running(path: Path | None = None) -> bool:
    """Check whether *our* daemon process is alive.

    A live PID is necessary but not sufficient: PIDs are recycled, and the
    file outlives the process that wrote it.  The daemon holds an exclusive
    lock for its whole lifetime, so a PID file naming a live process that does
    not hold that lock names a stranger, and is cleared rather than adopted.
    Without it, ``stop`` signalled that stranger.
    """
    pid = read_pid(path)
    if pid is None:
        return False
    if not pid_alive(pid):
        clear_pid(path)  # stale PID file — clean up
        return False
    identified = daemon_lock_held(path) if _flock_supported() else _looks_like_our_daemon(pid)
    if identified:
        return True
    logger.info(
        "PID file names live process %d, which is not this daemon "
        "(it holds no daemon lock); treating the file as stale",
        pid,
    )
    clear_pid(path)
    return False


# ---------------------------------------------------------------------------
# Child state persistence (for cross-process status queries)
# ---------------------------------------------------------------------------


def load_state(path: Path | None = None) -> dict[str, Any]:
    """Load persisted child process state from disk.

    Returns a dict mapping alias to ``{"pid": int, "path": str}``.
    Returns an empty dict if the file is missing or corrupt.
    """
    state_path = path or default_state_path()
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]
    except (json.JSONDecodeError, OSError):
        return {}


def _is_pid_alive(pid: int) -> bool:
    """Check whether a process with the given PID is running."""
    return pid_alive(pid)


def _process_memory(pid: int) -> tuple[int, int]:
    """Read a process's resident and swapped bytes, best effort.

    Returns:
        ``(resident, swapped)``; ``(0, 0)`` when procfs is absent or the
        process is gone. This is an observation for the status report, never
        a decision that could fail a run.
    """
    resident = swapped = 0
    try:
        for line in Path(f"/proc/{pid}/status").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            if line.startswith("VmRSS:"):
                resident = int(line.split()[1]) * 1024
            elif line.startswith("VmSwap:"):
                swapped = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return 0, 0
    return resident, swapped


def clear_state(path: Path | None = None) -> None:
    """Remove the persisted child-state file."""
    state_path = path or default_state_path()
    try:
        state_path.unlink(missing_ok=True)
    except OSError:  # pragma: no cover - best-effort cleanup
        pass


def is_our_watcher(pid: int, repo_path: str) -> bool:
    """Is *pid* really a ``code-review-graph watch`` child for *repo_path*?

    Same reasoning as the daemon PID file: signalling a number recorded on
    disk is only safe once something ties that number to the process we mean.
    The command line is that tie, and it is checked first — a health file
    naming a PID proves only that some watcher once had it, and PIDs are
    recycled, so trusting it alone could both block a legitimate start and
    send SIGKILL to a stranger.  The health file is the fallback for platforms
    with no ``ps``, and there only while its heartbeat is still fresh.
    """
    command = _process_command(pid)
    if command is not None:
        return (
            "watch" in command
            and ("code-review-graph" in command or "code_review_graph" in command)
            and repo_path in command
        )
    health = read_watch_health(repo_path)  # pragma: no cover - POSIX in CI
    return (
        isinstance(health, dict)
        and health.get("pid") == pid
        and not health.get("stalled")
    )


def find_orphaned_watchers(
    state_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Watcher children still running with no daemon left to manage them.

    The watchers are plain ``subprocess.Popen`` children in the daemon's
    session, so a SIGKILLed daemon leaves every one of them running.  Nothing
    used to look for them: ``status`` reported "not running" and listed
    nothing while a live watcher kept writing ``graph.db``, and the next
    ``start`` added a second watcher per repository — two writers on one
    database, one of them invisible.
    """
    orphans: list[dict[str, Any]] = []
    for alias, entry in load_state(state_path).items():
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        repo_path = str(entry.get("path") or "")
        if not isinstance(pid, int) or not repo_path:
            continue
        if not _is_pid_alive(pid):
            continue
        if not is_our_watcher(pid, repo_path):
            logger.info(
                "PID %d recorded for '%s' is no longer our watcher; leaving it alone",
                pid,
                alias,
            )
            continue
        orphans.append({"alias": alias, "pid": pid, "path": repo_path})
    return orphans


def reap_orphaned_watchers(
    state_path: Path | None = None,
    *,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    """Terminate every orphaned watcher and forget the state that named them.

    Only called with no daemon running, so every watcher the state names is
    finished by the end of this, including those already dead. Their health
    files go too. A watcher killed outright cannot clear its own, which is every
    watcher on Windows: ``stop`` ends the daemon with ``TerminateProcess`` and the
    Job Object takes the children with it, so no shutdown code runs. A file left
    behind reads as a stalled watcher forever.

    Returns the entries that were signalled, so the caller can report them.
    """
    state = load_state(state_path)
    orphans = find_orphaned_watchers(state_path)
    for orphan in orphans:
        pid = int(orphan["pid"])
        logger.info(
            "Reaping orphaned watcher for '%s' (PID %d)", orphan["alias"], pid
        )
        _signal_until_dead(pid, timeout=timeout)
    # After the signals: a watcher still running could publish again.
    for entry in state.values():
        if isinstance(entry, dict) and entry.get("path"):
            _clear_health_left_by(str(entry["path"]), entry.get("pid"))
    if state:
        clear_state(state_path)
    return orphans


def _clear_health_left_by(repo_path: str, pid: Any) -> None:
    """Drop the health file our watcher on *repo_path* left, not a replacement's.

    Health files are keyed by repository, so a watcher started by hand after
    ours died publishes to the same file. Deleting it would let the next
    ``start`` miss that watcher and launch a second writer on the same database.
    """
    health = read_watch_health(repo_path)
    publisher = health.get("pid") if isinstance(health, dict) else None
    if (
        isinstance(publisher, int)
        and publisher != pid
        and _is_pid_alive(publisher)
        and is_our_watcher(publisher, repo_path)
    ):
        logger.info(
            "Keeping the health file for '%s': live watcher PID %d publishes it",
            repo_path,
            publisher,
        )
        return
    clear_watch_health(repo_path)


def _signal_until_dead(pid: int, *, timeout: float = 5.0) -> bool:
    """SIGTERM, then SIGKILL, then confirm. Returns True when the PID is gone."""
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:  # pragma: no cover - another user's process
            logger.warning("Not permitted to signal PID %d", pid)
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not _is_pid_alive(pid):
                return True
            time.sleep(0.1)
    return not _is_pid_alive(pid)


# ---------------------------------------------------------------------------
# Watcher health (written by each watch child, read here)
# ---------------------------------------------------------------------------

# A watcher whose observer thread died keeps its process alive, so ``poll()``
# alone reports it healthy forever.  Each watch child publishes its observer
# state and last-event time here instead; anything older than this is a stall.
# See: #811.
_WATCH_HEALTH_STALE_SECONDS = env_float("CRG_WATCH_HEALTH_STALE", 90.0)


def watch_health_dir() -> Path:
    """Directory holding one health file per watched repository."""
    return crg_home() / "watch-health"


def watch_health_path(repo_root: str | Path) -> Path:
    """Health file for *repo_root*.

    Keyed by the real path so the watch child and the daemon agree even when
    one of them was handed a symlinked or relative path.  Deliberately free of
    heavy imports: ``crg-daemon status`` must stay instant.
    """
    key = os.path.realpath(os.path.expanduser(str(repo_root)))
    digest = hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return watch_health_dir() / f"{digest}.json"


def read_watch_health(
    repo_root: str | Path,
    *,
    stale_after: float = _WATCH_HEALTH_STALE_SECONDS,
) -> dict[str, Any] | None:
    """Read a watcher's published health, or None when it never published any.

    The returned dict gains ``age`` (seconds since the last heartbeat) and
    ``stalled`` (observer reported dead, or heartbeat too old).
    """
    try:
        raw = watch_health_path(repo_root).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    updated_at = data.get("updated_at")
    age = time.time() - updated_at if isinstance(updated_at, (int, float)) else None
    data["age"] = age
    data["stalled"] = data.get("observer_alive") is False or (
        age is not None and age > stale_after
    )
    return data


def clear_watch_health(repo_root: str | Path) -> None:
    """Drop a watcher's health file (the daemon reaped or dropped the child)."""
    try:
        watch_health_path(repo_root).unlink(missing_ok=True)
    except OSError:  # pragma: no cover - best-effort cleanup
        pass


def watcher_status(alive: bool, health: dict[str, Any] | None) -> str:
    """Summarise one watcher: ``dead``, ``failed``, ``stalled``, ``unknown`` or ``ok``."""
    if not alive:
        return "dead"
    if health is None:
        return "unknown"
    if health.get("phase") == "failed":
        return "failed"
    if health.get("stalled"):
        return "stalled"
    return "ok"


def _health_fields(repo_path: str, alive: bool) -> dict[str, Any]:
    """Watcher-health columns for one repo entry in :meth:`WatchDaemon.status`."""
    health = read_watch_health(repo_path)
    return {
        "watcher": watcher_status(alive, health),
        "observer_alive": None if health is None else health.get("observer_alive"),
        "last_event_at": None if health is None else health.get("last_event_at"),
        "health_age": None if health is None else health.get("age"),
        "phase": None if health is None else health.get("phase"),
    }


# ---------------------------------------------------------------------------
# ConfigWatcher — monitors config file for live changes
# ---------------------------------------------------------------------------


class ConfigWatcher:
    """Watches the daemon config file for changes and triggers reconciliation."""

    def __init__(
        self,
        config_path: Path,
        callback: Callable[[], None],
    ) -> None:
        self._config_path = config_path
        self._callback = callback
        self._observer: Any = None

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Begin watching the config file through kernel file notification.

        There is no polling fallback: a host without a native watchdog backend,
        or one whose notification limit is exhausted, fails here loudly.

        Raises:
            RuntimeError: if watchdog only offers its polling observer.
        """
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
        from watchdog.observers.polling import PollingObserver

        watcher = self

        class _Handler(FileSystemEventHandler):
            def on_modified(self, event: Any) -> None:
                if resolved_path(event.src_path) == resolved_path(str(watcher._config_path)):
                    watcher._on_config_changed()

            on_created = on_deleted = on_modified

            def on_moved(self, event: Any) -> None:
                if any(
                    resolved_path(path) == resolved_path(str(watcher._config_path))
                    for path in (event.src_path, event.dest_path)
                ):
                    watcher._on_config_changed()

        observer = Observer()
        if isinstance(observer, PollingObserver):
            raise RuntimeError(
                "watchdog has no kernel notification backend on this host and "
                "polling is not supported: install a watchdog build whose native "
                "observer loads here and run on a filesystem that emits native events"
            )
        observer.schedule(_Handler(), str(self._config_path.parent), recursive=False)
        observer.daemon = True
        observer.start()
        self._observer = observer
        logger.info("Config watcher started (kernel events) for %s", self._config_path)

    def is_alive(self) -> bool:
        """Whether the kernel notification observer is still running."""
        return self._observer is not None and bool(self._observer.is_alive())

    def stop(self) -> None:
        """Stop watching the config file."""
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=5)
            self._observer = None

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _on_config_changed(self) -> None:
        """Handle a detected config file modification."""
        logger.info("Config file changed, triggering reconciliation")
        try:
            self._callback()
        except Exception:
            logger.exception("Error during config-change reconciliation")


# ---------------------------------------------------------------------------
# WatchDaemon — manages child processes for multi-repo watching
# ---------------------------------------------------------------------------


class WatchDaemon:
    """Manages child processes for multi-repo file watching.

    Each watched repository gets a ``code-review-graph watch`` child process
    managed via :mod:`subprocess`.  No external tools (tmux, screen, etc.)
    are required.
    """

    def __init__(
        self,
        config: DaemonConfig | None = None,
        config_path: Path | None = None,
    ) -> None:
        self._config: DaemonConfig = config or load_config(config_path)
        self._config_path: Path = config_path or default_config_path()
        self._state_path: Path = default_state_path()
        self._children: dict[str, subprocess.Popen[bytes]] = {}
        self._manifest_child: subprocess.Popen[bytes] | None = None
        self._manifest_path: Path = default_manifest_path()
        # When each checkout built without a seed may be built again.
        self._unseeded: dict[str, float] = {}
        self._unseeded_build: tuple[str, subprocess.Popen[bytes]] | None = None
        self._first_build: tuple[str, subprocess.Popen[bytes]] | None = None
        self._current_repos: dict[str, WatchRepo] = {}
        self._checkout_activity: dict[str, _CheckoutActivity] = {}
        self._config_watcher: ConfigWatcher | None = None
        self._health_threads: list[threading.Thread] = []
        self._health_stop: threading.Event = threading.Event()
        # What the log already says of a repository, so no check repeats it.
        self._said: dict[str, str] = {}
        self._lock: threading.Lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        # Repositories that wait for their first build, the one being built, and
        # the lock of the only thread that builds them.
        self._pending: dict[str, WatchRepo] = {}
        self._building: WatchRepo | None = None
        self._build_lock = threading.Lock()
        self._builder: threading.Thread | None = None
        self._restarts: dict[str, dict[str, float]] = {}
        self._windows_job: _WindowsJob | None = (
            _WindowsJob() if sys.platform == "win32" else None
        )

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Watch every configured repo, and keep the watchers alive."""
        logger.info("Starting daemon '%s'", self._config.session_name)
        self.start_config_watcher()
        self.start_health_checker()
        # A signal ends the main thread wherever it is, also between the start of
        # a child and its record, which `stop` reads. So another thread does both.
        pool = ThreadPoolExecutor(1, thread_name_prefix="first-reconcile")
        first = pool.submit(self.reconcile)
        pool.shutdown(wait=False)
        first.result()
        msg = f"Daemon started — watching {len(self._current_repos)} repo(s)"
        logger.info(msg)
        print(msg)  # noqa: T201

    def stop(self) -> None:
        """Stop every child process, then the threads."""
        # From here on, no thread starts a child.
        self._health_stop.set()
        try:
            with self._lock:
                self._stop_everything()
                self._clear_state()
            clear_pid()
            logger.info("Daemon stopped")
        finally:
            self.stop_config_watcher()
            self.stop_health_checker()
            if self._windows_job is not None:
                self._windows_job.close()

    def _admit(
        self, targets: dict[str, WatchRepo]
    ) -> tuple[dict[str, WatchRepo], list[WatchRepo]]:
        """Register what is new in *targets*.

        A repository that is missing or unreadable now, or whose graph cannot be
        opened, is left out and tried again later: it must not keep the others
        from being watched. A failure of the registry or of the shared database
        is common to every repository, so it is raised.

        Returns:
            The targets that can be watched, and those that need a first build.
        """
        from .errors import CodeReviewGraphError
        from .registry import Registry
        from .shared_sqlite import shared_database
        from .watch_set import stops_every_watcher

        registry = Registry()
        admitted: dict[str, WatchRepo] = {}
        unbuilt: list[WatchRepo] = []
        for alias, repo in targets.items():
            new = repo != self._current_repos.get(alias)
            refusal: Exception | None = None
            try:
                require_repository(Path(repo.path))
            except (OSError, ValueError) as failure:
                refusal = failure
            else:
                if new:
                    registry.register(repo.path, alias=alias, data_dir=repo.data_dir or None)
                    try:
                        if self._needs_initial_build(repo):
                            unbuilt.append(repo)
                    except (CodeReviewGraphError, OSError, ValueError) as failure:
                        if stops_every_watcher(failure, shared_database()):
                            raise
                        refusal = failure
            if refusal is None:
                self._said.pop(alias, None)
                admitted[alias] = repo
            else:
                _warn_once(self._said, alias, f"'{alias}' cannot be watched now: {refusal}")
        return admitted, unbuilt

    def reconcile(self, new_config: DaemonConfig | None = None) -> None:
        """Serialize configuration reloads and periodic worktree discovery."""
        with self._reconcile_lock:
            if not self._health_stop.is_set():
                self._reconcile(new_config)
        self._build_pending()

    def _build_pending(self) -> None:
        """Build and then watch each repository that waits for its first graph.

        One thread builds at a time, outside the reconcile lock, so another
        reconciliation still watches what comes back during a build.
        """
        while (
            self._pending
            and not self._health_stop.is_set()
            and self._build_lock.acquire(blocking=False)
        ):
            try:
                self._builder = threading.current_thread()
                while not self._health_stop.is_set():
                    with self._reconcile_lock:
                        alias = next(iter(self._pending), None)
                        if alias is None:
                            break
                        repo = self._building = self._pending.pop(alias)
                    superseded = False
                    try:
                        self._initial_build(repo)
                    finally:
                        # Also when it cannot start, so the next pass retries.
                        with self._reconcile_lock:
                            # A change of mode or of configuration can supersede it.
                            superseded = self._building is not repo
                            if not superseded:
                                self._building = None
                    if superseded:
                        continue
                    with self._reconcile_lock:
                        targets = _watch_targets(
                            self._config.repos,
                            self._checkout_activity,
                            self._current_repos,
                            self._said,
                        )
                        if targets.get(repo.alias) == repo:
                            self._watch({**self._current_repos, repo.alias: repo})
            finally:
                self._builder = None
                self._build_lock.release()

    def _reconcile(self, new_config: DaemonConfig | None) -> None:
        """Reconcile running watchers with the (possibly updated) config.

        Child processes are started, stopped, or restarted to match the
        desired state.  New repos are registered in the central registry
        and their graphs are built automatically.
        """
        watched = self._current_repos
        if new_config is not None:
            self._said.clear()
            with self._lock:
                if new_config.consolidate != self._config.consolidate:
                    # Both modes watch every repository, so the old one ends
                    # before a health check can see the new one.
                    self._stop_everything()
                self._config = new_config

        desired, unbuilt = self._admit(
            _watch_targets(self._config.repos, self._checkout_activity, watched, self._said)
        )
        for repo in unbuilt:
            del desired[repo.alias]
        # A first build can take an hour, so ``_build_pending`` runs it after all
        # the others are watched. The one that runs is neither watched nor queued.
        self._pending = {repo.alias: repo for repo in unbuilt}
        if self._building is not None:
            alias = self._building.alias
            for waiting in (desired, self._pending):
                if waiting.get(alias) == self._building:
                    del waiting[alias]
        self._watch(desired)

    def _watch(self, desired: dict[str, WatchRepo]) -> None:
        """Make the running watchers those of *desired*, and no others."""
        with self._lock:
            if self._health_stop.is_set():
                return
            current = self._current_repos
            added = desired.keys() - current.keys()
            removed = current.keys() - desired.keys()
            updated = {
                alias for alias in desired.keys() & current.keys()
                if desired[alias] != current[alias]
            }
            changed = bool(added or removed or updated)
            if self._config.consolidate:
                # The child adopts a new manifest on its own.
                for alias in removed:
                    clear_watch_health(current[alias].path)
                if changed or not self._manifest_path.is_file():
                    self._write_watch_manifest(desired)
                    self._current_repos = dict(desired)
                # Only the health check applies the delay of a restart.
                if self._manifest_child is None and "__manifest__" not in self._restarts:
                    self._start_manifest_watcher()
            elif changed:
                ended = {
                    alias: self._children[alias]
                    for alias in removed | updated if alias in self._children
                }
                self._stop_children(ended)
                for alias in ended:
                    del self._children[alias]
                for alias in removed:
                    self._restarts.pop(alias, None)
                # The health check starts those that cannot start now.
                self._current_repos = dict(desired)
                for alias, repo in desired.items():
                    if alias in added or alias in updated:
                        self._start_watcher(repo)
            else:
                return
            # Persist under the child lock so shutdown cannot clear the state
            # and then have an in-flight reconciliation recreate it.
            self._save_state()
        if changed:
            logger.info(
                "Reconcile complete — added: %d, removed: %d, updated: %d",
                len(added),
                len(removed),
                len(updated),
            )

    def status(self) -> dict[str, Any]:
        """Return a summary of daemon state.

        When called from the daemon process itself, uses the in-memory
        ``_children`` dict.  When called from a separate process (e.g. the
        CLI ``status`` command), falls back to the persisted state file and
        checks liveness via ``os.kill(pid, 0)``.

        A live process is not the same as a working watcher, so every entry
        also carries the watcher health the child publishes: ``watcher``
        (ok/failed/stalled/unknown/dead), ``observer_alive`` and ``last_event_at``.
        """
        repos: list[dict[str, Any]] = []
        with self._lock:
            if self._children:
                # In-process: we have live Popen handles
                for alias, repo in self._current_repos.items():
                    proc = self._children.get(alias)
                    alive = proc is not None and proc.poll() is None
                    resident, swapped = (
                        _process_memory(proc.pid) if proc is not None else (0, 0)
                    )
                    repos.append(
                        {
                            "alias": alias,
                            "path": repo.path,
                            "alive": alive,
                            "pid": proc.pid if proc is not None else None,
                            "restarts": self.restart_count(alias),
                            "rss_bytes": resident,
                            "swap_bytes": swapped,
                            **_health_fields(repo.path, alive),
                        }
                    )
            elif self._manifest_child is not None:
                # In-process consolidated mode: one child covers every repo.
                alive = self._manifest_child.poll() is None
                resident, swapped = _process_memory(self._manifest_child.pid)
                for alias, repo in self._current_repos.items():
                    repos.append(
                        {
                            "alias": alias,
                            "path": repo.path,
                            "alive": alive,
                            "pid": self._manifest_child.pid,
                            "restarts": self.restart_count("__manifest__"),
                            "rss_bytes": resident,
                            "swap_bytes": swapped,
                            **_health_fields(repo.path, alive),
                        }
                    )
            else:
                # Cross-process: read persisted state from disk. One PID can
                # cover several rows (the manifest child), so measure each once.
                state = load_state(self._state_path)
                measured: dict[int, tuple[int, int]] = {}
                for repo in self._config.repos:
                    entry = state.get(repo.alias, {})
                    pid: int | None = entry.get("pid")
                    alive = pid is not None and _is_pid_alive(pid)
                    if pid is None:
                        resident, swapped = 0, 0
                    else:
                        if pid not in measured:
                            measured[pid] = _process_memory(pid)
                        resident, swapped = measured[pid]
                    repos.append(
                        {
                            "alias": repo.alias,
                            "path": repo.path,
                            "alive": alive,
                            "pid": pid,
                            "restarts": self.restart_count(repo.alias),
                            "rss_bytes": resident,
                            "swap_bytes": swapped,
                            **_health_fields(repo.path, alive),
                        }
                    )
        resident = sum(row["rss_bytes"] for row in repos)
        swapped = sum(row["swap_bytes"] for row in repos)
        budget = self._config.memory_budget_mib * 1024 * 1024
        return {
            "session_name": self._config.session_name,
            "running": True,
            "repos": repos,
            "memory": {
                "rss_bytes": resident,
                "swap_bytes": swapped,
                "total_bytes": resident + swapped,
                "budget_bytes": budget,
                "over_budget": budget > 0 and resident + swapped > budget,
            },
        }

    # ------------------------------------------------------------------
    # Config watching
    # ------------------------------------------------------------------

    def start_config_watcher(self) -> None:
        """Begin watching the config file for live edits."""
        self._config_watcher = ConfigWatcher(
            config_path=self._config_path,
            callback=self._on_config_change,
        )
        self._config_watcher.start()

    def _on_config_change(self) -> None:
        """Reload configuration and reconcile running watchers."""
        try:
            new_config = load_config(self._config_path)
        except Exception:
            logger.warning(
                "Failed to parse config file — keeping last good config",
                exc_info=True,
            )
            return
        self.reconcile(new_config)

    def stop_config_watcher(self) -> None:
        """Stop the config file watcher if running."""
        if self._config_watcher is not None:
            self._config_watcher.stop()
            self._config_watcher = None

    # ------------------------------------------------------------------
    # Health checking
    # ------------------------------------------------------------------

    def start_health_checker(self) -> None:
        """Start the threads that check the watchers and the configured repositories."""
        self._health_stop = threading.Event()
        self._health_threads = [
            threading.Thread(target=target, daemon=True, name=name)
            for target, name in (
                (self._health_loop, "health-checker"),
                (self._reconcile_loop, "repository-checker"),
            )
        ]
        for thread in self._health_threads:
            thread.start()
        logger.info(
            "Health checker started (interval=%ds)",
            _HEALTH_CHECK_INTERVAL,
        )

    def stop_health_checker(self) -> None:
        """Stop both threads."""
        self._health_stop.set()
        deadline = time.monotonic() + 5
        for thread in self._health_threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self._health_threads = []

    def _health_loop(self) -> None:
        """Periodically check child processes and restart dead ones."""
        while not self._health_stop.is_set():
            self._health_stop.wait(_HEALTH_CHECK_INTERVAL)
            if self._health_stop.is_set():
                break
            try:
                self._check_health()
            except Exception:
                logger.exception("Health check failed")

    def _reconcile_loop(self) -> None:
        """Periodically look for new worktrees and for repositories that come or go.

        Apart from the health check, because a repository that comes back without
        a graph is built here: a watcher that dies meanwhile must not wait for it.
        """
        latest: threading.Thread | None = None
        while not self._health_stop.wait(_HEALTH_CHECK_INTERVAL):
            try:
                # A pass that is stuck holds the next one back; one that builds
                # does not, so each pass has its own thread.
                if latest is not None and latest.is_alive() and latest is not self._builder:
                    continue
                if any(
                    repo.discover_worktrees
                    or repository_is_readable(repo.path) != (repo.alias in self._current_repos)
                    for repo in self._config.repos
                ):
                    latest = threading.Thread(
                        target=self._reconcile_logged, daemon=True, name="reconcile"
                    )
                    latest.start()
            except Exception:
                logger.exception("Periodic reconciliation failed")

    def _reconcile_logged(self) -> None:
        try:
            self.reconcile()
        except Exception:
            logger.exception("Periodic reconciliation failed")

    def _record_death(self, alias: str) -> None:
        """Forget earlier failures when the watcher that just died ran long enough.

        Called when a death is first seen: the time until the next restart is
        waiting, not uptime, and must not make a failing watcher look healthy.
        """
        state = self._restarts.setdefault(alias, {"count": 0, "next_attempt": 0.0})
        started_at = state.pop("started_at", None)
        if started_at is not None and time.monotonic() - started_at >= _RESTART_HEALTHY_SECONDS:
            state["count"] = 0

    def _restart_delay(self, alias: str) -> float:
        """Seconds to wait before the next restart of *alias*.

        A watcher that keeps dying — a broken repo, an unreadable database —
        used to be restarted every 30s forever, each attempt paying for a full
        initial update.  The delay doubles per failure and resets once a
        watcher has stayed up long enough to count as healthy.
        """
        state = self._restarts.setdefault(alias, {"count": 0, "next_attempt": 0.0})
        state["count"] = int(state["count"]) + 1
        delay = min(
            _RESTART_BACKOFF_BASE * (2 ** (state["count"] - 1)),
            _RESTART_BACKOFF_MAX,
        )
        return float(delay)

    def restart_count(self, alias: str) -> int:
        """How many times *alias* has been restarted since it was last healthy."""
        return int(self._restarts.get(alias, {}).get("count", 0))

    def _check_manifest_health(self) -> None:
        """Restart the manifest child when dead; report stalled repositories."""
        proc = self._manifest_child
        if proc is None and "__manifest__" not in self._restarts:
            return  # The reconciliation that is under way starts the first one.
        # A checkout can be deleted or restored with no config change.
        self._write_watch_manifest(self._current_repos)
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self._record_death("__manifest__")
            self._manifest_child = None
            now = time.monotonic()
            state = self._restarts.setdefault("__manifest__", {"count": 0, "next_attempt": 0.0})
            if now >= float(state.get("next_attempt", 0.0)):
                delay = self._restart_delay("__manifest__")
                state["next_attempt"] = now + delay
                logger.warning(
                    "Manifest watcher is dead — restarting (attempt %d, "
                    "next retry no sooner than %.0fs)",
                    self.restart_count("__manifest__"),
                    delay,
                )
                self._start_manifest_watcher()
                self._save_state()
        else:
            self._build_unseeded()
        for alias, repo in self._current_repos.items():
            health = read_watch_health(repo.path)
            # The child logs each failure it retries.
            if health is not None and watcher_status(True, health) == "stalled":
                age = health.get("age")
                logger.warning(
                    "Watcher for '%s' is running but stalled "
                    "(observer_alive=%s, last heartbeat %s) — "
                    "the graph is not being updated",
                    alias,
                    health.get("observer_alive"),
                    f"{age:.0f}s ago" if isinstance(age, (int, float)) else "unknown",
                )

    def _build_unseeded(self) -> None:
        """Build each checkout that the manifest child cannot seed.

        The child never builds from source a project that the shared database
        already knows. These builds run beside it, one at a time. Updates and
        startups of the other checkouts wait while a build writes. A failed
        build is retried after the delay of a watcher that keeps dying.
        """
        phases = {
            repo.path: (read_watch_health(repo.path) or {}).get("phase")
            for repo in self._current_repos.values() if os.path.isdir(repo.path)
        }
        # A checkout that was deleted, or watched, needs a new build when it
        # waits again. Other phases also come between two failed seeds.
        for path in [
            path for path in self._unseeded if phases.get(path, "watching") == "watching"
        ]:
            del self._unseeded[path]
            self._restarts.pop(path, None)
        now = time.monotonic()
        if self._unseeded_build is not None:
            path, build = self._unseeded_build
            if build.poll() is None:
                return
            self._unseeded_build = None
            if build.returncode != 0 and path in self._unseeded:
                delay = self._restart_delay(path)
                self._unseeded[path] = now + delay
                logger.warning("Build of %s failed (rc=%d); next attempt no sooner than %.0fs",
                               path, build.returncode, delay)
        # The longest due goes first, so failing builds never hold back a new one.
        repo = min((
            repo for repo in self._current_repos.values()
            if phases.get(repo.path) == "waiting-for-seed"
            and now >= self._unseeded.get(repo.path, 0.0)
        ), key=lambda repo: self._unseeded.get(repo.path, 0.0), default=None)
        if repo is None:
            return
        self._unseeded_build = repo.path, self._spawn_build(repo)
        self._unseeded[repo.path] = float("inf")
        logger.info("No peer can seed '%s'; building it from source", repo.alias)

    def _check_health(self) -> None:
        """Check each watcher child and restart if dead.

        A watcher that died takes the process with it and is restarted here,
        with exponential backoff so a repo that cannot start does not burn a
        full initial update every 30s.  One that is merely stalled — observer
        threads gone, heartbeat frozen — is reported, not restarted: the child
        exits on its own when it detects that, and restarting on a stale
        heartbeat alone risks a restart loop.
        """
        restarted = False
        with self._lock:
            if self._health_stop.is_set():
                return
            if self._config.consolidate:
                self._check_manifest_health()
                return
            for alias, repo in list(self._current_repos.items()):
                proc = self._children.get(alias)
                if proc is None or proc.poll() is not None:
                    if proc is not None:
                        self._record_death(alias)
                    self._children.pop(alias, None)
                    if self._existing_watcher(repo) is not None:
                        continue
                    state = self._restarts.get(alias, {})
                    now = time.monotonic()
                    if now < float(state.get("next_attempt", 0.0)):
                        logger.debug(
                            "Watcher for '%s' is dead; waiting %.0fs before restart %d",
                            alias,
                            float(state["next_attempt"]) - now,
                            self.restart_count(alias) + 1,
                        )
                        continue
                    delay = self._restart_delay(alias)
                    self._restarts[alias]["next_attempt"] = now + delay
                    logger.warning(
                        "Watcher for '%s' is dead — restarting (attempt %d, "
                        "next retry no sooner than %.0fs)",
                        alias,
                        self.restart_count(alias),
                        delay,
                    )
                    self._start_watcher(repo)
                    restarted = True
                    continue
                health = read_watch_health(repo.path)
                if health is not None and health.get("stalled"):
                    age = health.get("age")
                    logger.warning(
                        "Watcher for '%s' is running but stalled "
                        "(observer_alive=%s, last heartbeat %s) — "
                        "the graph is not being updated",
                        alias,
                        health.get("observer_alive"),
                        f"{age:.0f}s ago" if isinstance(age, (int, float)) else "unknown",
                    )
            if restarted:
                self._save_state()

    # ------------------------------------------------------------------
    # Daemonization
    # ------------------------------------------------------------------

    def daemonize(self) -> None:
        """Fork to background using the double-fork pattern.

        Redirects stdout/stderr to the daemon log file.  Writes PID file.
        Sets up SIGTERM handler for graceful shutdown.

        On Windows, forking is not supported — the daemon runs in the
        foreground and a warning is logged.
        """
        if sys.platform == "win32":
            logger.warning("Forking is not supported on Windows — running in foreground")
            write_pid()
            self._setup_signal_handlers()
            return

        # First fork
        pid = os.fork()
        if pid > 0:
            # Parent exits
            sys.exit(0)

        # Become session leader
        os.setsid()

        # Second fork (prevent acquiring a controlling terminal)
        pid = os.fork()
        if pid > 0:
            sys.exit(0)

        # Redirect file descriptors
        sys.stdout.flush()
        sys.stderr.flush()

        self._config.log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self._config.log_dir / "daemon.log"

        # Open log file for stdout/stderr
        fd = os.open(
            str(log_file),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o644,
        )
        os.dup2(fd, sys.stdout.fileno())
        os.dup2(fd, sys.stderr.fileno())

        # Redirect stdin from /dev/null
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, sys.stdin.fileno())
        os.close(devnull)
        if fd > 2:
            os.close(fd)

        # Write PID file
        write_pid()

        # Set up signal handlers
        self._setup_signal_handlers()

        logger.info("Daemonized (PID %d)", os.getpid())

    def _setup_signal_handlers(self) -> None:
        """Make SIGTERM, SIGINT and SIGHUP end the main thread, whose caller runs ``stop``.

        The signal can come while this thread holds a lock that ``stop`` needs.
        """

        def _handle_sigterm(signum: int, frame: Any) -> None:
            if self._health_stop.is_set():
                return  # Another signal must not cut the stop short.
            logger.info("Received signal %d — shutting down", signum)
            self._health_stop.set()
            sys.exit(0)

        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGINT, _handle_sigterm)
        if sys.platform != "win32":
            signal.signal(signal.SIGHUP, _handle_sigterm)

    def run_forever(self) -> None:
        """Block forever, keeping the daemon alive.

        The config watcher and health checker run in background threads.
        This method sleeps in the main thread until a signal handler exits.
        """
        while True:
            time.sleep(1)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _save_state(self) -> None:
        """Persist child PIDs and repo paths to disk for cross-process queries.

        Called after any mutation of ``_children`` so that ``status`` commands
        running in a separate process can determine which watchers are alive.
        """
        state: dict[str, dict[str, Any]] = {}
        if self._config.consolidate and self._manifest_child is None:
            # No consolidated child means nothing is running: an old state
            # file would keep reporting live PIDs that no longer exist.
            self._clear_state()
            return
        if self._config.consolidate and self._manifest_child is not None:
            for alias, repo in self._current_repos.items():
                state[alias] = {
                    "pid": self._manifest_child.pid,
                    "path": repo.path,
                    "manifest": True,
                }
        else:
            for alias, proc in self._children.items():
                repo = self._current_repos.get(alias)
                state[alias] = {
                    "pid": proc.pid,
                    "path": repo.path if repo else "",
                }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state), encoding="utf-8")
        except OSError:
            logger.warning("Failed to persist daemon state to %s", self._state_path)

    def _clear_state(self) -> None:
        """Remove the state file from disk."""
        try:
            self._state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _existing_watcher(self, repo: WatchRepo) -> int | None:
        """PID of a live watcher on *repo* that this daemon does not own.

        Two watchers on one repository means two processes writing one
        ``graph.db``.  The usual way to get there was a daemon crash: the
        children survived, ``status`` could not see them, and the next
        ``start`` spawned a full second set.  A watcher publishes its PID in
        its health file, so the check costs one small read.
        """
        health = read_watch_health(repo.path)
        if not isinstance(health, dict):
            return None
        pid = health.get("pid")
        if not isinstance(pid, int) or not _is_pid_alive(pid):
            return None
        mine = self._children.get(repo.alias)
        if mine is not None and mine.pid == pid and mine.poll() is None:
            return None  # our own child, already accounted for
        return pid if is_our_watcher(pid, repo.path) else None

    def _write_watch_manifest(self, targets: dict[str, WatchRepo]) -> None:
        """Publish a changed watch set atomically for ``watch --manifest``.

        A checkout that is missing or unreadable, or that lacks a graph it
        needs, is left out: ``load_manifest`` refuses the whole file for a
        missing one, and the watcher of the others could only fail.
        """
        from .shared_sqlite import shared_database

        shared = shared_database() is not None
        entries = []
        left_out = []
        for repo in sorted(targets.values(), key=lambda item: item.alias):
            data_dir = repo.data_dir or str(Path(repo.path) / ".code-review-graph")
            if os.path.isdir(repo.path) and (
                shared or os.path.isfile(os.path.join(data_dir, "graph.db"))
            ):
                entries.append({"repo": repo.path, "data_dir": data_dir})
            else:
                left_out.append(repo.alias)
        document = json.dumps({"repos": entries}, indent=2) + "\n"
        if (self._manifest_path.is_file()
                and self._manifest_path.read_text(encoding="utf-8") == document):
            return
        if left_out:
            logger.warning("Not watched, checkout or graph is missing or unreadable: %s",
                           ", ".join(left_out))
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._manifest_path.with_suffix(".tmp")
        temporary.write_text(document, encoding="utf-8")
        os.replace(temporary, self._manifest_path)

    def _stop_everything(self) -> None:
        """Stop the watchers and the builds, and forget them; the caller holds the lock.

        Raises:
            TimeoutError: as ``_stop_children`` does. Nothing is forgotten then.
        """
        children = dict(self._children)
        children.update(build for build in (self._first_build, self._unseeded_build) if build)
        if self._manifest_child is not None:
            children["__manifest__"] = self._manifest_child
        self._stop_children(children)
        if self._manifest_child is not None:
            for repo in self._current_repos.values():
                clear_watch_health(repo.path)
        self._children, self._current_repos = {}, {}
        self._manifest_child = self._first_build = self._unseeded_build = None
        self._building = None
        self._unseeded.clear()
        self._restarts.clear()

    def _start_manifest_watcher(self) -> None:
        """Spawn the single ``watch --manifest`` child for the whole set."""
        state = self._restarts.setdefault("__manifest__", {"count": 0, "next_attempt": 0.0})
        # The health a killed child left says nothing about this one.
        for repo in self._current_repos.values():
            clear_watch_health(repo.path)
        crg_bin = shutil.which("code-review-graph")
        if crg_bin:
            command: list[str] = [
                crg_bin,
                "watch",
                "--manifest",
                str(self._manifest_path),
            ]
        else:
            command = [
                sys.executable,
                "-m",
                "code_review_graph",
                "watch",
                "--manifest",
                str(self._manifest_path),
            ]
        log_path = self._config.log_dir / "manifest.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            log_fd = open(log_path, "ab")  # noqa: SIM115
        except OSError:
            logger.exception("Failed to open manifest watcher log %s", log_path)
            self._manifest_child = None
            return
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(self._manifest_path.parent),
                env=dict(os.environ),
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            if self._windows_job is not None:
                self._windows_job.assign(proc)
        except Exception:
            # The health checker owns retrying: a failed spawn is a logged
            # state, never an exception that kills start() or the checker.
            logger.exception("Failed to start manifest watcher")
            if proc is not None and proc.poll() is None:
                proc.kill()
            self._manifest_child = None
            return
        finally:
            log_fd.close()
        self._manifest_child = proc
        state["started_at"] = time.monotonic()
        logger.info(
            "Started manifest watcher (PID %d) for %d repo(s) — log: %s",
            proc.pid,
            len(self._current_repos),
            log_path,
        )

    def _start_watcher(self, repo: WatchRepo) -> None:
        """Spawn a child process running ``code-review-graph watch`` for *repo*."""
        existing = self._existing_watcher(repo)
        if existing is not None:
            logger.warning(
                "A watcher for '%s' is already running (PID %d); not starting a "
                "second one. Run `crg-daemon stop` first if it is an orphan from "
                "a crashed daemon.",
                repo.alias,
                existing,
            )
            return
        if not os.path.isdir(repo.path):
            logger.warning(
                "Not starting a watcher for '%s': its checkout %s is missing",
                repo.alias,
                repo.path,
            )
            return

        self._config.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._config.log_dir / f"{repo.alias}.log"

        crg_bin = shutil.which("code-review-graph")
        if crg_bin:
            cmd: list[str] = [crg_bin, "watch", "--repo", repo.path]
        else:
            cmd = [
                sys.executable,
                "-m",
                "code_review_graph",
                "watch",
                "--repo",
                repo.path,
            ]

        log_fd = open(log_path, "ab")  # noqa: SIM115
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=repo.path,
                env=watcher_env(repo),
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            if self._windows_job is not None:
                self._windows_job.assign(proc)
        except Exception:
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            logger.warning("Watcher '%s' remained alive after SIGKILL", repo.alias)
            except OSError:
                try:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        try:
                            proc.wait(timeout=5)
                        except (subprocess.TimeoutExpired, OSError):
                            logger.warning(
                                "Watcher '%s' did not stop after forced cleanup",
                                repo.alias,
                                exc_info=True,
                            )
                except OSError:
                    logger.warning(
                        "Failed to kill watcher '%s' during startup cleanup",
                        repo.alias,
                        exc_info=True,
                    )
            finally:
                try:
                    log_fd.close()
                except OSError:
                    logger.warning(
                        "Failed to close log file for watcher '%s'",
                        repo.alias,
                        exc_info=True,
                    )
            logger.exception("Failed to start watcher for '%s'", repo.alias)
            return

        # The log fd is inherited by the child; we can close our copy.
        # The child keeps the fd open via its own reference.
        log_fd.close()

        self._children[repo.alias] = proc
        self._restarts.setdefault(repo.alias, {"count": 0, "next_attempt": 0.0})
        self._restarts[repo.alias]["started_at"] = time.monotonic()
        logger.info(
            "Started watcher for '%s' (PID %d) — log: %s",
            repo.alias,
            proc.pid,
            log_path,
        )

    def _stop_children(self, children: dict[str, subprocess.Popen[bytes]]) -> None:
        """End *children* with SIGTERM, then SIGKILL; all of them share each grace period.

        The child clears its own health file on SIGTERM, but a killed or
        already-dead one cannot, and a leftover file reads as a stalled
        watcher forever — so the reaper clears it too, once the child is gone
        and cannot publish another heartbeat. A child that could not be
        stopped keeps its file, and so does a live replacement.

        Raises:
            TimeoutError: when a child still runs; the others have ended.
        """
        left = dict(children)
        for end in ("terminate", "kill"):
            for alias, proc in left.items():
                if proc.poll() is None:
                    logger.info("Stopping '%s' (PID %d): %s", alias, proc.pid, end)
                    try:
                        getattr(proc, end)()
                    except OSError:
                        logger.exception("Failed to signal '%s'", alias)
            deadline = time.monotonic() + _CHILD_STOP_GRACE_SECONDS
            for alias, proc in tuple(left.items()):
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    continue
                del left[alias]
                repo = self._current_repos.get(alias)
                if repo is not None:
                    _clear_health_left_by(repo.path, proc.pid)
        if left:
            raise TimeoutError(f"Still running after SIGKILL: {', '.join(left)}")

    def _needs_initial_build(self, repo: WatchRepo) -> bool:
        """Whether *repo* needs a graph before its watcher can start.

        Over a shared database, the manifest child seeds or builds a cold
        checkout in its own startup queue, and ``_build_unseeded`` covers those
        it refuses. A build here would delay the whole watch set.
        """
        from .shared_sqlite import shared_database

        if self._config.consolidate and shared_database() is not None:
            return False
        return not _has_committed_graph(Path(repo.path)) and self._existing_watcher(repo) is None

    def _initial_build(self, repo: WatchRepo) -> None:
        """Run a one-off graph build for a repo that has no database yet."""
        with self._lock:
            if self._health_stop.is_set():
                return
            build = self._spawn_build(repo)
            self._first_build = repo.path, build
        code = build.wait()
        self._first_build = None
        if code != 0:
            logger.warning("Initial build for '%s' failed (rc=%d)", repo.alias, code)

    def _spawn_build(self, repo: WatchRepo) -> subprocess.Popen[bytes]:
        """Start a build of *repo* that writes to the log of its watcher."""
        log_path = self._config.log_dir / f"{repo.alias}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "ab") as log:
            build = subprocess.Popen(
                _build_command(repo),
                env=watcher_env(repo),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        if self._windows_job is not None:
            self._windows_job.assign(build)
        logger.info("Building the graph of '%s' (PID %d) — log: %s",
                    repo.alias, build.pid, log_path)
        return build
