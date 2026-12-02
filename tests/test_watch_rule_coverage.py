"""A rule refresh changes what the watcher indexes, not only batch filtering.

The shared watcher watches each root recursively and the handler applies the
ignore rules, so relaxing a rule needs no new watch: a later edit inside the
newly included tree is already delivered.
"""

import threading

import pytest
from watchdog.events import FileModifiedEvent

from code_review_graph import watch_registry
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import _create_watch_handler, clear_nested_ignore_cache


@pytest.fixture(autouse=True)
def fresh_cache():
    clear_nested_ignore_cache()
    yield
    clear_nested_ignore_cache()


def excluded_tree(root):
    config = root / ".code-review-graphignore"
    config.write_text("generated/\n")
    (root / "generated" / "0").mkdir(parents=True)
    source = root / "generated" / "0" / "user.py"
    source.write_text("def before(): return 1\n")
    return config, source


def test_relaxed_rule_indexes_the_existing_excluded_tree(tmp_path):
    config, source = excluded_tree(tmp_path)
    with GraphStore(tmp_path / "graph.db") as store:
        handler = _create_watch_handler(tmp_path, store, None)
        config.write_text("")
        handler.process([FileModifiedEvent(str(config))])
        handler.raise_if_failed()
        assert store.get_nodes_by_file(str(source))


def test_stricter_rule_keeps_a_new_tree_out_of_the_graph(tmp_path):
    config, _ = excluded_tree(tmp_path)
    with GraphStore(tmp_path / "graph.db") as store:
        handler = _create_watch_handler(tmp_path, store, None)
        excluded = tmp_path / "newly_blocked"
        excluded.mkdir()
        (excluded / "user.py").write_text("def excluded(): return 1\n")
        config.write_text("generated/\nnewly_blocked/\n")
        handler.process([FileModifiedEvent(str(config))])
        handler.raise_if_failed()
        assert store.get_all_files() == []


def test_deep_edit_after_rule_relaxation_reaches_the_graph(tmp_path, monkeypatch):
    config, source = excluded_tree(tmp_path)
    monkeypatch.setattr("code_review_graph.incremental._DEBOUNCE_SECONDS", 0.02)
    updated = threading.Event()
    with GraphStore(tmp_path / "graph.db") as store:

        def callback(graph, **_batch):
            if any(node.name == "after" for node in graph.get_nodes_by_file(str(source))):
                updated.set()

        handler = _create_watch_handler(tmp_path, store, callback)
        config.write_text("")
        handler.process([FileModifiedEvent(str(config))])
        handler.raise_if_failed()
        handler.start()
        watch_registry.register("rule-test", handler.dispatch, [str(tmp_path)])
        try:
            source.write_text("def after(): return 12345\n")
            assert updated.wait(5), "the edit inside the newly included tree was not indexed"
            handler.raise_if_failed()
        finally:
            watch_registry.unregister("rule-test")
            handler.stop()
