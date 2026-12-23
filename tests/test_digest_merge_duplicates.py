"""DigestPhase.merge_duplicates: distinct values never merge, the newest record survives, no O(n^2) scan."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from reflection import digest  # noqa: E402
from reflection.digest import DigestPhase  # noqa: E402

BULK_ROWS = 6000
BULK_TIME_BUDGET_SEC = 20.0


def _connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE knowledge(id INTEGER PRIMARY KEY, type TEXT, content TEXT, project TEXT, tags TEXT, "
        "confidence REAL, recall_count INT, created_at TEXT, status TEXT, superseded_by INT)"
    )
    conn.execute(
        "CREATE TABLE knowledge_nodes(knowledge_id INT, node_id TEXT, role TEXT, strength REAL, "
        "UNIQUE(knowledge_id, node_id, role))"
    )
    return conn


@pytest.fixture
def db():
    conn = _connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def file_db(tmp_path):
    path = tmp_path / "memory.db"
    conn = _connect(str(path))
    yield conn, path
    conn.close()


def _add(db, kid, content, created, recalls=0, project="p", ktype="fact"):
    db.execute(
        "INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?,NULL)",
        (kid, ktype, content, project, "[]", 1.0, recalls, created, "active"),
    )


def _state(db):
    return {r["id"]: (r["status"], r["superseded_by"], r["recall_count"]) for r in db.execute("SELECT * FROM knowledge")}


def test_different_numbers_are_not_duplicates(db):
    for kid, rpm, day in ((1, 100, "03"), (2, 500, "02"), (3, 900, "01")):
        _add(db, kid, f"API rate limit for service A is {rpm} requests per minute in production",
             f"2026-03-{day}", recalls=5 if kid == 2 else 0)
    assert DigestPhase(db).merge_duplicates() == 0
    assert {v[0] for v in _state(db).values()} == {"active"}


def test_negation_flips_meaning_and_blocks_merge(db):
    _add(db, 1, "The nightly backup job is enabled for the production database cluster", "2026-03-02")
    _add(db, 2, "The nightly backup job is not enabled for the production database cluster", "2026-03-01")
    assert DigestPhase(db).merge_duplicates() == 0


def test_newest_survives_even_if_older_has_more_recalls(db):
    text = "Deploys go through the blue green pipeline and finish within ten minutes"
    _add(db, 1, text, "2026-03-03", recalls=0)
    _add(db, 2, text + ".", "2026-03-02", recalls=7)
    assert DigestPhase(db).merge_duplicates() == 1
    state = _state(db)
    assert state[1] == ("active", None, 7)
    assert state[2][:2] == ("superseded", 1)


def test_supersede_never_points_at_a_dead_record(db):
    base = "The staging environment is rebuilt from the main branch every night at three"
    _add(db, 1, base, "2026-03-04")
    _add(db, 2, base + ".", "2026-03-03", recalls=9)
    _add(db, 3, base + "!", "2026-03-02")
    _add(db, 4, base + "?", "2026-03-01", recalls=2)
    DigestPhase(db).merge_duplicates()
    state = _state(db)
    for kid, (status, target, _) in state.items():
        if status == "superseded":
            assert state[target][0] == "active", f"{kid} -> {target} is dead"
    assert sum(1 for v in state.values() if v[0] == "active") == 1
    assert state[1][2] == 11


def test_existing_chain_is_repointed_to_the_survivor(db):
    base = "Alerts are routed to the on call engineer through the paging service"
    _add(db, 1, base, "2026-03-03")
    _add(db, 2, base + ".", "2026-03-02")
    _add(db, 3, "Totally different historical note about the cache layer size", "2026-02-01")
    db.execute("UPDATE knowledge SET status='superseded', superseded_by=2 WHERE id=3")
    DigestPhase(db).merge_duplicates()
    assert _state(db)[3][:2] == ("superseded", 1)


def test_exact_duplicates_collapse_and_other_projects_are_untouched(db):
    text = "Use connection pooling with a maximum of twenty connections per service"
    for kid in (1, 2, 3):
        _add(db, kid, text, f"2026-03-0{kid}")
    _add(db, 4, text, "2026-03-01", project="other")
    assert DigestPhase(db).merge_duplicates() == 2
    state = _state(db)
    assert state[3][0] == "active" and state[4][0] == "active"
    assert state[1][0] == state[2][0] == "superseded"
    assert state[1][1] == 3 and state[2][1] == 3


def test_blocking_avoids_all_pairs_comparison(db, monkeypatch):
    calls = {"n": 0}
    real = digest.SequenceMatcher

    class Counting(real):
        def __init__(self, *args, **kwargs):
            calls["n"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(digest, "SequenceMatcher", Counting)
    started = time.monotonic()
    rows = [(i, f"unique topic{i} with word{i} and detail{i} for item{i} describing component{i} behaviour",
             f"2026-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}Z") for i in range(BULK_ROWS)]
    db.executemany(
        "INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?,NULL)",
        [(i, "fact", c, "p", "[]", 1.0, 0, t, "active") for i, c, t in rows],
    )
    assert DigestPhase(db).merge_duplicates() == 0
    assert time.monotonic() - started < BULK_TIME_BUDGET_SEC
    assert calls["n"] < BULK_ROWS * 5  # all-pairs would be ~18 million


def test_value_signature_is_computed_once_per_record(db, monkeypatch):
    row_count = 300
    for row_id in range(row_count):
        # Each region is indexed and produces all pairs among its 75 rows.
        region = ("east", "west", "north", "south")[row_id % 4]
        _add(db, row_id, f"Production API rate limit in the {region} region is {100 + row_id} requests per minute",
             "2026-03-01")

    real = digest.value_signature
    calls = 0

    def counting_signature(content):
        nonlocal calls
        calls += 1
        return real(content)

    monkeypatch.setattr(digest, "value_signature", counting_signature)
    assert DigestPhase(db).merge_duplicates() == 0
    assert calls <= row_count


def test_near_duplicates_with_one_typo_are_still_found(db):
    _add(db, 1, "The release train leaves every second Tuesday after the QA signoff", "2026-03-02")
    _add(db, 2, "The release train leaves every second Tuesday after the QA sign off", "2026-03-01")
    assert DigestPhase(db).merge_duplicates() == 1


def test_pairs_are_computed_outside_the_write_transaction(db, monkeypatch):
    _add(db, 1, "The release train leaves every second Tuesday after the QA signoff", "2026-03-02", recalls=1)
    _add(db, 2, "The release train leaves every second Tuesday after the QA signoff", "2026-03-01", recalls=2)
    _add(db, 3, "Staging deploys need a green smoke suite before promotion", "2026-03-02", project="q", recalls=3)
    _add(db, 4, "Staging deploys need a green smoke suite before promotion", "2026-03-01", project="q", recalls=4)
    db.commit()
    seen = []
    original = DigestPhase._duplicate_pairs

    def recording(group_rows, threshold):
        seen.append(db.in_transaction)
        return original(group_rows, threshold)

    monkeypatch.setattr(DigestPhase, "_duplicate_pairs", staticmethod(recording))

    assert DigestPhase(db).merge_duplicates() == 2
    assert seen == [False, False]
    assert _state(db) == {
        1: ("active", None, 3), 2: ("superseded", 1, 2),
        3: ("active", None, 7), 4: ("superseded", 3, 4),
    }


def _write_during_comparison(monkeypatch, path, sql, params):
    """Commit `sql` from a second connection while merge_duplicates compares (like RecallTouchBuffer)."""
    original = DigestPhase._duplicate_pairs

    def concurrent(group_rows, threshold):
        other = sqlite3.connect(str(path))
        other.execute(sql, params)
        other.commit()
        other.close()
        return original(group_rows, threshold)

    monkeypatch.setattr(DigestPhase, "_duplicate_pairs", staticmethod(concurrent))


def test_recall_touch_committed_during_comparison_is_kept(file_db, monkeypatch):
    db, path = file_db
    text = "The release train leaves every second Tuesday after the QA signoff"
    _add(db, 1, text, "2026-03-02", recalls=1)
    _add(db, 2, text, "2026-03-01", recalls=2)
    db.commit()
    _write_during_comparison(monkeypatch, path, "UPDATE knowledge SET recall_count=recall_count+? WHERE id=?", (5, 1))

    assert DigestPhase(db).merge_duplicates() == 1
    assert _state(db) == {1: ("active", None, 8), 2: ("superseded", 1, 2)}


def test_duplicate_superseded_elsewhere_during_comparison_is_skipped(file_db, monkeypatch):
    db, path = file_db
    text = "The release train leaves every second Tuesday after the QA signoff"
    _add(db, 1, text, "2026-03-02", recalls=1)
    _add(db, 2, text, "2026-03-01", recalls=2)
    _add(db, 3, "Totally different note about the cache layer size", "2026-03-01")
    db.commit()
    _write_during_comparison(
        monkeypatch, path, "UPDATE knowledge SET status='superseded', superseded_by=? WHERE id=?", (3, 2)
    )

    assert DigestPhase(db).merge_duplicates() == 0
    assert _state(db) == {1: ("active", None, 1), 2: ("superseded", 3, 2), 3: ("active", None, 0)}


def test_keeper_superseded_elsewhere_during_comparison_is_skipped(file_db, monkeypatch):
    db, path = file_db
    text = "The release train leaves every second Tuesday after the QA signoff"
    _add(db, 1, text, "2026-03-02", recalls=1)
    _add(db, 2, text, "2026-03-01", recalls=2)
    _add(db, 3, "Totally different note about the cache layer size", "2026-03-01")
    db.commit()
    _write_during_comparison(
        monkeypatch, path, "UPDATE knowledge SET status='superseded', superseded_by=? WHERE id=?", (3, 1)
    )

    assert DigestPhase(db).merge_duplicates() == 0
    assert _state(db) == {1: ("superseded", 3, 1), 2: ("active", None, 2), 3: ("active", None, 0)}
