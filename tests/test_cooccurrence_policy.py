"""Co-occurrence evidence and fanout policy regression tests."""
import json
import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from reflection.synthesize import SynthesizePhase
from reflection.digest import DigestPhase


@pytest.fixture
def graph():
    # Exercise the real writer with its relevant storage contract only.
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE knowledge(id INTEGER PRIMARY KEY, created_at TEXT, status TEXT);
        CREATE TABLE knowledge_nodes(knowledge_id INTEGER, node_id TEXT);
        CREATE TABLE graph_edges(id TEXT PRIMARY KEY, source_id TEXT, target_id TEXT,
            relation_type TEXT, weight REAL, context TEXT, created_at TEXT,
            last_reinforced_at TEXT, reinforcement_count INTEGER DEFAULT 0);
        CREATE INDEX edges_pair ON graph_edges(source_id, target_id, relation_type);
    """)
    yield db
    db.close()


def evidence(db, nodes, count=3, status="active", days=0):
    stamp = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = []
    for _ in range(count):
        kid = db.execute("INSERT INTO knowledge(created_at,status) VALUES (?,?)", (stamp,status)).lastrowid
        db.executemany("INSERT INTO knowledge_nodes VALUES (?,?)", [(kid,n) for n in nodes])
        ids.append(kid)
    db.commit()
    return ids


def snapshot(db):
    return [tuple(r) for r in db.execute("SELECT * FROM graph_edges ORDER BY id")]


def test_unchanged_evidence_is_byte_stable(graph):
    evidence(graph, ["a", "b"])
    writer = SynthesizePhase(graph)
    assert writer.strengthen_cooccurrences() == 1
    first = snapshot(graph)
    for _ in range(4):
        assert writer.strengthen_cooccurrences() == 0
        assert snapshot(graph) == first


def test_new_support_credited_once_and_expiry_refreshes_without_weakening(graph):
    evidence(graph, ["a", "b"])
    writer = SynthesizePhase(graph)
    writer.strengthen_cooccurrences()
    evidence(graph, ["a", "b"], count=1)
    assert writer.strengthen_cooccurrences(max_new_pairs_per_node=0) == 1
    row = graph.execute("SELECT * FROM graph_edges").fetchone()
    assert row["weight"] == pytest.approx(0.7)
    assert row["reinforcement_count"] == 1
    assert writer.strengthen_cooccurrences() == 0
    graph.execute("UPDATE knowledge SET status='archived'")
    assert writer.strengthen_cooccurrences() == 1
    expired = graph.execute("SELECT * FROM graph_edges").fetchone()
    assert json.loads(expired["context"])["support"] == 0
    assert expired["weight"] == row["weight"]
    assert expired["last_reinforced_at"] == row["last_reinforced_at"]
    assert expired["reinforcement_count"] == row["reinforcement_count"]
    assert writer.strengthen_cooccurrences() == 0
    assert graph.execute("SELECT COUNT(*) FROM graph_edges").fetchone()[0] == 1


def test_evidence_identity_changes_at_constant_support(graph):
    ids = evidence(graph, ["a", "b"])
    writer = SynthesizePhase(graph)
    writer.strengthen_cooccurrences()
    old = graph.execute("SELECT * FROM graph_edges").fetchone()
    graph.execute("UPDATE knowledge SET status='archived' WHERE id=?", (ids[0],))
    evidence(graph, ["a", "b"], count=1)
    assert writer.strengthen_cooccurrences() == 1
    new = graph.execute("SELECT * FROM graph_edges").fetchone()
    assert json.loads(old["context"])["evidence_sha256"] != json.loads(new["context"])["evidence_sha256"]
    assert new["weight"] == old["weight"]
    assert new["reinforcement_count"] == old["reinforcement_count"]


def test_cap_both_endpoints_and_deterministic_ties(graph):
    evidence(graph, list("abcdef"))
    writer = SynthesizePhase(graph)
    assert writer.strengthen_cooccurrences(max_new_pairs_per_node=1) == 3
    pairs = [(r[0],r[1]) for r in graph.execute("SELECT source_id,target_id FROM graph_edges ORDER BY source_id")]
    assert pairs == [("a","b"),("c","d"),("e","f")]
    before = set(pairs)
    assert writer.strengthen_cooccurrences(max_new_pairs_per_node=1) == 0
    after = {(r[0],r[1]) for r in graph.execute("SELECT source_id,target_id FROM graph_edges")}
    added = after - before
    assert len(added) == 0
    assert all(sum(n in pair for pair in added) <= 1 for n in "abcdef")


def test_strongest_candidates_first_and_existing_uncapped(graph):
    evidence(graph, ["a","b","c"])
    evidence(graph, ["a","c"],count=1)
    writer = SynthesizePhase(graph)
    writer.strengthen_cooccurrences(max_new_pairs_per_node=1)
    assert [(r[0],r[1]) for r in graph.execute("SELECT source_id,target_id FROM graph_edges")] == [("a","c")]
    evidence(graph, ["a","c"],count=1)
    writer.strengthen_cooccurrences(max_new_pairs_per_node=0)
    assert graph.execute("SELECT weight FROM graph_edges").fetchone()[0] == pytest.approx(0.8)


def test_legacy_reverse_pair_preserves_weight_and_telemetry(graph):
    evidence(graph, ["a","b"])
    graph.execute("INSERT INTO graph_edges VALUES ('old','b','a','mentioned_with',10,'Co-occurred in 99 knowledge records','old','old',20)")
    writer = SynthesizePhase(graph)
    assert writer.strengthen_cooccurrences(max_new_pairs_per_node=0) == 1
    row = graph.execute("SELECT * FROM graph_edges").fetchone()
    assert row["weight"] == 10
    assert row["last_reinforced_at"] == "old"
    assert row["reinforcement_count"] == 20
    assert json.loads(row["context"])["support"] == 3
    assert writer.strengthen_cooccurrences() == 0


def test_distinct_records_old_and_inactive_excluded_other_writers_unchanged(graph):
    evidence(graph, ["a","b"],count=1)
    graph.execute("INSERT INTO knowledge_nodes VALUES (1,'a')")
    evidence(graph, ["a","b"],count=8,status="archived")
    evidence(graph, ["a","b"],count=8,days=31)
    graph.execute("INSERT INTO graph_edges VALUES ('manual','a','b','uses',8,'manual','old','old',5)")
    graph.execute("INSERT INTO graph_edges VALUES ('foreign','c','d','mentioned_with',8,'manual','old','old',5)")
    before = snapshot(graph)
    assert SynthesizePhase(graph).strengthen_cooccurrences() == 0
    assert snapshot(graph) == before


def test_failures_rollback_all_writer_changes(graph):
    evidence(graph, ["a","b","c"])
    graph.execute("""CREATE TRIGGER fail_edge BEFORE INSERT ON graph_edges
        WHEN NEW.source_id='a' AND NEW.target_id='c'
        BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test failure"):
        SynthesizePhase(graph).strengthen_cooccurrences()
    assert snapshot(graph) == []
    assert graph.execute("SELECT COUNT(*) FROM sqlite_temp_master WHERE name='cooccurrence_support'").fetchone()[0] == 0


def test_default_cap_and_metadata_for_below_threshold_support(graph):
    evidence(graph, [f"n{i:02d}" for i in range(24)])
    writer = SynthesizePhase(graph)
    writer.strengthen_cooccurrences()
    counts = dict(graph.execute("""SELECT node,COUNT(*) FROM
        (SELECT source_id AS node FROM graph_edges UNION ALL SELECT target_id FROM graph_edges)
        GROUP BY node"""))
    assert max(counts.values()) == 10
    graph.execute("UPDATE knowledge SET status='archived' WHERE id=1")
    writer.strengthen_cooccurrences(max_new_pairs_per_node=0)
    rows = graph.execute("SELECT context FROM graph_edges").fetchall()
    assert all(json.loads(row[0])["support"] == 2 for row in rows)
    assert writer.strengthen_cooccurrences(max_new_pairs_per_node=0) == 0


@pytest.mark.parametrize("kwargs", [{"days":-1},{"min_count":0},{"max_new_pairs_per_node":-1}])
def test_invalid_policy(graph, kwargs):
    with pytest.raises(ValueError):
        SynthesizePhase(graph).strengthen_cooccurrences(**kwargs)


def test_legacy_low_weight_shrinking_support_does_not_reinforce(graph):
    evidence(graph, ["a","b"],count=10)
    graph.execute("INSERT INTO graph_edges VALUES ('old','a','b','mentioned_with',0.4,'Co-occurred in 10 knowledge records','old','old',20)")
    writer = SynthesizePhase(graph)
    writer.strengthen_cooccurrences()
    graph.execute("UPDATE knowledge SET status='archived' WHERE id=1")
    writer.strengthen_cooccurrences()
    row = graph.execute("SELECT * FROM graph_edges").fetchone()
    assert row["weight"] == 0.4
    assert row["last_reinforced_at"] == "old"
    assert row["reinforcement_count"] == 20
    assert json.loads(row["context"])["support"] == 9


def test_cognitive_action_context_and_telemetry_are_preserved(graph):
    evidence(graph, ["a","b"],count=10)
    graph.execute("INSERT INTO graph_edges VALUES ('cognitive','a','b','mentioned_with',0.4,'Co-occurred in successful action','old','old',20)")
    before = snapshot(graph)
    assert SynthesizePhase(graph).strengthen_cooccurrences() == 0
    assert snapshot(graph) == before


def test_concurrent_wal_writer_change_skips_stale_planned_edge(graph, tmp_path):
    evidence(graph, ["a", "b"], count=2)
    graph.execute("INSERT INTO graph_edges VALUES ('edge','a','b','mentioned_with',0.5,'Co-occurred in 2 knowledge records','old','old',0)")
    SynthesizePhase(graph).strengthen_cooccurrences()
    path = tmp_path / "concurrent.db"
    initial = sqlite3.connect(path)
    graph.backup(initial)
    initial.execute("PRAGMA journal_mode=WAL")
    initial.close()
    newer = sqlite3.connect(path)
    newer.row_factory = sqlite3.Row

    class Interleaved(sqlite3.Connection):
        injected = False

        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql.startswith("CREATE TEMP TABLE cooccurrence_support") and not self.injected:
                self.injected = True
                evidence(newer, ["a", "b"], count=2)
                assert SynthesizePhase(newer).strengthen_cooccurrences() == 1
            return cursor

    stale = sqlite3.connect(path, factory=Interleaved)
    stale.row_factory = sqlite3.Row
    evidence(stale, ["a", "b"], count=1)
    try:
        assert SynthesizePhase(stale).strengthen_cooccurrences() == 0
        row = stale.execute("SELECT * FROM graph_edges").fetchone()
        assert json.loads(row["context"])["support"] == 5
        assert row["weight"] == pytest.approx(0.8)
        assert row["reinforcement_count"] == 1
        assert stale.execute("SELECT COUNT(*) FROM sqlite_temp_master WHERE name='cooccurrence_support'").fetchone()[0] == 0
        assert SynthesizePhase(stale).strengthen_cooccurrences() == 0
    finally:
        stale.close()
        newer.close()


@pytest.fixture
def wal_graph(graph, tmp_path):
    path = tmp_path / "planning.db"
    db = sqlite3.connect(path)
    graph.backup(db)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE graph_nodes(id TEXT PRIMARY KEY, status TEXT, mention_count INTEGER);
        CREATE TABLE peer_probe(value TEXT);
    """)
    peer = sqlite3.connect(path, timeout=0.01)
    yield db, peer
    db.close()
    peer.close()


def test_existing_edge_scan_allows_peer_write_before_applying_changes(wal_graph):
    db, peer = wal_graph
    evidence(db, ["a", "b"])
    db.execute("INSERT INTO graph_edges VALUES ('early','a','b','mentioned_with',0.5,'Co-occurred in 3 knowledge records','old','old',0)")
    db.execute("INSERT INTO graph_edges VALUES ('late','c','d','mentioned_with',0.5,'Co-occurred in 0 knowledge records','old','old',0)")
    db.commit()
    observed = []

    def row_factory(cursor, values):
        row = sqlite3.Row(cursor, values)
        if cursor.description[0][0] == "id" and row["id"] == "late" and not observed:
            try:
                peer.execute("INSERT INTO peer_probe VALUES ('during existing scan')")
                peer.commit()
                observed.append("written")
            except sqlite3.OperationalError:
                observed.append("locked")
                peer.rollback()
        return row

    db.row_factory = row_factory
    try:
        assert SynthesizePhase(db).strengthen_cooccurrences() == 2
        assert observed == ["written"]
        assert [json.loads(r["context"])["writer"] for r in db.execute("SELECT context FROM graph_edges")] == ["cooccurrence"] * 2
        assert not db.in_transaction
    finally:
        db.row_factory = sqlite3.Row


@pytest.mark.parametrize("orphan_status", ["archived", "active"])
def test_orphan_scan_allows_peer_write_and_preserves_new_links(wal_graph, orphan_status):
    db, peer = wal_graph
    db.executemany("INSERT INTO graph_nodes VALUES (?, 'active', 1)", [(str(n),) for n in range(1000)])
    db.executemany("INSERT INTO graph_edges(id,source_id,target_id,weight) VALUES (?,?,?,1)",
                   [(str(n), str(n), str(n + 1)) for n in range(999)])
    db.execute("INSERT INTO graph_nodes VALUES ('orphan',?,1)", (orphan_status,))
    db.commit()
    observed = []

    def during_scan():
        if not observed:
            try:
                peer.execute("INSERT INTO knowledge_nodes VALUES (1,'orphan')")
                peer.commit()
                observed.append("written")
            except sqlite3.OperationalError:
                peer.rollback()
                observed.append("locked")
        return 0

    db.set_progress_handler(during_scan, 500)
    try:
        assert DigestPhase(db).cleanup_orphan_nodes() == 0
    finally:
        db.set_progress_handler(None, 0)
    assert observed == ["written"]
    assert db.execute("SELECT COUNT(*) FROM graph_nodes").fetchone()[0] == 1001
    assert not db.in_transaction


def test_orphan_cleanup_keeps_existing_selection_policy(wal_graph):
    db, peer = wal_graph
    db.executemany("INSERT INTO graph_nodes VALUES (?,?,?)", [
        ("orphan", "active", 1), ("popular", "active", 2),
        ("inactive", "archived", 1), ("linked", "active", 1),
    ])
    db.execute("INSERT INTO knowledge_nodes VALUES (1,'linked')")
    db.commit()
    assert DigestPhase(db).cleanup_orphan_nodes() == 1
    assert peer.execute("SELECT id FROM graph_nodes ORDER BY id").fetchall() == [
        ("inactive",), ("linked",), ("popular",),
    ]


def test_orphan_cleanup_failure_rolls_back_and_releases_transaction(wal_graph):
    db, peer = wal_graph
    db.execute("INSERT INTO graph_nodes VALUES ('orphan','active',1)")
    db.execute("""CREATE TRIGGER fail_orphan BEFORE DELETE ON graph_nodes
        BEGIN SELECT RAISE(ABORT,'cleanup failure'); END""")
    db.commit()
    with pytest.raises(sqlite3.IntegrityError, match="cleanup failure"):
        DigestPhase(db).cleanup_orphan_nodes()
    assert not db.in_transaction
    assert db.execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0] == 0
    peer.execute("INSERT INTO peer_probe VALUES ('after failed cleanup')")
    peer.commit()


def legacy_edges(db, pairs):
    db.executemany("INSERT INTO graph_edges VALUES (?,?,?,'mentioned_with',0.5,'Co-occurred in 3 knowledge records','old','old',0)",
                   [(a + b, a, b) for a, b in pairs])
    db.commit()


def peer_before_apply(db, write):
    # Fires once, right before the first main-DB write statement or batch.
    def trace(sql):
        if not write.done and sql.startswith(("BEGIN IMMEDIATE", "UPDATE graph_edges", "INSERT INTO graph_edges")):
            write.done = True
            write()
    write.done = False
    db.set_trace_callback(trace)


def test_batches_release_writer_between_batches(wal_graph, monkeypatch):
    db, peer = wal_graph
    monkeypatch.setattr("reflection.synthesize.COOCCURRENCE_APPLY_BATCH", 1)
    evidence(db, ["a", "b", "c"])
    legacy_edges(db, [("a", "b"), ("a", "c"), ("b", "c")])
    updates = []
    observed = []

    def trace(sql):
        if sql.startswith("UPDATE graph_edges"):
            updates.append(sql)
        elif updates and not observed and not db.in_transaction:
            try:
                peer.execute("INSERT INTO peer_probe VALUES ('between batches')")
                peer.commit()
                observed.append(len(updates))
            except sqlite3.OperationalError:
                peer.rollback()
                observed.append("locked")

    db.set_trace_callback(trace)
    try:
        assert SynthesizePhase(db).strengthen_cooccurrences(max_new_pairs_per_node=0) == 3
    finally:
        db.set_trace_callback(None)
    assert observed == [1]
    assert len(updates) == 3
    assert not db.in_transaction


def test_peer_edge_change_before_apply_is_skipped(wal_graph):
    db, peer = wal_graph
    evidence(db, ["a", "b", "c"])
    legacy_edges(db, [("a", "b"), ("a", "c"), ("b", "c")])

    def write():
        peer.execute("UPDATE graph_edges SET weight = 9 WHERE id = 'ac'")
        peer.commit()

    peer_before_apply(db, write)
    try:
        assert SynthesizePhase(db).strengthen_cooccurrences(max_new_pairs_per_node=0) == 2
    finally:
        db.set_trace_callback(None)
    rows = {r["id"]: r for r in db.execute("SELECT * FROM graph_edges")}
    assert (rows["ac"]["weight"], rows["ac"]["context"]) == (9, "Co-occurred in 3 knowledge records")
    assert all(json.loads(rows[i]["context"])["writer"] == "cooccurrence" for i in ("ab", "bc"))
    assert not db.in_transaction


def test_peer_repoint_of_planned_edge_before_apply_is_skipped(wal_graph):
    db, peer = wal_graph
    evidence(db, ["a", "b", "c"])
    legacy_edges(db, [("a", "b"), ("b", "c")])
    # Owned edge with older support: the plan would replace provenance and reinforce it.
    owned = json.dumps({"writer": "cooccurrence", "version": 1, "days": 30, "support": 2,
                        "evidence_sha256": "old"}, sort_keys=True, separators=(",", ":"))
    db.execute("INSERT INTO graph_edges VALUES ('ac','a','c','mentioned_with',0.5,?,'old','old',4)", (owned,))
    db.commit()

    def write():
        # Node merge relocates the endpoint only (merge_duplicate_nodes).
        peer.execute("UPDATE graph_edges SET target_id = 'd' WHERE id = 'ac'")
        peer.commit()

    peer_before_apply(db, write)
    try:
        assert SynthesizePhase(db).strengthen_cooccurrences(max_new_pairs_per_node=0) == 2
    finally:
        db.set_trace_callback(None)
    row = db.execute("SELECT * FROM graph_edges WHERE id = 'ac'").fetchone()
    assert (row["source_id"], row["target_id"], row["context"], row["weight"],
            row["last_reinforced_at"], row["reinforcement_count"]) == ("a", "d", owned, 0.5, "old", 4)
    assert not db.in_transaction


def test_peer_insert_of_planned_pair_is_not_duplicated(wal_graph):
    db, peer = wal_graph
    evidence(db, ["a", "b", "c"])
    legacy_edges(db, [("a", "c")])

    def write():
        peer.execute("INSERT INTO graph_edges VALUES ('peer','b','a','mentioned_with',1,'peer','now','now',0)")
        peer.commit()

    peer_before_apply(db, write)
    try:
        assert SynthesizePhase(db).strengthen_cooccurrences() == 2
    finally:
        db.set_trace_callback(None)
    pairs = sorted(tuple(sorted((r[0], r[1]))) for r in db.execute("SELECT source_id, target_id FROM graph_edges"))
    assert pairs == [("a", "b"), ("a", "c"), ("b", "c")]
    assert db.execute("SELECT context FROM graph_edges WHERE id = 'peer'").fetchone()[0] == "peer"


def test_failure_in_later_batch_keeps_committed_batches(graph, monkeypatch):
    monkeypatch.setattr("reflection.synthesize.COOCCURRENCE_APPLY_BATCH", 1)
    evidence(graph, ["a", "b", "c"])
    graph.execute("""CREATE TRIGGER fail_edge BEFORE INSERT ON graph_edges
        WHEN NEW.source_id='a' AND NEW.target_id='c'
        BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test failure"):
        SynthesizePhase(graph).strengthen_cooccurrences()
    assert [(r[1], r[2]) for r in snapshot(graph)] == [("a", "b")]
    assert graph.execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0] == 0
    assert not graph.in_transaction
