"""Exercise digest transaction boundaries with a competing SQLite writer."""

import sqlite3
from contextlib import closing

import pytest

from base_schema import apply_full_schema
from reflection.digest import DigestPhase


class ObservedConnection(sqlite3.Connection):
    before_execute = None

    def execute(self, sql, *args):
        if self.before_execute is not None:
            self.before_execute(sql)
        return super().execute(sql, *args)


@pytest.fixture
def digest_writers(tmp_path, monkeypatch):
    path = tmp_path / "digest.db"
    with closing(sqlite3.connect(path, factory=ObservedConnection)) as db, closing(
        sqlite3.connect(path, timeout=0.1)
    ) as other:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        apply_full_schema(db)
        db.executemany(
            """INSERT INTO knowledge (id, session_id, type, content, created_at, recall_count)
               VALUES (?, 's', 'fact', 'Identical old fact', '2000-01-01', 1)""",
            [(1,), (2,), (3,)],
        )
        db.commit()
        monkeypatch.setattr(DigestPhase, "_WRITE_BATCH_SIZE", 1, raising=False)
        yield db, other


@pytest.mark.parametrize("change_pending", [False, True])
@pytest.mark.parametrize("status", ["superseded", "archived"])
def test_digest_releases_writer_between_batches(digest_writers, status, change_pending):
    db, other = digest_writers
    writes = 0
    checked_episodes = False

    def compete(sql):
        nonlocal writes, checked_episodes
        if sql.lstrip().startswith("SELECT id, impact_score, outcome, timestamp"):
            with other:
                other.execute("BEGIN IMMEDIATE")
            checked_episodes = True
        if not sql.lstrip().startswith("UPDATE knowledge") or f"SET status = '{status}'" not in sql:
            return
        writes += 1
        if writes != 2:
            return
        with other:
            other.execute("BEGIN IMMEDIATE")
            assert other.execute("SELECT COUNT(*) FROM knowledge WHERE status = ?", (status,)).fetchone() == (1,)
            if change_pending and status == "superseded":
                other.execute("UPDATE knowledge SET status = 'superseded', superseded_by = 3 WHERE id = 1")
            if change_pending and status == "archived":
                other.execute("UPDATE knowledge SET recall_count = 1000, last_recalled = CURRENT_TIMESTAMP "
                              "WHERE status = 'active'")

    db.before_execute = compete
    digest = DigestPhase(db)
    if status == "superseded":
        assert digest.merge_duplicates() == (1 if change_pending else 2)
        assert other.execute("SELECT recall_count FROM knowledge WHERE id = 3").fetchone() == (
            2 if change_pending else 3,
        )
    else:
        archived = 1 if change_pending else 3
        assert digest.apply_intelligent_decay() == {"checked": 3, "archived": archived, "kept": 3 - archived}
        assert checked_episodes
        assert other.execute("SELECT COUNT(*) FROM knowledge WHERE status = 'archived'").fetchone() == (archived,)
    assert writes == (2 if status == "superseded" else 3)


def test_digest_dedup_error_rolls_back_current_batch(digest_writers):
    db, other = digest_writers
    db.executescript("""
        CREATE TRIGGER reject_supersede AFTER UPDATE OF status ON knowledge
        WHEN NEW.id = 1 AND NEW.status = 'superseded'
        BEGIN SELECT RAISE(FAIL, 'supersede failed'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="supersede failed"):
        DigestPhase(db).merge_duplicates()
    with other:
        other.execute("BEGIN IMMEDIATE")
        assert other.execute("SELECT status, recall_count FROM knowledge ORDER BY id").fetchall() == [
            ("active", 1), ("superseded", 1), ("active", 2),
        ]
