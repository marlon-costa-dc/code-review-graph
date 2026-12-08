"""Generation retention: collection is set-based and keeps every live payload."""

from __future__ import annotations

import sqlite3

from code_review_graph import shared_generations

LIVE, DEAD_OLD, DEAD_NEW = 1, 2, 3
SHARED, LIVE_ONLY, DEAD_ONLY, NEW_ONLY = 10, 11, 12, 13


def _store() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    shared_generations.initialize(conn)
    conn.executemany(
        "INSERT INTO crg_generation_payloads (id, digest, data) VALUES (?, ?, ?)",
        [(SHARED, b"s", "s" * 10), (LIVE_ONLY, b"l", "l" * 20),
         (DEAD_ONLY, b"d", "d" * 40), (NEW_ONLY, b"n", "n" * 30)],
    )
    conn.executemany(
        "INSERT INTO crg_graph_generations (id, digest) VALUES (?, ?)",
        [(LIVE, b"g1"), (DEAD_OLD, b"g2"), (DEAD_NEW, b"g3")],
    )
    conn.executemany(
        "INSERT INTO crg_generation_members VALUES (?, ?, 1)",
        [(LIVE, SHARED), (LIVE, LIVE_ONLY), (DEAD_OLD, SHARED), (DEAD_OLD, DEAD_ONLY),
         (DEAD_NEW, NEW_ONLY)],
    )
    conn.execute(
        "INSERT INTO crg_generation_bindings VALUES (x'00', 'refs/heads/main', 'h', 't', ?)",
        (LIVE,),
    )
    conn.executemany(
        "INSERT INTO crg_generation_unbound VALUES (?, ?)",
        [(DEAD_OLD, 1.0), (DEAD_NEW, 2.0)],
    )
    return conn


def _ids(conn: sqlite3.Connection, sql: str) -> set[int]:
    return {row[0] for row in conn.execute(sql)}


def test_collecting_every_dead_generation_keeps_payloads_a_live_one_shares():
    conn = _store()

    count, reclaimed, budget = shared_generations.prune(
        conn, days=0, percent=10, max_bytes=1 << 20, apply=True,
    )

    assert (count, reclaimed, budget) == (2, 30 + 40, 0)
    assert _ids(conn, "SELECT id FROM crg_graph_generations") == {LIVE}
    assert _ids(conn, "SELECT id FROM crg_generation_payloads") == {SHARED, LIVE_ONLY}
    assert _ids(conn, "SELECT generation_id FROM crg_generation_unbound") == set()
    assert not conn.execute("SELECT 1 FROM sqlite_temp_schema").fetchone()


def test_a_report_changes_nothing():
    conn = _store()

    count, reclaimed, _ = shared_generations.prune(
        conn, days=0, percent=10, max_bytes=1 << 20, apply=False,
    )

    assert (count, reclaimed) == (2, 70)
    assert _ids(conn, "SELECT id FROM crg_graph_generations") == {LIVE, DEAD_OLD, DEAD_NEW}


def test_the_budget_keeps_recent_history_and_is_capped_by_max_bytes():
    conn = _store()

    # Releasing the oldest 40 bytes leaves exactly the newer 30-byte budget.
    assert shared_generations.prune(
        conn, days=36500, percent=100, max_bytes=1 << 20, apply=False,
    ) == (1, 40, 30)

    # The percentage is rounded down only after summing all live bytes.
    assert shared_generations.prune(
        conn, days=36500, percent=39, max_bytes=4, apply=False,
    ) == (2, 70, 4)
    assert shared_generations.prune(
        conn, days=36500, percent=100, max_bytes=5, apply=False,
    ) == (2, 70, 5)


def test_expiry_only_reclaims_the_last_dead_reference():
    conn = _store()
    conn.execute("INSERT INTO crg_generation_members VALUES (?, ?, 3)", (DEAD_NEW, DEAD_ONLY))
    conn.execute("UPDATE crg_generation_unbound SET since=unixepoch('now') WHERE generation_id=?",
                 (DEAD_NEW,))
    conn.execute("UPDATE crg_generation_payloads SET data=? WHERE id=?", ("l" * 100, LIVE_ONLY))
    for apply in (False, True):
        assert shared_generations.prune(
            conn, days=1, percent=100, max_bytes=128, apply=apply,
        ) == (1, 0, 110)
    assert _ids(conn, "SELECT id FROM crg_graph_generations") == {LIVE, DEAD_NEW}
    assert _ids(conn, "SELECT id FROM crg_generation_payloads") == {
        SHARED, LIVE_ONLY, DEAD_ONLY, NEW_ONLY,
    }
