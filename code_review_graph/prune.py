"""Prune dead registry entries, stale watch entries, and orphaned data dirs.

Reports by default; ``--apply`` performs the removals. Registry and watch
metadata are rewritten in place; data-dir deletion requires ``--data-dirs``
on top of ``--apply`` (epic aihub-3t7yh.3.3).
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from . import shared_artifact_retention, shared_generations, shared_namespaces, shared_vectors
from .constants import env_int
from .daemon import (
    clear_watch_health,
    default_config_path,
    load_config,
    save_config,
)
from .locking import WriteLock
from .registry import Registry
from .shared_sqlite import CheckoutConnection, shared_database, verify_shared_file


@dataclass
class PruneReport:
    """Outcome of one prune pass."""

    removed_registry: list[str] = field(default_factory=list)
    removed_watch: list[str] = field(default_factory=list)
    orphan_data_dirs: list[str] = field(default_factory=list)
    applied: bool = False
    namespaces: str = ""
    vector_retention: str = ""

    def summary(self) -> str:
        mode = "applied" if self.applied else "dry-run"
        return (
            f"prune ({mode}): registry -{len(self.removed_registry)}, "
            f"watch -{len(self.removed_watch)}, "
            f"orphan data dirs {len(self.orphan_data_dirs)}"
            f", {self.namespaces}"
            f"{self.vector_retention}"
        )


def _repo_is_alive(path: str) -> bool:
    repo = Path(path).expanduser()
    if not repo.is_dir():
        return False
    return (
        (repo / ".git").exists()
        or (repo / ".svn").exists()
        or (repo / ".code-review-graph").exists()
    )


def _dead_registry_paths(registry: Registry) -> list[str]:
    """Entries whose repository path or registered graph directory is gone.

    A registered ``data_dir`` that no longer exists makes the entry dead too:
    reads refuse it rather than serve an older checkout-local graph. With
    ``CRG_SHARED_DB`` set every checkout reads the shared database and never
    creates its own directory, so only the repository path decides there.
    """
    shared = shared_database() is not None
    return [
        entry["path"]
        for entry in registry.list_repos()
        if entry.get("path")
        and (
            not _repo_is_alive(entry["path"])
            or (entry.get("data_dir") and not shared and not Path(entry["data_dir"]).is_dir())
        )
    ]


def prune_registry(registry: Registry) -> list[str]:
    """Unregister every dead entry (see :func:`_dead_registry_paths`)."""
    return [path for path in _dead_registry_paths(registry) if registry.unregister(path)]


def _raw_watch_paths(config_path: Path) -> list[str]:
    if not config_path.exists():
        return []
    with open(config_path, "rb") as handle:
        raw = tomllib.load(handle)
    return [
        str(entry.get("path", "")).strip() for entry in raw.get("repos", []) if entry.get("path")
    ]


def prune_watch(config_path: Path | None = None) -> tuple[list[str], list[str]]:
    """Drop dead entries from ``watch.toml``; returns (removed, kept)."""
    config_path = config_path or default_config_path()
    raw_paths = _raw_watch_paths(config_path)
    removed = [p for p in raw_paths if not _repo_is_alive(p)]
    if not removed:
        return [], raw_paths
    alive = [p for p in raw_paths if _repo_is_alive(p)]
    # Dead entries leave before alias resolution, so none shadows a live one.
    save_config(load_config(config_path, exclude=removed), config_path)
    for path in removed:
        try:
            clear_watch_health(path)
        except OSError:
            pass
    return removed, alive


def find_orphan_data_dirs(registry: Registry) -> list[str]:
    """Report registered external data dirs that exist but no longer hold a graph.

    A checkout served by the shared database never creates its own data dir,
    so a registered path that does not exist is not an orphan.
    """
    orphans: list[str] = []
    for entry in registry.list_repos():
        data_dir = entry.get("data_dir")
        if not data_dir:
            continue
        path = Path(data_dir)
        if path.is_dir() and not (path / "graph.db").is_file():
            orphans.append(data_dir)
    return orphans


def remove_orphan_data_dirs(orphans: list[str]) -> list[str]:
    """Delete empty-or-stale external data dirs; returns what was removed."""
    import shutil

    removed: list[str] = []
    for orphan in orphans:
        path = Path(orphan)
        if not path.is_dir():
            continue
        shutil.rmtree(path)
        removed.append(orphan)
    return removed


def _prune_shared_artifacts(
    path: Path,
    *,
    apply: bool,
    compact: bool,
) -> tuple[str, str]:
    def limit(name: str, default: int, ceiling: int | None = None) -> int:
        value = env_int(name, default, strict=True)
        if value < 0 or (ceiling is not None and value > ceiling):
            raise ValueError(f"Invalid retention limit {name}={value}")
        return value

    days = limit("CRG_RETENTION_DAYS", 7)
    percent = limit("CRG_RETENTION_PERCENT", 10, 100)
    mib = limit("CRG_RETENTION_MAX_MIB", 512)
    namespace_days = limit("CRG_NAMESPACE_RETENTION_DAYS", 7)
    batch = limit("CRG_NAMESPACE_PURGE_BATCH", 50)
    if batch == 0:
        raise ValueError("Invalid retention limit CRG_NAMESPACE_PURGE_BATCH=0")
    lock = WriteLock(path)
    if apply and not lock.acquire():
        raise RuntimeError(f"Cannot prune {path}: shared graph writer holds the lock")
    try:
        uri = path.as_uri() + ("?mode=rw" if apply else "?mode=ro")
        with closing(
            sqlite3.connect(
                uri,
                uri=True,
                isolation_level=None,
                factory=CheckoutConnection,
            )
        ) as conn:
            verify_shared_file(conn, path, initialize=False)
            active = shared_namespaces.read_active_checkouts()
            namespaces = shared_namespaces.purge_namespaces(
                conn,
                active=active,
                retention_days=namespace_days,
                apply=apply,
                batch_size=batch,
            )
            conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            with conn:
                table = conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='crg_vector_payloads'"
                ).fetchone()
                generation_count, generation_bytes, generation_budget = shared_generations.prune(
                    conn,
                    days=days,
                    percent=percent,
                    max_bytes=mib * 1024**2,
                    apply=apply,
                )
                facts, manifests, artifact_bytes, artifact_budget = shared_artifact_retention.prune(
                    conn,
                    days=days,
                    percent=percent,
                    max_bytes=mib * 1024**2,
                    apply=apply,
                )
                count, reclaimed, budget = (
                    shared_vectors.prune(
                        conn,
                        days=days,
                        percent=percent,
                        max_bytes=mib * 1024**2,
                        apply=apply,
                    )
                    if table
                    else (0, 0, 0)
                )
            if compact:
                page = conn.execute("PRAGMA page_size").fetchone()[0]
                pages = conn.execute("PRAGMA page_count").fetchone()[0]
                free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
                needed = (pages - free_pages) * page
                available = shutil.disk_usage(path.parent).free
                if available < needed + 256 * 1024**2:
                    raise RuntimeError(
                        f"Cannot compact {path}: live database needs about {needed} bytes, "
                        f"only {available} bytes are free"
                    )
                conn.execute("VACUUM")
    finally:
        if apply:
            lock.release()
    return (
        namespaces.summary(),
        f", vector retention {days} days/{percent}%/{mib} MiB, "
        f"effective budget {budget} bytes, orphan vectors -{count} ({reclaimed} bytes), "
        f"generation budget {generation_budget} bytes, "
        f"orphan generations -{generation_count} ({generation_bytes} payload bytes), "
        f"artifact budget {artifact_budget} bytes, "
        f"orphan parser facts -{facts}, orphan manifests -{manifests} ({artifact_bytes} bytes)",
    )


def prune(
    registry: Registry | None = None,
    *,
    config_path: Path | None = None,
    apply: bool = False,
    data_dirs: bool = False,
    compact: bool = False,
) -> PruneReport:
    """Run one prune pass over registry and watch metadata."""
    registry = registry or Registry()
    report = PruneReport(applied=apply)
    shared = shared_database()
    if compact and (not apply or shared is None or not shared.is_file()):
        raise ValueError("--compact requires --apply and an existing CRG_SHARED_DB")
    if shared is not None and shared.is_file():
        report.namespaces, report.vector_retention = _prune_shared_artifacts(
            shared, apply=apply, compact=compact
        )
    report.removed_registry = _dead_registry_paths(registry)
    report.removed_watch = [
        p for p in _raw_watch_paths(config_path or default_config_path()) if not _repo_is_alive(p)
    ]
    report.orphan_data_dirs = find_orphan_data_dirs(registry)
    if not apply:
        return report
    # The watch config goes first: a refused one leaves the registry untouched.
    report.removed_watch, _ = prune_watch(config_path)
    report.removed_registry = prune_registry(registry)
    if data_dirs and report.orphan_data_dirs:
        remove_orphan_data_dirs(report.orphan_data_dirs)
    return report
