"""Following symlinked folders is opt-in, never loops, is capped, and stores
each file once under a path inside the repository (issue #269).

Off by default, so nothing changes for anyone who does not ask. When on
(``--follow-symlinks`` or ``CRG_FOLLOW_SYMLINKS=1``), links to folders
outside the repository are followed too, because the user made the link and
asked for it; their files are stored under the in-repo link path, never the
outside real path. A full build, an incremental update and the watcher all
hold the same files, and every tool that reads a file back reads these
through the in-repo path while still refusing paths outside the repository
that did not come through a followed link.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph import cli
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    FOLLOW_SYMLINKS_ENV,
    _create_watch_handler,
    _watch_roots,
    collect_all_files,
    follow_symlinks_enabled,
    followed_files,
    full_build,
    incremental_update,
    path_within_repo,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink creation needs privileges"
)


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, cwd=str(repo), timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(autouse=True)
def _option_unset(monkeypatch):
    monkeypatch.delenv(FOLLOW_SYMLINKS_ENV, raising=False)
    monkeypatch.delenv("CRG_MAX_FOLLOWED_FILES", raising=False)


@pytest.fixture()
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "secret.py").write_text("def secret():\n    pass\n")
    return folder.resolve()


@pytest.fixture()
def repo(tmp_path: Path, outside: Path) -> Path:
    """A repository whose only route to three folders is through symlinks.

    ``shared/`` and ``other/`` are ignored by Git, so today nothing in them is
    indexed, and ``app/outside`` points outside the repository. ``app/up``
    and ``shared/loop`` point at folders that hold them, and ``app/home``
    points at the folder that holds the whole repository.
    """
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "shared").mkdir()
    (root / "other").mkdir()
    (root / ".gitignore").write_text("/shared/\n/other/\n")
    (root / "app" / "main.py").write_text("def main():\n    pass\n")
    (root / "shared" / "util.py").write_text("def util():\n    pass\n")
    (root / "other" / "extra.py").write_text("def extra():\n    pass\n")
    (root / "app" / "shared").symlink_to("../shared", target_is_directory=True)
    (root / "app" / "up").symlink_to("..", target_is_directory=True)
    (root / "app" / "outside").symlink_to(outside, target_is_directory=True)
    (root / "app" / "home").symlink_to(tmp_path, target_is_directory=True)
    (root / "shared" / "loop").symlink_to(".", target_is_directory=True)
    (root / "shared" / "to_other").symlink_to("../other", target_is_directory=True)
    (root / "other" / "back").symlink_to("../shared", target_is_directory=True)
    (root / "shared" / "alias.py").symlink_to("util.py")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root.resolve()


ON = {"app/main.py", "shared/util.py", "other/extra.py", "app/outside/secret.py"}


def _files(store: GraphStore, root: Path) -> set[str]:
    return {Path(path).relative_to(root).as_posix() for path in store.get_all_files()}


def _build(root: Path, db: Path, **kwargs) -> tuple[dict, set[str]]:
    store = GraphStore(db)
    try:
        result = full_build(root, store, **kwargs)
        return result, _files(store, root)
    finally:
        store.close()


# -- full build ----------------------------------------------------------


def test_off_by_default_nothing_changes(repo: Path, tmp_path: Path) -> None:
    assert follow_symlinks_enabled() is False
    assert collect_all_files(repo) == ["app/main.py"]
    result, files = _build(repo, tmp_path / "off.db")
    assert files == {"app/main.py"}
    assert result["files_parsed"] == 1


def test_on_stores_every_file_under_an_in_repo_path(
    repo: Path, outside: Path, tmp_path: Path,
) -> None:
    store = GraphStore(tmp_path / "on.db")
    try:
        result = full_build(repo, store, follow_symlinks=True)
        assert result["errors"] == []
        assert _files(store, repo) == ON
        # Never the outside real path, for nodes or for edges.
        rows = store._conn.execute(
            "SELECT file_path FROM nodes UNION SELECT target_qualified FROM edges"
        ).fetchall()
        assert not any(str(outside) in row[0] for row in rows)
    finally:
        store.close()


def test_cycles_and_links_above_the_repo_are_skipped(repo: Path, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="code_review_graph.incremental"):
        files = collect_all_files(repo, follow_symlinks=True)
    assert set(files) == ON
    assert not any(
        part in {"up", "home", "loop", "back", "alias.py"}
        for path in files for part in path.split("/")
    )
    text = caplog.text
    assert "Not following app/up" in text
    assert "Not following app/home" in text
    assert "Not following shared/loop" in text


def test_env_var_turns_it_on_and_the_flag_wins(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv(FOLLOW_SYMLINKS_ENV, "1")
    assert follow_symlinks_enabled() is True
    assert set(collect_all_files(repo)) == ON
    assert collect_all_files(repo, follow_symlinks=False) == ["app/main.py"]


def test_link_to_an_indexed_folder_adds_no_duplicates(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "lib").mkdir(parents=True)
    (root / "app").mkdir()
    (root / "lib" / "core.py").write_text("def core():\n    pass\n")
    (root / "app" / "lib").symlink_to("../lib", target_is_directory=True)
    (root / "app" / "LIB2").symlink_to("../lib", target_is_directory=True)
    _git(root, "init", "-q")
    _git(root, "add", ".")
    root = root.resolve()

    assert collect_all_files(root, follow_symlinks=True) == collect_all_files(root)


def test_link_spelling_another_case_adds_no_duplicates(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "lib").mkdir(parents=True)
    if not (root / "LIB").exists():
        pytest.skip("needs a case-insensitive disk")
    (root / "app").mkdir()
    (root / "lib" / "core.py").write_text("def core():\n    pass\n")
    (root / "app" / "shared").symlink_to("../LIB", target_is_directory=True)
    _git(root, "init", "-q")
    _git(root, "add", ".")
    root = root.resolve()

    assert collect_all_files(root, follow_symlinks=True) == ["lib/core.py"]


def test_two_links_to_one_outside_folder_store_it_once(
    tmp_path: Path, outside: Path,
) -> None:
    root = tmp_path / "plain"
    (root / ".code-review-graph").mkdir(parents=True)
    (root / "a").mkdir()
    (root / "b").mkdir()
    (root / "a" / "x").symlink_to(outside, target_is_directory=True)
    (root / "b" / "y").symlink_to(outside, target_is_directory=True)
    root = root.resolve()

    assert collect_all_files(root, follow_symlinks=True) == ["a/x/secret.py"]


def test_cap_stops_the_walk_and_says_so(
    tmp_path: Path, outside: Path, monkeypatch, caplog,
) -> None:
    for index in range(4):
        (outside / f"m{index}.py").write_text(f"def m{index}():\n    pass\n")
    root = tmp_path / "plain"
    (root / ".code-review-graph").mkdir(parents=True)
    (root / "inputs").symlink_to(outside, target_is_directory=True)
    root = root.resolve()
    monkeypatch.setenv("CRG_MAX_FOLLOWED_FILES", "2")

    with caplog.at_level(logging.WARNING, logger="code_review_graph.incremental"):
        files = collect_all_files(root, follow_symlinks=True)

    assert len(files) == 2
    assert all(path.startswith("inputs/") for path in files)
    assert "CRG_MAX_FOLLOWED_FILES" in caplog.text
    # The same files every time, so update and watch agree with the build.
    assert collect_all_files(root, follow_symlinks=True) == files


def test_ignored_link_and_ignored_target_are_not_followed(repo: Path) -> None:
    (repo / ".code-review-graphignore").write_text("app/shared/\napp/outside/\n")
    assert collect_all_files(repo, follow_symlinks=True) == ["app/main.py"]

    (repo / ".code-review-graphignore").write_text("/other/\n")
    files = collect_all_files(repo, follow_symlinks=True)
    assert "shared/util.py" in files
    assert "other/extra.py" not in files


def test_ignore_rule_on_the_link_path_applies_inside_the_link(repo: Path) -> None:
    # Files behind app/shared are stored under shared/, but a rule written
    # for the path the user sees through the link still keeps them out.
    (repo / "shared" / "private").mkdir()
    (repo / "shared" / "private" / "secret.py").write_text("def hidden():\n    pass\n")
    (repo / ".code-review-graphignore").write_text("/app/shared/private/**\n")
    files = collect_all_files(repo, follow_symlinks=True)
    assert "shared/util.py" in files
    assert "shared/private/secret.py" not in files


def test_edges_into_an_outside_folder_use_the_in_repo_path(
    tmp_path: Path, outside: Path,
) -> None:
    (outside / "c.ts").write_text(
        "import { x } from './d';\nexport function y() { return x(); }\n"
    )
    (outside / "d.ts").write_text("export function x() { return 1; }\n")
    root = tmp_path / "plain"
    (root / ".code-review-graph").mkdir(parents=True)
    (root / "web").symlink_to(outside, target_is_directory=True)
    root = root.resolve()
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(root, store, follow_symlinks=True)
        targets = {
            row[0] for row in store._conn.execute(
                "SELECT target_qualified FROM edges WHERE file_path = ?",
                (str(root / "web" / "c.ts"),),
            )
        }
        assert str(root / "web" / "d.ts") in targets
        assert not any(str(outside) in target for target in targets)
    finally:
        store.close()


# -- incremental update --------------------------------------------------


def test_update_agrees_with_full_build(repo: Path, outside: Path, tmp_path: Path) -> None:
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)

        # New files behind links: Git never reports them.
        (repo / "shared" / "new.py").write_text("def new():\n    pass\n")
        (outside / "more.py").write_text("def more():\n    pass\n")
        # An edit behind the outside link.
        (outside / "secret.py").write_text("def renamed():\n    pass\n")
        incremental_update(repo, store, base="HEAD", follow_symlinks=True)
        assert {"shared/new.py", "app/outside/more.py"} <= _files(store, repo)
        names = {n.name for n in store.get_nodes_by_file(str(repo / "app/outside/secret.py"))}
        assert "renamed" in names
        assert _files(store, repo) == _build(
            repo, tmp_path / "check1.db", follow_symlinks=True
        )[1]

        # The links go: what only they reached goes too.
        (repo / "app" / "shared").unlink()
        (repo / "app" / "outside").unlink()
        incremental_update(repo, store, base="HEAD", follow_symlinks=True)
        assert _files(store, repo) == {"app/main.py"}
        assert _files(store, repo) == _build(
            repo, tmp_path / "check2.db", follow_symlinks=True
        )[1]
    finally:
        store.close()


def test_update_with_option_off_drops_followed_files(repo: Path, tmp_path: Path) -> None:
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        assert _files(store, repo) == ON

        incremental_update(repo, store, base="HEAD")
        assert _files(store, repo) == {"app/main.py"}
    finally:
        store.close()


def test_update_off_never_touches_a_graph_that_did_not_use_it(
    repo: Path, tmp_path: Path,
) -> None:
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store)
        with patch(
            "code_review_graph.incremental._inventory_candidates",
            side_effect=AssertionError("update listed the repository"),
        ):
            incremental_update(repo, store, base="HEAD")
        assert store.get_metadata("symlink_followed_files") is None
    finally:
        store.close()


def test_update_refuses_a_path_through_a_link_it_did_not_follow(
    repo: Path, tmp_path: Path,
) -> None:
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store)
        incremental_update(
            repo, store, changed_files=["app/outside/secret.py"], reconcile_stale=False,
        )
        assert _files(store, repo) == {"app/main.py"}

        # On, but the path goes through a link the walk skips (a cycle).
        full_build(repo, store, follow_symlinks=True)
        incremental_update(
            repo, store, changed_files=["app/home/outside/secret.py"],
            reconcile_stale=False, follow_symlinks=True,
        )
        assert _files(store, repo) == ON
    finally:
        store.close()


# -- reading files back --------------------------------------------------


def test_read_back_guard(repo: Path, outside: Path, tmp_path: Path) -> None:
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        followed = followed_files(store)
    finally:
        store.close()
    assert path_within_repo(repo, repo / "app" / "main.py", followed)
    assert path_within_repo(repo, "shared/util.py", followed)
    assert path_within_repo(repo, repo / "app" / "outside" / "secret.py", followed)
    assert path_within_repo(repo, "app/outside/secret.py", followed)
    # Outside paths that did not come through a followed link.
    assert not path_within_repo(repo, repo / "app" / "outside" / "secret.py", set())
    assert not path_within_repo(repo, repo / "app" / "home" / "outside" / "secret.py", followed)
    assert not path_within_repo(repo, outside / "secret.py", followed)
    assert not path_within_repo(repo, "../outside/secret.py", followed)


def _built_tool_repo(repo: Path) -> None:
    from code_review_graph.tools.build import build_or_update_graph

    result = build_or_update_graph(
        full_rebuild=True, repo_root=str(repo), postprocess="minimal", follow_symlinks=True,
    )
    assert result["files_parsed"] == len(ON)


def test_search_source_reads_followed_files_only(repo: Path) -> None:
    from code_review_graph.tools.query import semantic_search_nodes

    _built_tool_repo(repo)
    hits = semantic_search_nodes("secret", repo_root=str(repo), include_source=True)
    hit = next(r for r in hits["results"] if r["name"] == "secret")
    assert "def secret" in hit["source"]

    # The same row without the record of the followed link is refused.
    store = GraphStore(repo / ".code-review-graph" / "graph.db")
    try:
        store.set_metadata("symlink_followed_files", "[]")
    finally:
        store.close()
    hits = semantic_search_nodes("secret", repo_root=str(repo), include_source=True)
    hit = next(r for r in hits["results"] if r["name"] == "secret")
    assert "source" not in hit


def test_review_context_reads_followed_files_and_refuses_others(repo: Path) -> None:
    from code_review_graph.tools.review import get_review_context

    _built_tool_repo(repo)
    review = get_review_context(
        changed_files=["app/outside/secret.py"], repo_root=str(repo), include_source=True,
    )
    assert "def secret" in str(review["context"]["source_snippets"])

    refused = get_review_context(
        changed_files=["app/home/outside/secret.py", "../outside/secret.py"],
        repo_root=str(repo), include_source=True,
    )
    assert "def secret" not in str(refused)


def test_forget_works_through_the_link_path(repo: Path) -> None:
    from code_review_graph.cli import _match_files_to_forget
    from code_review_graph.forget import forget_files

    _built_tool_repo(repo)
    store = GraphStore(repo / ".code-review-graph" / "graph.db")
    try:
        targets = _match_files_to_forget(store.get_all_files(), ["app/outside"], repo)
        assert targets == [str(repo / "app" / "outside" / "secret.py")]
        forget_files(store, repo, targets)
        assert _files(store, repo) == ON - {"app/outside/secret.py"}
    finally:
        store.close()


def test_rename_applies_to_a_followed_file(repo: Path, outside: Path) -> None:
    from code_review_graph.tools.refactor_tools import apply_refactor_func, refactor_func

    _built_tool_repo(repo)
    preview = refactor_func(
        mode="rename", old_name="secret", new_name="hidden", repo_root=str(repo),
    )
    assert preview["status"] == "ok", preview
    applied = apply_refactor_func(preview["refactor_id"], repo_root=str(repo))
    assert applied["status"] == "ok", applied
    assert "def hidden" in (outside / "secret.py").read_text()


# -- watch ---------------------------------------------------------------


def test_watch_follows_a_new_link_and_drops_a_removed_one(
    repo: Path, tmp_path: Path,
) -> None:
    from watchdog.events import FileCreatedEvent, FileDeletedEvent

    link = repo / "app" / "shared"
    link.unlink()
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        assert _files(store, repo) == {"app/main.py", "app/outside/secret.py"}
        handler = _create_watch_handler(repo, store, None, follow_symlinks=True)

        link.symlink_to("../shared", target_is_directory=True)
        handler.process([FileCreatedEvent(str(link))])
        handler.raise_if_failed()
        assert _files(store, repo) == ON
        assert _files(store, repo) == _build(
            repo, tmp_path / "check1.db", follow_symlinks=True
        )[1]

        link.unlink()
        handler.process([FileDeletedEvent(str(link))])
        handler.raise_if_failed()
        assert _files(store, repo) == {"app/main.py", "app/outside/secret.py"}
    finally:
        store.close()


def test_watch_new_file_in_a_followed_folder_goes_with_the_link(
    repo: Path, tmp_path: Path,
) -> None:
    from watchdog.events import FileCreatedEvent, FileDeletedEvent

    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        handler = _create_watch_handler(repo, store, None, follow_symlinks=True)
        fresh = repo / "shared" / "fresh.py"
        fresh.write_text("def fresh():\n    pass\n")
        handler.process([FileCreatedEvent(str(fresh))])
        handler.raise_if_failed()
        assert "shared/fresh.py" in _files(store, repo)

        link = repo / "app" / "shared"
        link.unlink()
        handler.process([FileDeletedEvent(str(link))])
        handler.raise_if_failed()
        assert "shared/fresh.py" not in _files(store, repo)
        assert _files(store, repo) == _build(
            repo, tmp_path / "check.db", follow_symlinks=True
        )[1]
    finally:
        store.close()


def test_watch_keeps_out_a_new_file_ignored_through_the_link(
    repo: Path, tmp_path: Path,
) -> None:
    from watchdog.events import FileCreatedEvent

    (repo / "shared" / "private").mkdir()
    (repo / ".code-review-graphignore").write_text("/app/shared/private/**\n")
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        handler = _create_watch_handler(repo, store, None, follow_symlinks=True)
        fresh = repo / "shared" / "private" / "new.py"
        fresh.write_text("def new():\n    pass\n")
        handler.process([FileCreatedEvent(str(fresh))])
        handler.raise_if_failed()
        assert "shared/private/new.py" not in _files(store, repo)
        assert _files(store, repo) == _build(
            repo, tmp_path / "check.db", follow_symlinks=True
        )[1]
    finally:
        store.close()


def test_watch_sees_edits_in_an_outside_folder(
    repo: Path, outside: Path, tmp_path: Path,
) -> None:
    from watchdog.events import FileCreatedEvent, FileModifiedEvent

    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store, follow_symlinks=True)
        handler = _create_watch_handler(repo, store, None, follow_symlinks=True)
        assert handler.outside_roots == {str(outside)}

        (outside / "secret.py").write_text("def changed():\n    pass\n")
        (outside / "fresh.py").write_text("def fresh():\n    pass\n")
        # The OS reports these under the real outside path.
        handler.process([
            FileModifiedEvent(str(outside / "secret.py")),
            FileCreatedEvent(str(outside / "fresh.py")),
        ])
        handler.raise_if_failed()
        names = {n.name for n in store.get_nodes_by_file(str(repo / "app/outside/secret.py"))}
        assert "changed" in names
        assert "app/outside/fresh.py" in _files(store, repo)
        assert _files(store, repo) == _build(
            repo, tmp_path / "check.db", follow_symlinks=True
        )[1]
    finally:
        store.close()


def test_watch_off_ignores_a_new_link(repo: Path, tmp_path: Path) -> None:
    from watchdog.events import FileCreatedEvent

    link = repo / "app" / "shared"
    link.unlink()
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(repo, store)
        handler = _create_watch_handler(repo, store, None)
        assert handler.outside_roots == set()
        link.symlink_to("../shared", target_is_directory=True)
        handler.process([FileCreatedEvent(str(link))])
        handler.raise_if_failed()
        assert _files(store, repo) == {"app/main.py"}
    finally:
        store.close()


def test_only_an_outside_folder_that_can_be_read_is_a_root(tmp_path: Path) -> None:
    """The watcher of the repository would otherwise refuse to start."""
    readable, sealed = tmp_path / "readable", tmp_path / "sealed"
    readable.mkdir()
    sealed.mkdir(mode=0)
    (tmp_path / "file").touch()
    outside = {str(readable), str(tmp_path / "gone"), str(tmp_path / "file")}
    if os.geteuid() != 0:
        outside.add(str(sealed))
    handler = MagicMock(outside_roots=outside)
    assert list(_watch_roots(tmp_path, handler)) == [str(tmp_path), str(readable)]


class _Watching:
    """``watch()`` of *repo* in a thread of its own, with followed links."""

    def __init__(self, repo: Path, db: Path) -> None:
        self.repo, self.db = repo, db
        self.stop = threading.Event()
        self.failures: list[BaseException] = []
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        from code_review_graph import incremental

        try:
            with GraphStore(self.db) as store:
                incremental.watch(
                    self.repo, store, stop_event=self.stop, follow_symlinks=True,
                )
        except BaseException as failure:
            self.failures.append(failure)

    def __enter__(self) -> _Watching:
        from code_review_graph.daemon import read_watch_health

        self.thread.start()
        self.until(lambda: (read_watch_health(self.repo) or {}).get("phase") == "watching")
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.thread.join(20)

    def until(self, reached) -> None:
        deadline = time.monotonic() + 20
        while not reached():
            assert not self.failures
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def names(self, path: str = "app/outside/secret.py") -> set[str]:
        with GraphStore(self.db, read_only=True) as store:
            return {node.name for node in store.get_nodes_by_file(str(self.repo / path))}

    def roots(self) -> list[str]:
        from code_review_graph import watch_registry

        return watch_registry.watched_roots(str(self.repo))

    def sees_edits_in(self, outside: Path) -> None:
        self.until(lambda: self.roots() == sorted([str(self.repo), str(outside.resolve())]))
        self.until(lambda: "secret" in self.names())
        # The first can be read with the folder, the second only by its watcher.
        for name in ("later", "again"):
            (outside / "secret.py").write_text(f"def {name}():\n    pass\n")
            self.until(lambda name=name: name in self.names())


@pytest.fixture()
def quick_watch(tmp_path: Path, monkeypatch) -> None:
    from code_review_graph import incremental

    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.setattr(incremental, "_WATCH_TICK_SECONDS", 0.05)
    monkeypatch.setattr(incremental, "_DEBOUNCE_SECONDS", 0.05)


@pytest.fixture(params=["_Watcher", "_RootWatcher"])
def either_watcher(request, monkeypatch) -> None:
    from code_review_graph import watch_registry

    monkeypatch.setattr(watch_registry, "_Watcher", getattr(watch_registry, request.param))


@pytest.mark.usefixtures("quick_watch", "either_watcher")
@pytest.mark.parametrize("change", ["unreadable", "moved away", "moved, a link left", "replaced"])
def test_watch_reads_an_outside_folder_that_is_back(
    repo: Path, outside: Path, tmp_path: Path, change: str,
) -> None:
    """Nobody saw what changed in it meanwhile."""
    if change == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads every directory")
    aside = outside.with_name("aside")
    if change == "unreadable":
        outside.chmod(0)
    try:
        with _Watching(repo, tmp_path / "graph.db") as watch:
            if change == "unreadable":
                assert "secret" not in watch.names()
                outside.chmod(0o755)
            elif change == "replaced":
                shutil.copytree(outside, aside)
                (aside / "secret.py").write_text(
                    "def secret():\n    pass\n\ndef meanwhile(): pass\n"
                )
                outside.rename(tmp_path / "old")
                aside.rename(outside)
                watch.until(lambda: "meanwhile" in watch.names())
            else:
                outside.rename(aside)
                watch.until(lambda: watch.roots() == [str(repo)])
                watch.until(lambda: not watch.names())
                # In a batch of its own, so the links were read again without it.
                (repo / "app/main.py").write_text("def nearby(): pass\n")
                watch.until(lambda: "nearby" in watch.names("app/main.py"))
                (aside / "secret.py").write_text(
                    "def secret():\n    pass\n\ndef meanwhile(): pass\n"
                )
                if change == "moved away":
                    aside.rename(outside)
                else:
                    outside.symlink_to(aside, target_is_directory=True)
                watch.until(lambda: "meanwhile" in watch.names())
            watch.sees_edits_in(outside)
    finally:
        outside.chmod(0o755)
    assert not watch.failures


@pytest.mark.usefixtures("quick_watch", "either_watcher")
@pytest.mark.parametrize("change", ["repo again", "outside again", "outside moved back"])
def test_watch_notices_a_folder_that_is_there_again_with_its_inode_number(
    repo: Path, outside: Path, tmp_path: Path, monkeypatch, change: str,
) -> None:
    """ext4 gives a new folder the first free number, often the one just freed."""
    from code_review_graph import incremental

    for link in ("up", "home"):
        # Where watchfiles follows links, it names the repository by these alone.
        (repo / "app" / link).unlink()
    folder = repo if change == "repo again" else outside
    copy, changing, looking = tmp_path / "copy", threading.Lock(), threading.Event()
    shutil.copytree(folder, copy, symlinks=True)
    with _Watching(repo, tmp_path / "graph.db") as watch:
        watch.until(lambda: len(watch.roots()) == 2)
        same = incremental._watch_roots(repo, MagicMock(outside_roots={str(outside)}))

        def look(*_: object) -> dict:
            looking.set()
            with changing:
                return same

        monkeypatch.setattr(incremental, "_watch_roots", look)
        with changing:
            looking.clear()
            watch.until(looking.is_set)
            if change == "outside moved back":
                outside.rename(tmp_path / "aside")
                (tmp_path / "aside").rename(outside)
            else:
                shutil.rmtree(folder)
                shutil.copytree(copy, folder, symlinks=True)
        if folder == outside:
            watch.sees_edits_in(outside)
        else:
            watch.thread.join(20)
    assert [str(failure) for failure in watch.failures] == (
        [f"{repo} was deleted or replaced"] if folder == repo else []
    )


@pytest.mark.usefixtures("quick_watch", "either_watcher")
def test_watch_goes_on_when_a_folder_is_deleted_after_the_look_at_it(
    repo: Path, outside: Path, tmp_path: Path, monkeypatch,
) -> None:
    from code_review_graph import watch_registry

    alive, delete = watch_registry.alive, threading.Event()
    shutil.copytree(outside, tmp_path / "copy")

    def delete_first(owner: str) -> bool:
        if delete.is_set():
            delete.clear()
            shutil.rmtree(outside)
            deadline = time.monotonic() + 5
            while alive(owner) and time.monotonic() < deadline:
                time.sleep(0.01)
        return alive(owner)

    monkeypatch.setattr(watch_registry, "alive", delete_first)
    with _Watching(repo, tmp_path / "graph.db") as watch:
        watch.until(lambda: len(watch.roots()) == 2)
        delete.set()
        watch.until(lambda: watch.roots() == [str(repo)])
        watch.until(lambda: not watch.names())
        (tmp_path / "copy").rename(outside)
        (repo / "app/main.py").write_text("def nearby(): pass\n")
        watch.sees_edits_in(outside)
    assert not watch.failures


@pytest.mark.usefixtures("quick_watch", "either_watcher")
def test_watch_keeps_a_folder_that_was_away_while_the_links_were_read(
    repo: Path, outside: Path, tmp_path: Path, monkeypatch,
) -> None:
    from code_review_graph import incremental

    read_links, look = incremental._followed_tree, incremental._watch_roots
    looking, leave, back = threading.Event(), threading.Event(), threading.Event()
    watch = _Watching(repo, tmp_path / "graph.db")

    def tell(*args):
        looking.set()
        return look(*args)

    def read_without_it(*args):
        if not leave.is_set():
            return read_links(*args)
        leave.clear()
        outside.rename(tmp_path / "aside")
        watch.until(lambda: watch.roots() == [str(repo)])
        try:
            return read_links(*args)
        finally:
            (tmp_path / "aside").rename(outside)
            back.set()

    monkeypatch.setattr(incremental, "_followed_tree", read_without_it)
    monkeypatch.setattr(incremental, "_watch_roots", tell)
    with watch:
        watch.until(lambda: len(watch.roots()) == 2)
        # In its first pass the loop waits for the lock that the batch holds.
        looking.clear()
        watch.until(looking.is_set)
        leave.set()
        (outside / "other.py").write_text("def other(): pass\n")
        watch.until(back.is_set)
        watch.sees_edits_in(outside)
    assert not watch.failures


def test_watch_that_cannot_register_a_root_leaves_no_watcher(
    repo: Path, tmp_path: Path, monkeypatch,
) -> None:
    from code_review_graph import incremental, watch_registry

    if watch_registry._Watcher is watch_registry._RootWatcher:
        pytest.skip("needs native directory watches")
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.setattr(
        incremental, "_watch_roots",
        lambda root, handler: dict.fromkeys([str(root), str(tmp_path / "gone")]),
    )
    with GraphStore(tmp_path / "graph.db") as store:
        with pytest.raises(RuntimeError, match="cannot watch"):
            incremental.watch(repo, store)
    assert watch_registry.watched_roots(str(repo)) == []


def test_watch_goes_on_when_a_folder_leaves_before_it_is_watched(
    repo: Path, tmp_path: Path, monkeypatch,
) -> None:
    from code_review_graph import incremental, watch_registry

    if watch_registry._Watcher is watch_registry._RootWatcher:
        pytest.skip("needs native directory watches")
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.setattr(incremental, "_WATCH_TICK_SECONDS", 0.05)
    (tmp_path / "first").mkdir()
    alone = [str(repo)]
    looks = iter([alone, [*alone, str(tmp_path / "first"), str(tmp_path / "gone")], alone])
    stop = threading.Event()

    def look(_root: Path, _handler: object) -> dict[str, None]:
        roots = next(looks, None)
        if roots is None:
            assert watch_registry.watched_roots(str(repo)) == alone
            stop.set()
        return dict.fromkeys(roots or alone)

    monkeypatch.setattr(incremental, "_watch_roots", look)
    with GraphStore(tmp_path / "graph.db") as store:
        incremental.watch(repo, store, stop_event=stop)
    assert stop.is_set()


@pytest.mark.usefixtures("quick_watch")
def test_watch_goes_on_when_a_replaced_folder_leaves_before_it_is_watched(
    repo: Path, outside: Path, tmp_path: Path, monkeypatch,
) -> None:
    from code_review_graph import incremental, watch_registry

    if watch_registry._Watcher is watch_registry._RootWatcher:
        pytest.skip("needs native directory watches")
    register, look = watch_registry.register, incremental._watch_roots
    replaced, one_step = threading.Event(), threading.Lock()

    def look_between_steps(*args):
        with one_step:
            return look(*args)

    def leave_first(owner, dispatch, roots):
        register(owner, dispatch, roots)
        if replaced.is_set():
            replaced.clear()
            outside.rename(tmp_path / "gone")

    shutil.copytree(outside, tmp_path / "new")
    monkeypatch.setattr(incremental, "_watch_roots", look_between_steps)
    monkeypatch.setattr(watch_registry, "register", leave_first)
    with _Watching(repo, tmp_path / "graph.db") as watch:
        watch.until(lambda: len(watch.roots()) == 2)
        with one_step:
            outside.rename(tmp_path / "old")
            (tmp_path / "new").rename(outside)
            replaced.set()
        watch.until(lambda: not replaced.is_set())
        watch.until(lambda: not watch.names())
        (tmp_path / "gone").rename(outside)
        (repo / "app/main.py").write_text("def nearby(): pass\n")
        watch.sees_edits_in(outside)
    assert not watch.failures


def test_one_watched_root_per_outside_folder(tmp_path: Path) -> None:
    from code_review_graph import watch_registry

    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    roots = [str(tmp_path), str(first), str(second)]

    watch_registry.register("outside", lambda event: None, roots)
    watch_registry.register("outside", lambda event: None, roots)
    try:
        assert watch_registry.watched_roots("outside") == sorted(roots)
        watch_registry.register("outside", lambda event: None, [str(tmp_path), str(first)])
        assert watch_registry.watched_roots("outside") == sorted([str(tmp_path), str(first)])
    finally:
        watch_registry.unregister("outside")


# -- the reporter's case (#269) ------------------------------------------


def test_project_folder_of_links_to_input_folders(tmp_path: Path) -> None:
    """A plain folder whose code is all links to folders kept elsewhere."""
    from code_review_graph.tools.build import build_or_update_graph
    from code_review_graph.tools.query import query_graph

    for name in ("projA", "projB"):
        folder = tmp_path / "inputs" / name
        folder.mkdir(parents=True)
        (folder / f"{name.lower()}.py").write_text(f"def {name.lower()}_main():\n    pass\n")
    project = tmp_path / "project"
    (project / ".code-review-graph").mkdir(parents=True)
    (project / "inputs").mkdir()
    for name in ("projA", "projB"):
        (project / "inputs" / name).symlink_to(
            tmp_path / "inputs" / name, target_is_directory=True,
        )
    project = project.resolve()

    off = build_or_update_graph(full_rebuild=True, repo_root=str(project), postprocess="none")
    assert off["files_parsed"] == 0
    on = build_or_update_graph(
        full_rebuild=True, repo_root=str(project), postprocess="minimal", follow_symlinks=True,
    )
    assert on["files_parsed"] == 2
    summary = query_graph("file_summary", "inputs/projA/proja.py", repo_root=str(project))
    assert summary["status"] == "ok"
    assert any(r["name"] == "proja_main" for r in summary["results"])


# -- CLI -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "expected"),
    [([], {}), (["--follow-symlinks"], {"follow_symlinks": True}),
     (["--no-follow-symlinks"], {"follow_symlinks": False})],
)
@pytest.mark.parametrize("command", ["build", "update"])
def test_cli_flag_reaches_the_build(
    command: str, flag: list[str], expected: dict, tmp_path: Path
) -> None:
    result = {"files_parsed": 0, "files_updated": 0, "total_nodes": 0, "total_edges": 0}
    argv = ["code-review-graph", command, "--repo", str(tmp_path), "-q", *flag]
    with patch.object(sys, "argv", argv), \
            patch("code_review_graph.cli._ensure_project_marker"), \
            patch(
                "code_review_graph.tools.build.build_or_update_graph", return_value=result,
            ) as build:
        cli.main()
    kwargs = build.call_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "follow_symlinks"} == expected


def test_cli_watch_flag_reaches_watch(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    argv = ["code-review-graph", "watch", "--repo", ".", "--follow-symlinks"]
    with patch.object(sys, "argv", argv), \
            patch("code_review_graph.graph.GraphStore", return_value=MagicMock()), \
            patch("code_review_graph.incremental.get_db_path", return_value=MagicMock()), \
            patch("code_review_graph.incremental.watch") as watch:
        cli.main()
    assert watch.call_args.kwargs["follow_symlinks"] is True


def test_build_tool_passes_the_option(repo: Path) -> None:
    _built_tool_repo(repo)
    assert os.path.isfile(repo / ".code-review-graph" / "graph.db")
