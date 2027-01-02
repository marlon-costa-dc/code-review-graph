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


_RUN = "        def run(self):\n            return 1\n"

# name -> (defining files, consumer body, {method: callers expected to reach it})
_CASES = {
    "sibling_nested_classes": (
        {
            "app.py": (
                f"class Utilities:\n    class A:\n{_RUN}\n    class B:\n{_RUN}\n\nu = Utilities\n"
            )
        },
        (
            "def a():\n    u.A.run()\n\n\n"
            "def b():\n    u.B.run()\n\n\n"
            "def both():\n    u.A.run(), u.B.run()\n"
        ),
        {"app.py::A.run": {"a"}, "app.py::B.run": {"b"}},
    ),
    "dotted_base_keeps_its_prefix": (
        {
            "core.py": f"class Web:\n    class Runner:\n{_RUN}",
            "app.py": (
                "from core import Web\n\n\n"
                f"class Tools:\n    class Runner:\n{_RUN}\n\n"
                "class Utilities:\n    class Job(Web.Runner):\n        pass\n\n\n"
                "u = Utilities\n"
            ),
        },
        "def job():\n    u.Job.run()\n",
        {"core.py::Runner.run": {"job"}, "app.py::Runner.run": set()},
    ),
    "dotted_base_named_like_the_class": (
        {
            "core.py": f"class Base:\n    class Infra:\n{_RUN}",
            "mix.py": "class Mixin:\n    def run(self):\n        return 2\n",
            "app.py": (
                "from core import Base\nfrom mix import Mixin\n\n\n"
                "class Utilities:\n    class Infra(Base.Infra, Mixin):\n        pass\n\n\n"
                "u = Utilities\n"
            ),
        },
        "def infra():\n    u.Infra.run()\n",
        {"core.py::Infra.run": {"infra"}, "mix.py::Mixin.run": set()},
    ),
    "nearest_class_rebinds_the_name": (
        {
            "core.py": f"class Parent:\n    class Infra:\n{_RUN}",
            "app.py": (
                "from core import Parent\n\n\nclass Other:\n    pass\n\n\n"
                "class Utilities(Parent):\n    Infra = Other\n\n\nu = Utilities\n"
            ),
        },
        "def infra():\n    u.Infra.run()\n",
        {"core.py::Infra.run": set()},
    ),
    "nearest_class_rebinds_by_expression": (
        {
            "core.py": f"class Parent:\n    class Infra:\n{_RUN}",
            "app.py": (
                "from core import Parent\n\n\nclass Other:\n    pass\n\n\n"
                "class Utilities(Parent):\n    Infra = Other if Other else None\n\n\n"
                "u = Utilities\n"
            ),
        },
        "def infra():\n    u.Infra.run()\n",
        {"core.py::Infra.run": set()},
    ),
    "local_name_hides_the_import": (
        {"app.py": f"class Utilities:\n    class A:\n{_RUN}\n\nu = Utilities\n"},
        (
            "def loop(items):\n    for u in items:\n        u.A.run()\n\n\n"
            "def anonymous():\n    return lambda u: u.A.run()\n\n\n"
            "def comprehension(items):\n    return [u.A.run() for u in items]\n"
        ),
        {"app.py::A.run": set()},
    ),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_chain_reaches_only_the_class_the_language_would(tmp_path, case):
    files, consumer, expected = _CASES[case]
    _write(tmp_path, {**files, "consumer.py": f"from app import u\n\n\n{consumer}"})
    (tmp_path / ".git").mkdir()
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        found = {
            method: {
                edge.source_qualified.rpartition("::")[2]
                for edge in store.get_edges_by_target(
                    f"{(tmp_path / method.partition('::')[0]).resolve().as_posix()}"
                    f"::{method.partition('::')[2]}"
                )
                if edge.kind == "CALLS"
            }
            for method in expected
        }

    assert found == expected


def test_chain_from_a_name_that_is_not_an_indexed_class_stays_bare(tmp_path):
    (tmp_path / "test_app.py").write_text(
        "from lib import m, x\n\n\n"
        "class TestOuter:\n"
        "    @staticmethod\n"
        "    def test_build() -> None:\n"
        '        """Build."""\n\n'
        "        class Options(m.ContractModel):\n"
        "            label: str\n\n"
        "        class Service(x):\n"
        "            options: Options = m.Field(description='o')\n\n"
        "        label = 'a'\n"
        "        service = Service(options=Options(label=label))\n"
        "        expected = (\n"
        "            label.strip() if Options.model_config.get('strip') else label\n"
        "        )\n"
        "        assert service, expected\n",
        encoding="utf-8",
    )
    (tmp_path / ".git").mkdir()
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        store.refresh_target_resolution()

        assert [e.kind for e in store.get_edges_by_target("get")] == ["CALLS"]


#: A workspace of two src-layout projects whose packages export lazily.
def _lazy_init(imports: dict[str, str]) -> str:
    """A package ``__init__`` that exports lazily and types under the guard."""
    guarded = "".join(f"    from {module} import {name}\n" for name, module in imports.items())
    return (
        "from typing import TYPE_CHECKING\n\n"
        "from base_pkg.lazy import install_lazy_exports\n\n"
        f"if TYPE_CHECKING:\n{guarded}\n"
        f"install_lazy_exports(__name__, globals(), {sorted(imports)!r})\n"
    )


_MONOREPO = {
    "base/pyproject.toml": '[project]\nname = "base-pkg"\n',
    "base/src/base_pkg/__init__.py": "",
    "base/src/base_pkg/lazy.py": "def install_lazy_exports(*args):\n    pass\n",
    "base/src/base_pkg/utilities.py": (
        "class BaseUtilities:\n    class Cli:\n        pass\n\n\nu = BaseUtilities\n"
    ),
    "app/pyproject.toml": '[project]\nname = "app-pkg"\n',
    "app/src/app_pkg/__init__.py": _lazy_init({"u": "app_pkg.utilities"}),
    "app/src/app_pkg/utilities.py": (
        "from base_pkg.utilities import BaseUtilities\n\n"
        "from app_pkg._utilities import Codegen, Release\n\n\n"
        "class Utilities(BaseUtilities):\n"
        "    class Infra(Codegen, Release):\n"
        "        pass\n\n\n"
        "u = Utilities\n"
    ),
    "app/src/app_pkg/_utilities/__init__.py": _lazy_init({
        "Codegen": "app_pkg._utilities.codegen",
        "Release": "app_pkg._utilities.release",
    }),
    "app/src/app_pkg/_utilities/codegen.py": "class Codegen:\n    pass\n",
    "app/src/app_pkg/_utilities/release.py": (
        "class Release:\n    @classmethod\n    def plan(cls):\n        return 1\n"
    ),
    "app/src/app_pkg/release/__init__.py": "",
    "app/src/app_pkg/release/plan.py": (
        "from app_pkg import u\n\n\n"
        "class Plan:\n"
        "    @staticmethod\n"
        "    def run():\n"
        "        return u.Infra.plan()\n"
    ),
}


@pytest.mark.parametrize(
    "local_import",
    ["", "\n\ndef other():\n    from app_pkg.other import Release\n    return Release\n"],
    ids=["plain", "function_import_of_the_same_name"],
)
def test_chain_resolves_through_lazy_packages_of_a_monorepo(tmp_path, local_import):
    utilities = _MONOREPO["app/src/app_pkg/utilities.py"] + local_import
    _write(
        tmp_path,
        {
            **_MONOREPO,
            "app/src/app_pkg/utilities.py": utilities,
            "app/src/app_pkg/other.py": "class Release:\n    pass\n",
        },
    )
    (tmp_path / ".git").mkdir()
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        release = (tmp_path / "app/src/app_pkg/_utilities/release.py").resolve()
        callers = {
            edge.source_qualified.rpartition("::")[2]
            for edge in store.get_edges_by_target(f"{release.as_posix()}::Release.plan")
            if edge.kind == "CALLS"
        }

    assert callers == {"Plan.run"}


def test_broken_chain_returns_the_call_to_its_bare_name(built):
    store, root = built
    (root / "pkg/facade.py").write_text(
        "class Utilities:\n    pass\n\n\nu = Utilities\n", encoding="utf-8"
    )

    incremental_update(root, store, changed_files=["pkg/facade.py"])

    assert _callers(store, root) == set()
