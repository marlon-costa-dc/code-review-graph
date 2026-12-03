"""A seeded shared checkout keeps naming its seed peer after later updates.

Every refresh replaces the completion record, so ``seeded_from`` used to vanish
on the first incremental update after the seed (flext-s2ugf.2.4).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from code_review_graph.tools.build import build_or_update_graph


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_seeded_from_survives_updates_and_clears_on_full_build(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SHARED_DB", str(tmp_path / "shared.db"))
    peer = tmp_path / "peer"
    peer.mkdir()
    _git(peer, "init", "-q", "-b", "main")
    _git(peer, "config", "user.email", "t@example.com")
    _git(peer, "config", "user.name", "t")
    (peer / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(peer, "add", "a.py")
    _git(peer, "commit", "-q", "-m", "init")
    child = tmp_path / "child"
    _git(peer, "worktree", "add", "-q", "-b", "child", str(child))

    assert build_or_update_graph(full_rebuild=True, repo_root=str(peer))["status"] == "ok"
    seeded = build_or_update_graph(
        full_rebuild=True, repo_root=str(child), seed_from=str(peer),
    )
    assert seeded["seeded_from"] == str(peer.resolve())

    (child / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    _git(child, "commit", "-qam", "edit")
    updated = build_or_update_graph(repo_root=str(child))
    assert updated["build_type"] == "incremental"
    assert updated["seeded_from"] == str(peer.resolve())

    rebuilt = build_or_update_graph(full_rebuild=True, repo_root=str(child))
    assert "seeded_from" not in rebuilt
