"""Seed an empty shared checkout from a compatible published peer generation."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from .build_state import BUILD_COMPLETE, BUILD_STATE_KEY, POSTPROCESS_PENDING, SEED_REFERENCE_KEY
from .constants import normalize_file_path
from .errors import GraphStoreError
from .graph import GraphStore
from .incremental import (
    _CPP_IDENTITY_METADATA_KEY,
    _CSHARP_IDENTITY_METADATA_KEY,
    _NESTED_SCOPE_METADATA_KEY,
    CPP_IDENTITY_VERSION,
    _store_vcs_metadata,
    detect_vcs,
    incremental_update,
)
from .migrations import LATEST_VERSION
from .multi_worktree import discover_worktrees
from .repository_identity import repository_scopes
from .shared_generations import (
    generation_has_nodes_for_language,
    generation_id,
    git_ref,
    manifest_at,
)
from .shared_sqlite import CheckoutConnection

_SEED_METADATA = (
    _CPP_IDENTITY_METADATA_KEY, _CSHARP_IDENTITY_METADATA_KEY, _NESTED_SCOPE_METADATA_KEY,
    "last_updated", "last_build_type", "postprocess_level",
)
logger = logging.getLogger(__name__)

SEED_PROFILE_KEY = "generation_seed_profile"
SEEDED_FROM_KEY = "generation_seeded_from"


def _legacy_head_is_ancestor(root: Path, head: str) -> bool | None:
    """Return ancestry evidence; None means Git cannot prove either outcome."""
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                       "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    }
    exists = subprocess.run(
        ("git", "-C", str(root), "cat-file", "-e", f"{head}^{{commit}}"),
        env=env, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, timeout=10, check=False,
    )
    if exists.returncode:
        shallow = subprocess.run(
            ("git", "-C", str(root), "rev-parse", "--is-shallow-repository"),
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=10, check=False,
        )
        local_head = subprocess.run(
            ("git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"),
            env=env, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=10, check=False,
        )
        if local_head.returncode:
            return None
        return False if shallow.returncode == 0 and shallow.stdout.strip() == "false" else None
    result = subprocess.run(
        ("git", "-C", str(root), "merge-base", "--is-ancestor", head, "HEAD"),
        env=env, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, timeout=10, check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode != 1:
        return None
    shallow = subprocess.run(
        ("git", "-C", str(root), "rev-parse", "--is-shallow-repository"),
        env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, timeout=10, check=False,
    )
    return False if shallow.returncode == 0 and shallow.stdout.strip() == "false" else None


class SeedUnavailableError(GraphStoreError):
    """An indexed project currently has no compatible seed generation."""


def record_seed_origin(store: GraphStore, root: Path) -> None:
    """Retain published project identity when a linked checkout is retired."""
    store._conn.execute(
        "CREATE TABLE IF NOT EXISTS crg_seed_origins "
        "(scope TEXT, root TEXT, PRIMARY KEY(scope, root)) WITHOUT ROWID"
    )
    store._conn.executemany(
        "INSERT OR IGNORE INTO crg_seed_origins VALUES (?, ?)",
        [(scope, str(root)) for scope in repository_scopes(root)],
    )


def seed_checkout(
    store: GraphStore, *, profile: str, manifest: str, files: dict[str, str], head: str,
    source: str = "auto", enrich: bool | None = None, preferred: Path | None = None,
    admission: bool = False,
) -> dict[str, Any] | None:
    """Restore a complete peer graph and update only divergent file inputs."""
    root = store.checkout
    if root is None or store.has_nodes() or store.get_metadata("last_build_type"):
        if source != "auto":
            raise GraphStoreError("An explicit seed requires an empty shared checkout")
        return None
    if (not head or not profile) and source != "auto":
        raise GraphStoreError("Seeding requires Git and a portable full indexing profile")

    if not admission and (not head or not profile):
        return None
    known_project = False
    unresolved_related = False
    if source == "auto":
        peers = (
            [checkout.root for checkout in discover_worktrees(root) if checkout.root != root]
            if detect_vcs(root) == "git" else []
        )
        if store._conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='crg_seed_origins'"
        ).fetchone():
            scopes = repository_scopes(root)
            marks = ", ".join("?" for _ in scopes)
            published = store._conn.execute(
                f"SELECT DISTINCT root FROM crg_seed_origins WHERE scope IN ({marks})", scopes,
            )
            for (path,) in published:
                known_project = True
                origin = Path(path)
                if origin != root and origin not in peers and (
                    not origin.exists() or not set(scopes).isdisjoint(repository_scopes(origin))
                ):
                    peers.append(origin)
            # A legacy namespace can lack a recoverable remote/common-dir.
            # Its HEAD is useful only as one-way evidence: ancestry blocks a
            # cold full build, but never authorizes copying its graph rows.
            has_issues = store._conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='crg_shared_migration_issues'",
            ).fetchone()
            issues = store._conn.execute(
                "SELECT namespace FROM crg_shared_migration_issues "
                "WHERE reason='unresolved legacy origin'",
            ).fetchall() if has_issues else ()
            for (namespace,) in issues:
                facts = dict(sqlite3.Connection.execute(
                    store._conn,
                    f"SELECT key, value FROM {namespace}metadata "
                    "WHERE key IN ('git_head_sha', 'last_build_type')",
                ))
                legacy_head = facts.get("git_head_sha", "")
                if facts.get("last_build_type") and legacy_head:
                    related = _legacy_head_is_ancestor(root, legacy_head)
                    if related is True:
                        unresolved_related = True
                        known_project = True
                    elif related is None:
                        unresolved_related = True
        if preferred in peers:
            peers.remove(preferred)
            peers.insert(0, preferred)
    else:
        peer = Path(source).expanduser()
        if not peer.is_absolute() or not peer.is_dir() or peer.resolve() == root:
            raise GraphStoreError("Select a different absolute checkout path as the shared seed")
        peer = peer.resolve()
        if set(repository_scopes(root)).isdisjoint(repository_scopes(peer)):
            raise GraphStoreError(f"Seed checkout {peer} does not share a Git identity with {root}")
        peers = [peer]

    seed: tuple[Path, str, str, dict[str, str], bool, bool] | None = None
    # Every peer ends in exactly one bucket, so the counts always sum to len(peers).
    outcomes: Counter[str] = Counter()
    # The writer holds a stable snapshot of every namespace. Opening the whole
    # shared database for each peer reloads its entire SQLite schema each time.
    keys = (*_SEED_METADATA, BUILD_STATE_KEY, SEED_PROFILE_KEY, "git_head_sha",
            "git_branch", "schema_version")
    marks = ", ".join("?" for _ in keys)
    for index, peer in enumerate(peers):
        prefix = CheckoutConnection.checkout_prefix(peer)
        table = prefix + "metadata"
        if not store._conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,),
        ).fetchone():
            outcomes["unbuilt"] += 1
            continue
        facts = dict(store._conn.execute(f"SELECT key, value FROM {table} WHERE key IN ({marks})",
                                         keys))
        if not facts.get("last_build_type") and not facts.get(BUILD_STATE_KEY):
            if not store._conn.execute(f"SELECT 1 FROM {prefix}nodes LIMIT 1").fetchone():
                outcomes["unbuilt"] += 1
                continue
        if admission and not head:
            outcomes["no_git_head"] += 1
            continue
        if int(facts.get("schema_version", "1")) != LATEST_VERSION:
            outcomes["schema_mismatch"] += 1
            continue
        # A pending peer stored every file; only its derived data is owed,
        # which the seeded checkout then computes in full itself.
        state = facts.get(BUILD_STATE_KEY)
        if state not in (BUILD_COMPLETE, POSTPROCESS_PENDING):
            outcomes["incomplete"] += 1
            continue
        pending = state == POSTPROCESS_PENDING
        if not pending and facts.get("postprocess_level") != "full":
            outcomes["partial_postprocess"] += 1
            continue
        if not profile or facts.get(SEED_PROFILE_KEY) != profile:
            outcomes["profile_mismatch"] += 1
            continue
        base_head = facts.get("git_head_sha")
        if not base_head:
            outcomes["no_git_head"] += 1
            continue
        ref = git_ref(facts.get("git_branch") or "", base_head)
        base_manifest = manifest_at(store._conn, peer, ref, base_head)
        if base_manifest is None:
            outcomes["no_manifest"] += 1
            continue
        metadata = {key: facts[key] for key in _SEED_METADATA if facts.get(key)}
        exact = base_manifest == manifest
        if seed is None or exact:
            if seed is not None:
                outcomes["compatible_unused"] += 1
            seed = peer, ref, base_head, metadata, exact, pending
        else:
            outcomes["compatible_unused"] += 1
        if exact or peer == preferred:
            outcomes["unvisited"] += len(peers) - index - 1
            break
    if seed is not None:
        outcomes["selected"] += 1
    if seed is None:
        if source != "auto":
            raise GraphStoreError(
                f"Seed checkout {source} has no compatible complete generation "
                f"({_describe(outcomes)})"
            )
        if admission and (known_project or unresolved_related
                          or any(reason != "unbuilt" for reason in outcomes)):
            raise SeedUnavailableError(
                f"No compatible published graph for {root} ({_describe(outcomes)})"
            )
        if peers:
            logger.warning(
                "No compatible seed for %s among %d peer checkouts (%s); building from source",
                root, len(peers), _describe(outcomes),
            )
        return None
    logger.info("Seeding %s from %s (%d peers: %s)", root, seed[0], len(peers),
                _describe(outcomes))

    peer, ref, base_head, metadata, exact, pending = seed
    generation = generation_id(store._conn, peer, ref, base_head)
    migrate_cpp = (
        metadata.get(_CPP_IDENTITY_METADATA_KEY) != CPP_IDENTITY_VERSION
        and generation_has_nodes_for_language(store._conn, generation, "cpp")
    )
    pending = pending or migrate_cpp
    virtual = exact and not pending
    if not virtual:
        store.seed_generation(peer, ref, base_head)
    for key, value in metadata.items():
        store.set_metadata(key, value)

    changed = []
    if not exact:
        prefix = normalize_file_path(root).rstrip("/") + "/"
        previous = {path.removeprefix(prefix): digest
                    for path, digest in store.get_file_hashes().items()}
        changed = sorted(path for path in previous.keys() | files.keys()
                         if previous.get(path) != files.get(path))
    result: dict[str, Any] = {
        "files_parsed": 0, "files_updated": 0, "changed_files": [], "errors": [],
    }
    if changed or pending:
        # Re-parsed rows and a pending peer's rows carry no derived data yet.
        store.set_metadata("postprocess_level", "none")
        store.set_metadata(BUILD_STATE_KEY, POSTPROCESS_PENDING)
    if changed or migrate_cpp:
        result = incremental_update(root, store, changed_files=changed, enrich=enrich)
    elif not pending:
        result["seeded_generation"] = (generation, peer, ref)
    _store_vcs_metadata(root, store)
    if virtual:
        store.set_metadata("repo_root", str(root))
        target_ref = git_ref(store.get_metadata("git_branch") or "", head)
        store.set_metadata(SEED_REFERENCE_KEY, target_ref)
    return {**result, "seeded_from": str(peer), "seed_base_commit": base_head,
            "postprocess_pending": pending,
            "seed_peers": dict(sorted(outcomes.items()))}


def _describe(outcomes: Counter[str]) -> str:
    """Name every peer bucket with its count, for logs and errors."""
    return ", ".join(f"{reason}={count}" for reason, count in sorted(outcomes.items()))
