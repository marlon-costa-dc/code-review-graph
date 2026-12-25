"""The watch debouncer must not lose a wake-up sent before it first waits.

PR #1108 review: watchdog 6.0.0's ``EventDebouncer.run`` starts with an
unconditional ``Condition.wait()``.  ``start()`` returns before the consumer
thread gets there, so an event (or a stop) delivered in between appends and
notifies nobody; the consumer then sleeps on a queued event until some other
event arrives, or never wakes to stop at all.  With the observer started
before startup work, that first event can be the only edit the user makes.

These tests hold the consumer thread *before* its run body, deliver exactly
one event (or the stop) through the production handler, then release it.
No second event, notification or polling tick is ever supplied.  The graph
update is stubbed, so no SQLite connection is involved.
"""

from __future__ import annotations

import threading
import time

import pytest
from watchdog.events import FileModifiedEvent

from code_review_graph import incremental
from code_review_graph.graph import GraphStore

_BOUND = incremental._DEBOUNCE_SECONDS + 5.0


@pytest.fixture
def held_debouncers(monkeypatch):
    """Start every debouncer thread held before its run body, until released."""
    release = threading.Event()
    stop_sent = threading.Event()
    held: list[threading.Thread] = []
    real_start = threading.Thread.start

    def start(self):
        if hasattr(self, "handle_event"):
            run, stop = self.run, self.stop

            def held_run():
                release.wait(_BOUND)
                run()

            def signalled_stop():
                stop()
                stop_sent.set()

            self.run, self.stop = held_run, signalled_stop
            held.append(self)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    return release, held, stop_sent


@pytest.fixture
def updates(monkeypatch):
    """Record graph updates instead of performing them."""
    calls: list[list[str]] = []
    done = threading.Event()

    def fake_update(repo_root, store, *, changed_files, **_kwargs):
        calls.append(list(changed_files))
        done.set()
        return {"files_updated": len(changed_files), "errors": []}

    monkeypatch.setattr(incremental, "incremental_update", fake_update)
    return calls, done


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "mod.py"
    path.write_text("def alphaHelper():\n    return 1\n", encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path):
    with GraphStore(tmp_path / "graph.db") as graph:
        yield graph


def _stop_bounded(handler) -> threading.Thread:
    """Stop the handler on a helper thread; a hang must fail the test, not wedge it."""
    stopper = threading.Thread(target=handler.stop, name="debouncer-stopper", daemon=True)
    stopper.start()
    stopper.join(_BOUND)
    return stopper


def test_event_queued_before_the_consumer_first_waits_is_processed(
    tmp_path, source, held_debouncers, updates, store,
):
    release, held, _stop_sent = held_debouncers
    calls, done = updates
    handler = incremental._create_watch_handler(tmp_path, store, None)
    handler.start()
    try:
        assert len(held) == 1, "the debouncer thread was not intercepted"
        assert held[0].is_alive()
        # Queued and notified while the consumer cannot yet be waiting.
        handler.dispatch(FileModifiedEvent(str(source)))
        release.set()

        processed = done.wait(_BOUND)
        pending = len(getattr(held[0], "_events", []))
        assert processed, (
            f"single event processed: False; events still pending: {pending}"
        )
        assert calls == [["mod.py"]]
        handler.raise_if_failed()
    finally:
        release.set()
        stopper = _stop_bounded(handler)
    assert not stopper.is_alive(), "stopping the debouncer hung"
    assert not held[0].is_alive()


def test_stop_before_the_consumer_first_waits_does_not_hang(
    tmp_path, held_debouncers, updates, store,
):
    release, held, stop_sent = held_debouncers
    calls, _done = updates
    handler = incremental._create_watch_handler(tmp_path, store, None)
    handler.start()
    assert len(held) == 1
    stopper = threading.Thread(target=handler.stop, name="debouncer-stopper", daemon=True)
    stopper.start()
    # The stop is signalled while the consumer cannot yet be waiting.
    assert stop_sent.wait(_BOUND), "stop() itself never returned"
    release.set()
    stopper.join(_BOUND)
    assert not stopper.is_alive(), "a stop sent before the first wait was lost"
    assert not held[0].is_alive()
    assert calls == []


def test_a_busy_checkout_does_not_stop_the_thread_that_serves_the_others(tmp_path, monkeypatch):
    """``watch --manifest`` delivers the events of every checkout from one thread."""
    batches: dict[str, list[list[str]]] = {"busy": [], "other": []}
    arrived = {name: threading.Semaphore(0) for name in batches}
    release = threading.Event()

    def update(repo_root, store, *, changed_files, **_kwargs):
        batches[repo_root.name].append(list(changed_files))
        arrived[repo_root.name].release()
        if repo_root.name == "busy":
            release.wait(_BOUND * 3)
        return {"files_updated": len(changed_files), "errors": []}

    monkeypatch.setattr(incremental, "incremental_update", update)
    monkeypatch.setattr(incremental, "_DEBOUNCE_SECONDS", 0.05)
    stores, handlers, events = [], {}, {}
    for name in batches:
        root = tmp_path / name
        root.mkdir()
        for module in ("first.py", "second.py"):
            (root / module).write_text("X = 1\n", encoding="utf-8")
        # Apart, so that the write lock of one graph does not hold the other batch.
        stores.append(GraphStore(tmp_path / f"{name}-data" / "graph.db"))
        handlers[name] = incremental._create_watch_handler(root, stores[-1], None)
        handlers[name].start()
        events[name] = [
            FileModifiedEvent(str(root / module)) for module in ("first.py", "second.py")
        ]

    def deliver():
        handlers["busy"].dispatch(events["busy"][1])
        handlers["other"].dispatch(events["other"][0])

    delivery = threading.Thread(target=deliver, name="one-delivery-thread", daemon=True)
    try:
        handlers["busy"].dispatch(events["busy"][0])
        assert arrived["busy"].acquire(timeout=_BOUND), "the first batch never ran"
        delivery.start()
        assert arrived["other"].acquire(timeout=_BOUND), "a busy checkout stopped the delivery"
        assert batches == {"busy": [["first.py"]], "other": [["first.py"]]}
        release.set()
        assert arrived["busy"].acquire(timeout=_BOUND), "an event during a batch was lost"
        assert batches["busy"] == [["first.py"], ["second.py"]]
    finally:
        release.set()
        stoppers = [_stop_bounded(handler) for handler in handlers.values()]
        for store in stores:
            store.close()
    assert not any(stopper.is_alive() for stopper in stoppers)


def test_events_and_a_stop_get_through_while_a_batch_or_the_quiet_pass_runs():
    """Work still runs one piece at a time, and a stop waits for the piece that runs."""
    log: list[str] = []
    running, go_on = threading.Semaphore(0), threading.Semaphore(0)

    def work(name: str) -> None:
        log.append(f"begin {name}")
        running.release()
        log.append(f"end {name}" if go_on.acquire(timeout=_BOUND) else f"{name} timed out")

    def settle() -> bool:
        work("quiet pass")
        return True

    def wait_for_work() -> None:
        assert running.acquire(timeout=_BOUND), f"nothing ran after {log}"

    debouncer = incremental._WatchDebouncer(0.05, lambda _events: work("batch"), settle, 0.2)
    debouncer.start()
    try:
        debouncer.handle_event("mod.py")
        wait_for_work()
        debouncer.handle_event("mod.py")  # the same file, during its own batch
        assert not running.acquire(timeout=0.2), "a second batch began during the first"
        go_on.release()
        wait_for_work()
        go_on.release()
        wait_for_work()
        debouncer.handle_event("mod.py")  # during the quiet pass
        go_on.release()
        wait_for_work()
        debouncer.handle_event("mod.py")  # the stop drops it
        debouncer.stop()
        debouncer.join(0.2)
        assert debouncer.is_alive(), "a stop did not wait for the batch"
    finally:
        debouncer.stop()
        go_on.release()
        debouncer.join(_BOUND)
    assert not debouncer.is_alive()
    steps = ("batch", "batch", "quiet pass", "batch")
    assert log == [f"{edge} {step}" for step in steps for edge in ("begin", "end")]


def test_a_stop_as_the_quiet_interval_ends_starts_no_quiet_pass(monkeypatch):
    passes: list[str] = []

    def settle():
        passes.append("quiet pass")
        return True

    debouncer = incremental._WatchDebouncer(0.05, lambda _events: None, settle, 0.1)
    wait = debouncer._cond.wait

    def wait_then_stop(timeout=None):
        woken = wait(timeout)
        if timeout == 0.1:  # the stop gets the condition before the wait has it back
            debouncer.stop()
        return woken

    monkeypatch.setattr(debouncer._cond, "wait", wait_then_stop)
    debouncer.start()
    debouncer.handle_event("mod.py")
    debouncer.join(_BOUND)
    assert not debouncer.is_alive()
    assert passes == []


def test_an_error_that_leaves_a_batch_is_the_one_reported_and_frees_the_condition(monkeypatch):
    reported: list[type[BaseException]] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: reported.append(args.exc_type))

    def fail(_events):
        raise ValueError("boom")

    debouncer = incremental._WatchDebouncer(0.05, fail)
    debouncer.start()
    debouncer.handle_event("mod.py")
    debouncer.join(_BOUND)
    assert not debouncer.is_alive()
    assert reported == [ValueError]
    assert debouncer._cond.acquire(timeout=_BOUND), "the failed batch kept the condition"
    debouncer._cond.release()


def test_debouncer_coalesces_a_burst_in_arrival_order_and_restarts_its_timer():
    batches: list[list[str]] = []
    batch_seen = threading.Event()

    def callback(events):
        batches.append(list(events))
        batch_seen.set()

    debouncer = incremental._WatchDebouncer(0.3, callback)
    debouncer.start()
    try:
        started = time.monotonic()
        for name in ("c", "a", "c", "b", "a"):
            debouncer.handle_event(name)
            time.sleep(0.1)  # each event restarts the quiet interval
        assert batch_seen.wait(5)
        elapsed = time.monotonic() - started
        assert batches == [["c", "a", "b"]]
        assert elapsed >= 0.4 + 0.3, "the batch fired before a full quiet interval"

        batch_seen.clear()
        debouncer.handle_event("d")
        assert batch_seen.wait(5)
        assert batches == [["c", "a", "b"], ["d"]]
    finally:
        debouncer.stop()
        debouncer.join(5)
    assert not debouncer.is_alive()
