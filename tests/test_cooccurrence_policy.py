"""Co-occurrence evidence and fanout policy regression tests."""
import json
import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from reflection.synthesize import SynthesizePhase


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


def test_concurrent_wal_writer_defers_stale_snapshot(graph, tmp_path, capsys):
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
        assert "deferred due concurrent database change" in capsys.readouterr().err
        assert SynthesizePhase(stale).strengthen_cooccurrences() == 0
    finally:
        stale.close()
        newer.close()
