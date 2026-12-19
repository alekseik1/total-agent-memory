"""
Reflection Synthesize Phase -- pattern finding, generalization, graph enrichment.

Phase 2 of the reflection pipeline. Clusters recent episodes,
discovers cross-project patterns, strengthens co-occurrence edges,
proposes new skills, and generates weekly digests.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone, timedelta

DEFAULT_MAX_NEW_PAIRS_PER_NODE = 10
COOCCURRENCE_APPLY_BATCH = 500

LOG = lambda msg: sys.stderr.write(f"[memory-reflection] {msg}\n")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    return uuid.uuid4().hex


def _parse_json(val: str | None, default: list | dict | None = None) -> list | dict:
    """Safely parse a JSON string, returning default on failure."""
    if val is None:
        return default if default is not None else []
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else []


def _concept_overlap(a: set[str], b: set[str]) -> float:
    """Jaccard similarity between two concept sets."""
    if not a or not b:
        return 0.0
    intersection = a & b
    union = a | b
    return len(intersection) / len(union) if union else 0.0


class SynthesizePhase:
    """Phase 2: Find patterns, create generalizations, enrich graph."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def run(self, days: int = 7) -> dict:
        """Run synthesis on recent data. Returns stats."""
        stats: dict = {
            "clusters_found": 0,
            "cross_project_patterns": 0,
            "edges_strengthened": 0,
            "skills_proposed": 0,
        }

        try:
            clusters = self.cluster_recent_episodes(days=days)
            stats["clusters_found"] = len(clusters)

            if clusters:
                proposals = self.propose_skills(clusters)
                stats["skills_proposed"] = len(proposals)
        except Exception as e:
            LOG(f"cluster/propose error: {e}")

        try:
            patterns = self.find_cross_project_patterns()
            stats["cross_project_patterns"] = len(patterns)
        except Exception as e:
            LOG(f"cross_project_patterns error: {e}")

        try:
            stats["edges_strengthened"] = self.strengthen_cooccurrences(
                days=max(days, 30)
            )
        except Exception as e:
            LOG(f"strengthen_cooccurrences error: {e}")

        LOG(f"Synthesis complete: {stats}")
        return stats

    def cluster_recent_episodes(
        self, days: int = 7, min_cluster_size: int = 3
    ) -> list[list[dict]]:
        """
        Cluster recent episodes by concept overlap.
        Two episodes are similar if they share 50%+ concepts (Jaccard).
        Returns list of clusters (each cluster = list of episode dicts).
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=days)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        rows = self.db.execute(
            """SELECT id, session_id, project, narrative, outcome,
                      impact_score, concepts, key_insight, timestamp
               FROM episodes
               WHERE timestamp >= ?
               ORDER BY timestamp DESC""",
            (cutoff,),
        ).fetchall()

        if len(rows) < min_cluster_size:
            return []

        # Parse concepts for each episode
        episodes: list[dict] = []
        for row in rows:
            ep = dict(row)
            ep["concept_set"] = set(_parse_json(ep.get("concepts")))
            episodes.append(ep)

        # Simple greedy clustering: assign each episode to the first
        # cluster with >= 50% concept overlap, or create a new cluster
        clusters: list[list[dict]] = []

        for ep in episodes:
            placed = False
            for cluster in clusters:
                # Check overlap with the cluster's combined concept set
                cluster_concepts: set[str] = set()
                for member in cluster:
                    cluster_concepts |= member["concept_set"]

                if _concept_overlap(ep["concept_set"], cluster_concepts) >= 0.5:
                    cluster.append(ep)
                    placed = True
                    break

            if not placed:
                clusters.append([ep])

        # Filter by minimum size
        result = [c for c in clusters if len(c) >= min_cluster_size]

        LOG(f"Clustered {len(rows)} episodes into {len(result)} clusters "
            f"(min_size={min_cluster_size})")
        return result

    def find_cross_project_patterns(self, min_projects: int = 2) -> list[dict]:
        """
        Find solutions/patterns used across multiple projects.
        Looks at knowledge records of type 'solution' or 'pattern' that
        share concepts across different projects.
        Returns list of {pattern, projects, count, concept_names}.
        """
        # Find concepts that appear in knowledge across multiple projects
        rows = self.db.execute(
            """SELECT gn.name AS concept_name,
                      GROUP_CONCAT(DISTINCT k.project) AS projects,
                      COUNT(DISTINCT k.project) AS project_count,
                      COUNT(DISTINCT k.id) AS knowledge_count
               FROM knowledge_nodes kn
               JOIN graph_nodes gn ON kn.node_id = gn.id
               JOIN knowledge k ON kn.knowledge_id = k.id
               WHERE k.status = 'active'
                 AND k.type IN ('solution', 'pattern', 'lesson')
                 AND gn.status = 'active'
               GROUP BY gn.name
               HAVING project_count >= ?
               ORDER BY project_count DESC, knowledge_count DESC
               LIMIT 50""",
            (min_projects,),
        ).fetchall()

        patterns: list[dict] = []
        for row in rows:
            projects = (row["projects"] or "").split(",")
            patterns.append({
                "pattern": row["concept_name"],
                "projects": projects,
                "count": row["knowledge_count"],
            })

        LOG(f"Found {len(patterns)} cross-project patterns")
        return patterns

    def strengthen_cooccurrences(
        self, days: int = 30, min_count: int = 3,
        max_new_pairs_per_node: int = DEFAULT_MAX_NEW_PAIRS_PER_NODE,
    ) -> int:
        """Refresh co-occurrence evidence and create bounded new pairs.

        Each node admits at most ``max_new_pairs_per_node`` supported pairs,
        strongest support first. Existing pairs consume admission slots, so
        unchanged evidence never creates another batch. Evidence updates for
        existing pairs bypass admission. Weight is a monotone support-derived
        floor, preserving historical weights without
        repeatedly crediting unchanged evidence. Expired support updates only
        provenance; it never prunes or weakens an edge. Changes are planned
        from one read snapshot without reserving the main writer lock, then
        applied in bounded batches, each its own short write transaction with
        per-row compare-and-set. Evidence may be one planning window stale; an
        edge a peer changed meanwhile is skipped and the next run refreshes it.
        A busy database defers the remaining batches to the next run.
        """
        if days < 0 or min_count < 1 or max_new_pairs_per_node < 0:
            raise ValueError("days/cap must be nonnegative and min_count positive")
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=days)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        modified = 0
        # The apply phase starts its own transactions after planning.
        self.db.commit()
        # A disk-spillable temporary relation avoids holding the entire graph
        # in Python or doing one evidence intersection query per stored edge.
        self.db.execute("SAVEPOINT cooccurrence_update")
        existing = candidates = None
        try:
            self.db.execute("""CREATE TEMP TABLE cooccurrence_support AS
                SELECT kn1.node_id AS node_a, kn2.node_id AS node_b,
                       COUNT(DISTINCT k.id) AS support,
                       GROUP_CONCAT(DISTINCT k.id) AS evidence,
                       MAX(k.created_at) AS newest
                FROM knowledge_nodes kn1
                JOIN knowledge_nodes kn2
                  ON kn1.knowledge_id = kn2.knowledge_id
                 AND kn1.node_id < kn2.node_id
                JOIN knowledge k ON kn1.knowledge_id = k.id
                WHERE k.created_at >= ? AND k.status = 'active'
                GROUP BY kn1.node_id, kn2.node_id""", (cutoff,))
            self.db.execute("""CREATE UNIQUE INDEX cooccurrence_support_pair
                ON cooccurrence_support(node_a, node_b)""")

            # TEMP writes do not reserve the main database writer. Complete
            # the expensive scans before applying even the first changed edge.
            self.db.execute("""CREATE TEMP TABLE cooccurrence_updates
                (context TEXT, weight REAL, reinforced INTEGER, newest TEXT,
                 increment INTEGER, id TEXT, old_context TEXT, old_weight REAL,
                 old_source_id TEXT, old_target_id TEXT)""")
            self.db.execute("""CREATE TEMP TABLE cooccurrence_inserts
                (id TEXT, source_id TEXT, target_id TEXT, weight REAL,
                 context TEXT, created_at TEXT)""")

            def provenance(row):
                ids = sorted(int(value) for value in (row["evidence"] or "").split(",") if value)
                return json.dumps({
                    "writer": "cooccurrence", "version": 1, "days": days,
                    "support": row["support"] or 0,
                    "evidence_sha256": hashlib.sha256(
                        ",".join(map(str, ids)).encode("ascii")).hexdigest(),
                }, sort_keys=True, separators=(",", ":"))

            # Include both orientations and zero/below-threshold support. Only
            # this writer's provenance is replaced; manually authored context
            # and other graph writers remain intact.
            existing = self.db.execute("""SELECT e.id, e.weight, e.context,
                       e.source_id, e.target_id, s.support, s.evidence, s.newest
                FROM graph_edges e LEFT JOIN cooccurrence_support s
                  ON s.node_a = MIN(e.source_id, e.target_id)
                 AND s.node_b = MAX(e.source_id, e.target_id)
                WHERE e.relation_type = 'mentioned_with'""")
            for row in existing:
                old = _parse_json(row["context"], {})
                owned = isinstance(old, dict) and old.get("writer") == "cooccurrence"
                legacy = re.fullmatch(r"Co-occurred in [0-9]+ knowledge records",
                                      row["context"] or "")
                if not owned and not legacy:
                    continue
                context = provenance(row)
                if row["context"] == context:
                    continue
                count = row["support"] or 0
                old_support = old.get("support") if owned else None
                increased = (isinstance(old_support, int) and count > old_support
                             and count >= min_count)
                weight = (max(row["weight"], min(0.3 + 0.1 * count, 3.0))
                          if increased else row["weight"])
                # Adopting legacy edges is metadata-only. Subsequent evidence
                # increases can raise the support floor once, independent of
                # how often reflection runs.
                reinforced = owned and weight > row["weight"]
                self.db.execute("INSERT INTO cooccurrence_updates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (context, weight, reinforced, row["newest"], int(reinforced), row["id"],
                     row["context"], row["weight"], row["source_id"], row["target_id"]))

            fanout: dict[str, int] = defaultdict(int)
            # Admission consumes both endpoint slots even for existing pairs.
            # The same evidence therefore selects the same bounded pair set
            # on every run, rather than gradually filling the whole clique.
            candidates = self.db.execute("""SELECT s.* FROM cooccurrence_support s
                WHERE s.support >= ?
                ORDER BY s.support DESC, s.node_a, s.node_b""", (min_count,)) if max_new_pairs_per_node else None
            for row in candidates or ():
                a, b = row["node_a"], row["node_b"]
                if fanout[a] >= max_new_pairs_per_node or fanout[b] >= max_new_pairs_per_node:
                    continue
                fanout[a] += 1
                fanout[b] += 1
                present = self.db.execute("""SELECT 1 FROM graph_edges
                    WHERE relation_type = 'mentioned_with' AND
                    ((source_id = ? AND target_id = ?) OR
                     (source_id = ? AND target_id = ?)) LIMIT 1""", (a, b, b, a)).fetchone()
                if present:
                    continue
                self.db.execute("INSERT INTO cooccurrence_inserts VALUES (?, ?, ?, ?, ?, ?)",
                    (_new_id(), a, b, min(0.3 + 0.1 * row["support"], 3.0),
                     provenance(row), _now()))
            # Ends the read snapshot; the TEMP plan tables survive the commit.
            self.db.execute("RELEASE SAVEPOINT cooccurrence_update")

            # Each batch is its own short write transaction. Compare-and-set
            # skips rows a peer changed after planning; a peer may also have
            # created a planned pair, in either orientation.
            plan = (
                ("""SELECT rowid, context, weight, reinforced, newest, increment, id,
                           old_context, old_weight, old_source_id, old_target_id
                    FROM cooccurrence_updates WHERE rowid > ? ORDER BY rowid LIMIT ?""",
                 """UPDATE graph_edges SET context = ?, weight = ?,
                    last_reinforced_at = CASE WHEN ? THEN ? ELSE last_reinforced_at END,
                    reinforcement_count = reinforcement_count + ?
                    WHERE id = ? AND context IS ? AND weight IS ?
                    AND source_id IS ? AND target_id IS ?"""),
                ("""SELECT rowid, id, source_id, target_id, weight, context, created_at
                    FROM cooccurrence_inserts WHERE rowid > ? ORDER BY rowid LIMIT ?""",
                 """INSERT INTO graph_edges
                    (id, source_id, target_id, relation_type, weight, context, created_at)
                    SELECT ?1, ?2, ?3, 'mentioned_with', ?4, ?5, ?6
                    WHERE NOT EXISTS (SELECT 1 FROM graph_edges
                        WHERE relation_type = 'mentioned_with' AND
                        ((source_id = ?2 AND target_id = ?3) OR
                         (source_id = ?3 AND target_id = ?2)))"""),
            )
            for select, apply in plan:
                last = 0
                while batch := self.db.execute(
                        select, (last, COOCCURRENCE_APPLY_BATCH)).fetchall():
                    last = batch[-1][0]
                    self.db.execute("BEGIN IMMEDIATE")
                    try:
                        applied = sum(self.db.execute(apply, tuple(row)[1:]).rowcount
                                      for row in batch)
                        self.db.commit()
                    except BaseException:
                        self.db.rollback()
                        raise
                    modified += applied
        except Exception as exc:
            # Only a planning failure is still inside the savepoint.
            if self.db.in_transaction:
                self.db.execute("ROLLBACK TO SAVEPOINT cooccurrence_update")
                self.db.execute("RELEASE SAVEPOINT cooccurrence_update")
            if (isinstance(exc, sqlite3.OperationalError)
                    and (getattr(exc, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY):
                LOG(f"Co-occurrence synthesis deferred after {modified} edges due "
                    "concurrent database change; retry on next scheduled run")
                return modified
            raise
        finally:
            for cursor in (existing, candidates):
                if cursor is not None:
                    cursor.close()
            self.db.execute("DROP TABLE IF EXISTS cooccurrence_support")
            self.db.execute("DROP TABLE IF EXISTS cooccurrence_updates")
            self.db.execute("DROP TABLE IF EXISTS cooccurrence_inserts")
        if modified:
            LOG(f"Refreshed/created {modified} co-occurrence edges")
        return modified

    def propose_skills(self, clusters: list[list[dict]]) -> list[dict]:
        """
        For each cluster of 3+ similar episodes, propose a skill.
        Analyzes the cluster for common patterns and generates
        a skill definition.
        Returns list of proposed skills as dicts.
        Saves to pending_proposals table.
        """
        proposals: list[dict] = []

        for cluster in clusters:
            if len(cluster) < 3:
                continue

            # Extract common concepts from the cluster
            concept_sets = [ep["concept_set"] for ep in cluster]
            common_concepts = concept_sets[0].copy()
            for cs in concept_sets[1:]:
                common_concepts &= cs

            if not common_concepts:
                # Fall back to most frequent concepts
                concept_freq: dict[str, int] = defaultdict(int)
                for cs in concept_sets:
                    for c in cs:
                        concept_freq[c] += 1
                threshold = len(cluster) * 0.6
                common_concepts = {
                    c for c, freq in concept_freq.items() if freq >= threshold
                }

            if not common_concepts:
                continue

            # Determine success rate from outcomes
            outcomes = [ep.get("outcome", "routine") for ep in cluster]
            success_count = sum(
                1 for o in outcomes if o in ("breakthrough", "routine")
            )
            success_rate = success_count / len(outcomes)

            # Collect key insights
            insights = [
                ep["key_insight"]
                for ep in cluster
                if ep.get("key_insight")
            ]

            # Collect projects
            projects = list({ep.get("project", "general") for ep in cluster})

            # Build trigger pattern from common concepts
            trigger = " AND ".join(sorted(common_concepts)[:5])

            # Build steps from insights
            steps = []
            if insights:
                for idx, insight in enumerate(insights[:5], 1):
                    steps.append(f"Step {idx}: {insight}")
            else:
                steps.append("Apply known approach for: " + ", ".join(sorted(common_concepts)[:3]))

            skill_name = "skill_" + "_".join(
                sorted(common_concepts)[:3]
            ).replace(" ", "_").lower()[:50]

            # Check if skill already exists
            existing = self.db.execute(
                "SELECT id FROM skills WHERE name = ?", (skill_name,)
            ).fetchone()
            if existing:
                continue

            proposal = {
                "type": "skill",
                "skill_name": skill_name,
                "trigger_pattern": trigger,
                "steps": steps,
                "common_concepts": sorted(common_concepts),
                "projects": projects,
                "success_rate": round(success_rate, 2),
                "based_on_episodes": len(cluster),
                "episode_ids": [ep["id"] for ep in cluster],
            }

            # Save to pending_proposals
            proposal_id = _new_id()
            self.db.execute(
                """INSERT INTO pending_proposals
                   (id, type, content, evidence, confidence, status, created_at)
                   VALUES (?, 'skill', ?, ?, ?, 'pending', ?)""",
                (
                    proposal_id,
                    json.dumps(proposal),
                    json.dumps({"episode_count": len(cluster), "success_rate": success_rate}),
                    min(0.5 + 0.1 * len(cluster), 0.95),
                    _now(),
                ),
            )

            proposal["id"] = proposal_id
            proposals.append(proposal)

        if proposals:
            self.db.commit()
            LOG(f"Proposed {len(proposals)} new skills")

        return proposals

    def generate_weekly_digest(self) -> dict:
        """
        Generate weekly digest with stats and focus areas.
        """
        now = datetime.now(timezone.utc)
        week_ago = now - timedelta(days=7)
        period_start = week_ago.strftime("%Y-%m-%dT%H:%M:%SZ")
        period_end = now.strftime("%Y-%m-%dT%H:%M:%SZ")

        # Sessions count
        sessions_count = self.db.execute(
            """SELECT COUNT(*) FROM sessions
               WHERE started_at >= ?""",
            (period_start,),
        ).fetchone()[0]

        # Memories created
        memories_created = self.db.execute(
            """SELECT COUNT(*) FROM knowledge
               WHERE created_at >= ?""",
            (period_start,),
        ).fetchone()[0]

        # Focus areas: top projects by knowledge count
        focus_rows = self.db.execute(
            """SELECT project, COUNT(*) as cnt
               FROM knowledge
               WHERE created_at >= ? AND status = 'active'
               GROUP BY project
               ORDER BY cnt DESC
               LIMIT 5""",
            (period_start,),
        ).fetchall()
        focus_areas = [row["project"] for row in focus_rows]

        # Skills refined
        skills_refined = self.db.execute(
            """SELECT COUNT(*) FROM skills
               WHERE last_refined_at >= ?""",
            (period_start,),
        ).fetchone()[0]

        # Episode counts by outcome
        episode_rows = self.db.execute(
            """SELECT outcome, COUNT(*) as cnt
               FROM episodes
               WHERE timestamp >= ?
               GROUP BY outcome""",
            (period_start,),
        ).fetchall()
        episodes_by_outcome: dict[str, int] = {}
        for row in episode_rows:
            episodes_by_outcome[row["outcome"]] = row["cnt"]

        # Top concepts by mention count (from graph nodes linked to recent knowledge)
        concept_rows = self.db.execute(
            """SELECT gn.name, COUNT(*) as mentions
               FROM knowledge_nodes kn
               JOIN graph_nodes gn ON kn.node_id = gn.id
               JOIN knowledge k ON kn.knowledge_id = k.id
               WHERE k.created_at >= ? AND k.status = 'active'
               GROUP BY gn.name
               ORDER BY mentions DESC
               LIMIT 10""",
            (period_start,),
        ).fetchall()
        top_concepts = [
            {"name": row["name"], "mentions": row["mentions"]}
            for row in concept_rows
        ]

        # Active blind spots
        blind_spots_active = self.db.execute(
            "SELECT COUNT(*) FROM blind_spots WHERE status = 'active'"
        ).fetchone()[0]

        digest = {
            "period": f"{week_ago.strftime('%Y-%m-%d')} -- {now.strftime('%Y-%m-%d')}",
            "sessions_count": sessions_count,
            "memories_created": memories_created,
            "focus_areas": focus_areas,
            "skills_refined": skills_refined,
            "episodes": episodes_by_outcome,
            "top_concepts": top_concepts,
            "blind_spots_active": blind_spots_active,
        }

        LOG(f"Weekly digest: {sessions_count} sessions, "
            f"{memories_created} memories, "
            f"{len(focus_areas)} focus areas")

        return digest
