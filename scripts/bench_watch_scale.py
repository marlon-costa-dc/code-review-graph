"""Measure how file-watch backends scale with the number of watched roots.

Each run watches N synthetic roots with one backend and reports, as JSON:
threads, RSS, open fds, inotify watches, startup time, event latency
(p50/p99) and how many events of a burst arrived.

    python scripts/bench_watch_scale.py --backend watchdog-shared --roots 69

Backends:
  watchdog-per-root  one Observer per root (what ``watch --manifest`` does today)
  watchdog-shared    one Observer, one recursive schedule per root
  watchfiles         one Rust notify watcher over every root
  watchman           pywatchman subscriptions against the watchman daemon
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty, Queue


def make_roots(base: Path, roots: int, dirs: int, files: int) -> list[Path]:
    created = []
    for r in range(roots):
        root = base / f"root{r:04d}"
        if not root.exists():
            for d in range(dirs):
                sub = root / f"pkg{d:03d}"
                sub.mkdir(parents=True)
                for f in range(files):
                    (sub / f"m{f:03d}.py").write_text("x = 1\n")
        created.append(root)
    return created


def process_sample() -> dict[str, int]:
    status = dict(
        line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines()
    )
    watches = 0
    for fd in os.listdir("/proc/self/fdinfo"):
        try:
            watches += Path(f"/proc/self/fdinfo/{fd}").read_text().count("inotify wd:")
        except OSError:
            continue
    return {
        "threads": int(status["Threads"]),
        "rss_kib": int(status["VmRSS"].split()[0]),
        "fds": len(os.listdir("/proc/self/fd")),
        "inotify_watches": watches,
    }


def start_watchdog(roots: list[Path], events: Queue, shared: bool) -> callable:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event):
            events.put((event.src_path, time.monotonic()))

    observers = []
    handler = Handler()
    if shared:
        observer = Observer()
        for root in roots:
            observer.schedule(handler, str(root), recursive=True)
        observers.append(observer)
    else:
        for root in roots:
            observer = Observer()
            observer.schedule(handler, str(root), recursive=True)
            observers.append(observer)
    for observer in observers:
        observer.start()

    def stop() -> None:
        for observer in observers:
            observer.stop()
        for observer in observers:
            observer.join()

    return stop


def start_watchfiles(roots: list[Path], events: Queue) -> callable:
    import watchfiles

    stopping = threading.Event()

    def run() -> None:
        for changes in watchfiles.watch(
            *roots, stop_event=stopping, debounce=0, step=5, yield_on_timeout=False
        ):
            now = time.monotonic()
            for _, path in changes:
                events.put((path, now))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join()

    return stop


def start_watchman(roots: list[Path], events: Queue) -> callable:
    import pywatchman

    client = pywatchman.client(timeout=600)
    names = []
    for index, root in enumerate(roots):
        watch = client.query("watch-project", str(root))
        name = f"bench{index}"
        client.query(
            "subscribe", watch["watch"], name,
            {"fields": ["name"], "relative_root": watch.get("relative_path", "")},
        )
        names.append((watch["watch"], name))
    stopping = threading.Event()

    def run() -> None:
        reader = pywatchman.client(timeout=1)
        for watched, name in names:
            reader.query("subscribe", watched, name, {"fields": ["name"]})
        while not stopping.is_set():
            try:
                reader.receive()
            except pywatchman.SocketTimeout:
                continue
            now = time.monotonic()
            for watched, name in names:
                for batch in reader.getSubscription(name, root=watched) or ():
                    for file_name in batch.get("files", ()):
                        events.put((os.path.join(watched, file_name), now))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join()
        for watched, _ in names:
            client.query("watch-del", watched)
        client.close()

    return stop


def wait_for(events: Queue, target: str, deadline: float) -> float | None:
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            path, seen = events.get(timeout=remaining)
        except Empty:
            return None
        if str(path).endswith(target):
            return seen
    return None


def drain(events: Queue) -> None:
    while True:
        try:
            events.get_nowait()
        except Empty:
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--backend", required=True,
        choices=("watchdog-per-root", "watchdog-shared", "watchfiles", "watchman"),
    )
    parser.add_argument("--roots", type=int, default=15)
    parser.add_argument("--dirs", type=int, default=40)
    parser.add_argument("--files", type=int, default=10)
    parser.add_argument("--touches", type=int, default=50)
    parser.add_argument("--burst", type=int, default=2000)
    parser.add_argument("--base", type=Path, default=Path(tempfile.gettempdir()) / "crg-bench")
    args = parser.parse_args()

    roots = make_roots(args.base, args.roots, args.dirs, args.files)
    baseline = process_sample()
    events: Queue = Queue()
    started = time.monotonic()
    if args.backend == "watchdog-per-root":
        stop = start_watchdog(roots, events, shared=False)
    elif args.backend == "watchdog-shared":
        stop = start_watchdog(roots, events, shared=True)
    elif args.backend == "watchfiles":
        stop = start_watchfiles(roots, events)
    else:
        stop = start_watchman(roots, events)
    time.sleep(1.0)
    startup = time.monotonic() - started - 1.0
    drain(events)
    running = process_sample()

    latencies, missed = [], 0
    for touch in range(args.touches):
        target = roots[touch % len(roots)] / "pkg000" / f"touch{touch:04d}.py"
        sent = time.monotonic()
        target.write_text(f"y = {touch}\n")
        seen = wait_for(events, target.name, sent + 5.0)
        if seen is None:
            missed += 1
        else:
            latencies.append((seen - sent) * 1000)
    drain(events)

    burst_dir = roots[-1] / f"burst{os.getpid()}"
    burst_dir.mkdir()
    time.sleep(0.5)
    drain(events)
    for index in range(args.burst):
        (burst_dir / f"b{index:05d}.py").write_text("z = 0\n")
    seen_paths: set[str] = set()
    quiet_until = time.monotonic() + 3.0
    while time.monotonic() < quiet_until:
        try:
            path, _ = events.get(timeout=0.2)
        except Empty:
            continue
        if str(burst_dir) in str(path) and str(path).endswith(".py"):
            seen_paths.add(str(path))
            quiet_until = time.monotonic() + 1.0
    stop()

    latencies.sort()
    print(json.dumps({
        "backend": args.backend,
        "roots": args.roots,
        "dirs_per_root": args.dirs,
        "startup_s": round(startup, 3),
        "threads_added": running["threads"] - baseline["threads"],
        "rss_added_kib": running["rss_kib"] - baseline["rss_kib"],
        "fds_added": running["fds"] - baseline["fds"],
        "inotify_watches": running["inotify_watches"],
        "latency_ms_p50": round(statistics.median(latencies), 1) if latencies else None,
        "latency_ms_p99": round(latencies[int(len(latencies) * 0.99) - 1], 1)
        if latencies else None,
        "touches_missed": missed,
        "burst_sent": args.burst,
        "burst_seen": len(seen_paths),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
