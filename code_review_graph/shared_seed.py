"""Seed an empty shared checkout from a compatible published peer generation."""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path
from typing import Any

from .build_state import BUILD_COMPLETE, BUILD_STATE_KEY, POSTPROCESS_PENDING
from .constants import normalize_file_path
from .errors import GraphStoreError
from .graph import GraphStore
from .incremental import (
    _CPP_IDENTITY_METADATA_KEY,
    _CSHARP_IDENTITY_METADATA_KEY,
    _NESTED_SCOPE_METADATA_KEY,
    _store_vcs_metadata,
    incremental_update,
)
from .multi_worktree import discover_worktrees
from .repository_identity import repository_scopes
from .shared_generations import git_ref, manifest_at
from .shared_sqlite import UnbuiltCheckoutError

_SEED_METADATA = (
    _CPP_IDENTITY_METADATA_KEY, _CSHARP_IDENTITY_METADATA_KEY, _NESTED_SCOPE_METADATA_KEY,
    "last_updated", "last_build_type", "postprocess_level",
)
logger = logging.getLogger(__name__)

SEED_PROFILE_KEY = "generation_seed_profile"
SEEDED_FROM_KEY = "generation_seeded_from"


def seed_checkout(
    store: GraphStore, *, profile: str, manifest: str, files: dict[str, str], head: str,
    source: str = "auto", enrich: bool | None = None,
) -> dict[str, Any] | None:
    """Restore a complete peer graph and update only divergent file inputs."""
    root = store.checkout
    if root is None or store.has_nodes() or store.get_metadata("last_build_type"):
        if source != "auto":
            raise GraphStoreError("An explicit seed requires an empty shared checkout")
        return None
    if not head or not profile:
        if source != "auto":
            raise GraphStoreError("Seeding requires Git and a portable full indexing profile")
        return None

    if source == "auto":
        peers = [checkout.root for checkout in discover_worktrees(root) if checkout.root != root]
    else:
        peer = Path(source).expanduser()
        if not peer.is_absolute() or not peer.is_dir() or peer.resolve() == root:
            raise GraphStoreError("Select a different absolute checkout path as the shared seed")
        peer = peer.resolve()
        if set(repository_scopes(root)).isdisjoint(repository_scopes(peer)):
            raise GraphStoreError(f"Seed checkout {peer} does not share a Git identity with {root}")
        peers = [peer]

    seed: tuple[Path, str, str, dict[str, str], bool] | None = None
    # Every peer ends in exactly one bucket, so the counts always sum to len(peers).
    outcomes: Counter[str] = Counter()
    for index, peer in enumerate(peers):
        try:
            candidate = GraphStore(store.db_path, checkout=peer, read_only=True)
        except UnbuiltCheckoutError:
            outcomes["unbuilt"] += 1
            continue
        with candidate:
            # A pending peer stored every file; only its derived data is owed,
            # which the seeded checkout then computes in full itself.
            state = candidate.get_metadata(BUILD_STATE_KEY)
            if state not in (BUILD_COMPLETE, POSTPROCESS_PENDING):
                outcomes["incomplete"] += 1
                continue
            pending = state == POSTPROCESS_PENDING
            if not pending and candidate.get_metadata("postprocess_level") != "full":
                outcomes["partial_postprocess"] += 1
                continue
            if candidate.get_metadata(SEED_PROFILE_KEY) != profile:
                outcomes["profile_mismatch"] += 1
                continue
            base_head = candidate.get_metadata("git_head_sha")
            if not base_head:
                outcomes["no_git_head"] += 1
                continue
            base_branch = candidate.get_metadata("git_branch") or ""
            ref = git_ref(base_branch, base_head)
            base_manifest = manifest_at(candidate._conn, peer, ref, base_head)
            if base_manifest is None:
                outcomes["no_manifest"] += 1
                continue
            metadata = {key: value for key in _SEED_METADATA
                        if (value := candidate.get_metadata(key)) is not None}
            exact = base_manifest == manifest
            if seed is None or exact:
                if seed is not None:
                    outcomes["compatible_unused"] += 1
                seed = peer, ref, base_head, metadata, pending
            else:
                outcomes["compatible_unused"] += 1
            if exact:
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
        if peers:
            logger.warning(
                "No compatible seed for %s among %d peer checkouts (%s); building from source",
                root, len(peers), _describe(outcomes),
            )
        return None
    logger.info("Seeding %s from %s (%d peers: %s)", root, seed[0], len(peers),
                _describe(outcomes))

    peer, ref, base_head, metadata, pending = seed
    generation = store.seed_generation(peer, ref, base_head)
    for key, value in metadata.items():
        store.set_metadata(key, value)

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
    if changed:
        result = incremental_update(root, store, changed_files=changed, enrich=enrich)
    elif not pending:
        result["seeded_generation"] = (generation, peer, ref)
    _store_vcs_metadata(root, store)
    return {**result, "seeded_from": str(peer), "seed_base_commit": base_head,
            "postprocess_pending": pending,
            "seed_peers": dict(sorted(outcomes.items()))}


def _describe(outcomes: Counter[str]) -> str:
    """Name every peer bucket with its count, for logs and errors."""
    return ", ".join(f"{reason}={count}" for reason, count in sorted(outcomes.items()))
