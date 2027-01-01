"""``alias.Inner.method()`` reaches the method the facade class inherits."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update

_FILES = {
    "pkg/release.py": (
        "class Release:\n    @classmethod\n    def generate(cls):\n        return 1\n"
    ),
    "pkg/helpers.py": ("from pkg.release import Release\n\n\nclass Helpers(Release):\n    pass\n"),
    "pkg/facade.py": (
        "from pkg.helpers import Helpers\n\n\n"
        "class Utilities:\n"
        "    class Infra(Helpers):\n"
        "        pass\n\n\n"
        "u = Utilities\n"
    ),
    "pkg/__init__.py": "from pkg.facade import u\n",
    "lazy/__init__.py": (
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from pkg.facade import u\n"
    ),
    "consumer.py": (
        "from pkg import u\n\n\n"
        "def direct():\n"
        "    u.Infra.generate()\n\n\n"
        "def missing_segment():\n"
        "    u.Other.generate()\n\n\n"
        "def rebound(u):\n"
        "    u.Infra.generate()\n"
    ),
    "lazy_consumer.py": (
        "from lazy import u\n\n\ndef through_type_checking():\n    u.Infra.generate()\n"
    ),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _callers(store: GraphStore, root: Path) -> set[str]:
    target = f"{(root / 'pkg/release.py').resolve().as_posix()}::Release.generate"
    return {
        edge.source_qualified.rpartition("::")[2]
        for edge in store.get_edges_by_target(target)
        if edge.kind == "CALLS"
    }


@pytest.fixture
def built(tmp_path):
    _write(tmp_path, _FILES)
    (tmp_path / ".git").mkdir()
    store = GraphStore(tmp_path / "graph.db")
    full_build(tmp_path, store)
    yield store, tmp_path
    store.close()


def test_facade_call_resolves_to_the_inherited_method(built):
    store, root = built

    assert _callers(store, root) == {"direct", "through_type_checking"}


def test_broken_chain_returns_the_call_to_its_bare_name(built):
    store, root = built
    (root / "pkg/facade.py").write_text(
        "class Utilities:\n    pass\n\n\nu = Utilities\n", encoding="utf-8"
    )

    incremental_update(root, store, changed_files=["pkg/facade.py"])

    assert _callers(store, root) == set()
