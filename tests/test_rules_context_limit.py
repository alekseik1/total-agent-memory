"""Tests for self_rules_context result truncation (get_rules_for_context).

Regression: `ORDER BY priority DESC, success_rate DESC LIMIT 20` silently
dropped active rules past position 20, and buried unrated (new) rules below
rules with recorded failures because success_rate=0.0 for both. Phase
filtering also ran after the SQL LIMIT, so a phase-tagged rule ranked below
the cap could never load.

Follow-up (review): MEMORY_RULES_LIMIT parsing must never crash the server
at import, negative `limit` must be rejected like a bad `phase`, the
load counter update (shown_count/last_fired; a load is not a fire) must be
batched, and the response must expose
`total_matched` so a caller can tell "all matching rules" from "top N".
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

# Ensure src/ is importable
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


@pytest.fixture
def store(monkeypatch, tmp_path):
    """Fresh Store on an isolated MEMORY_DIR (no prod data)."""
    (tmp_path / "blobs").mkdir(exist_ok=True)
    (tmp_path / "chroma").mkdir(exist_ok=True)

    import server  # lazy import so MEMORY_DIR override sticks
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)

    s = server.Store()
    # Need an active session for rules (rules.session_id NOT NULL).
    s.db.execute(
        "INSERT INTO sessions (id, started_at, project, status) "
        "VALUES ('sess-limit-test', '2026-04-19T00:00:00Z', 'myproj', 'open')"
    )
    s.db.commit()
    yield s
    try:
        s.db.close()
    except Exception:
        pass


@pytest.fixture
def live_store(monkeypatch, tmp_path):
    """Fresh Store wired into the module-level globals `_do()` reads,
    for handler-level (dispatch) tests."""
    (tmp_path / "blobs").mkdir(exist_ok=True)
    (tmp_path / "chroma").mkdir(exist_ok=True)

    import server
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    s = server.Store()
    server.store = s
    server.recall = server.Recall(s)
    server.SID = "sess-limit-handler"
    server.BRANCH = ""
    s.db.execute(
        "INSERT INTO sessions (id, started_at, project, status) VALUES (?, ?, ?, ?)",
        (server.SID, "2026-04-19T00:00:00Z", "myproj", "open"),
    )
    s.db.commit()
    yield s, server
    try:
        s.db.close()
    except Exception:
        pass


def _add_rule(store, content, project="myproj", scope=None,
              priority=5, tags=None, created_at="2026-04-19T00:00:00Z"):
    """Helper: insert a rule, return rule_id."""
    if scope is None:
        scope = f"project:{project}" if project != "general" else "global"
    cur = store.db.execute(
        """INSERT INTO rules (session_id, content, context, category, scope,
                              priority, project, tags, status, created_at, updated_at)
           VALUES ('sess-limit-test', ?, '', 'manual', ?, ?, ?, ?, 'active', ?, ?)""",
        (content, scope, priority, project, json.dumps(tags or []), created_at, created_at),
    )
    store.db.commit()
    return cur.lastrowid


@pytest.mark.parametrize("query", [None, "pytest"], ids=["unranked", "ranked"])
def test_rules_context_projects_rule_fields(store, query):
    low = _add_rule(store, "Run pytest for docs", priority=4)
    high = _add_rule(store, "Run pytest for builds", priority=6, tags=["testing"])
    unrelated = _add_rule(store, "Write release notes", priority=8)
    ids = [high, low] if query else [unrelated, high, low]
    fields = ("id", "priority", "category", "scope", "tags", "content")
    expected = [store.q1(
        "SELECT id, priority, category, scope, tags, content FROM rules WHERE id=?", (rid,)
    ) for rid in ids]

    rules = store.get_rules_for_context(project="myproj", query=query, limit=3)["rules"]

    assert [{key: rule[key] for key in fields} for rule in rules] == expected
    allowed = set(fields) | ({"surface_id"} if query else set())
    assert all(rule.keys() == allowed for rule in rules)


def test_no_cap_returns_all_25_active_rules(store):
    """25 active rules seeded → all 25 returned (no silent cap)."""
    for i in range(25):
        _add_rule(store, f"rule {i}")

    r = store.get_rules_for_context(project="myproj")
    assert r["rules_count"] == 25
    assert len(r["rules"]) == 25


def test_explicit_limit_parameter_caps_result(store):
    """limit=10 parameter → exactly 10 returned."""
    for i in range(25):
        _add_rule(store, f"rule {i}")

    r = store.get_rules_for_context(project="myproj", limit=10)
    assert r["rules_count"] == 10
    assert len(r["rules"]) == 10


def test_read_rules_limit_parses_env_var():
    """_read_rules_limit is the real MEMORY_RULES_LIMIT parsing contract."""
    import server
    assert server._read_rules_limit({"MEMORY_RULES_LIMIT": "7"}) == 7


def test_read_rules_limit_unset_returns_none():
    import server
    assert server._read_rules_limit({}) is None


def test_read_rules_limit_empty_string_returns_none():
    import server
    assert server._read_rules_limit({"MEMORY_RULES_LIMIT": ""}) is None


def test_read_rules_limit_zero_returns_zero():
    """'0' means empty result, not 'no cap' - must not collapse to None."""
    import server
    assert server._read_rules_limit({"MEMORY_RULES_LIMIT": "0"}) == 0


def test_read_rules_limit_invalid_value_returns_none_without_raising():
    """MEMORY_RULES_LIMIT=twenty must not crash the server at import."""
    import server
    assert server._read_rules_limit({"MEMORY_RULES_LIMIT": "twenty"}) is None


def test_module_attribute_fallback_used_when_no_explicit_limit(store, monkeypatch):
    """get_rules_for_context falls back to the module-level RULES_CONTEXT_LIMIT
    attribute (set at import from MEMORY_RULES_LIMIT via _read_rules_limit)
    when no explicit `limit` argument is passed."""
    import server
    monkeypatch.setattr(server, "RULES_CONTEXT_LIMIT", 7)

    for i in range(25):
        _add_rule(store, f"rule {i}")

    r = store.get_rules_for_context(project="myproj")
    assert r["rules_count"] == 7
    assert len(r["rules"]) == 7


def test_explicit_limit_overrides_env_derived_default(store, monkeypatch):
    """An explicit `limit` argument wins over the RULES_CONTEXT_LIMIT default,
    even when both are set to different values."""
    import server
    monkeypatch.setattr(server, "RULES_CONTEXT_LIMIT", 20)

    for i in range(25):
        _add_rule(store, f"rule {i}")

    r = store.get_rules_for_context(project="myproj", limit=5)
    assert r["rules_count"] == 5
    assert len(r["rules"]) == 5


def test_ranking_tiebreak_ignores_rating_status(store):
    """Rating must not decide a same-priority tie - only recency does.

    On the live store 61/75 active rules score exactly 1.0 and unrated rules
    default to 0.5, so success_rate barely distinguishes anything; it just
    means a rule that never got rated always sorts last regardless of how
    often it fired. A newer rule with a perfect success_rate ranks below an
    even newer unrated rule at the same priority - restoring a
    success_rate-based tie-break would put the rated rule first instead and
    fail this assertion."""
    rated_id = _add_rule(store, "rated rule", priority=5, created_at="2026-04-19T00:00:00Z")
    store.db.execute(
        "UPDATE rules SET success_count=10, fail_count=0, success_rate=1.0 WHERE id=?",
        (rated_id,),
    )
    unrated_id = _add_rule(store, "unrated newer rule", priority=5, created_at="2026-04-20T00:00:00Z")
    store.db.commit()

    r = store.get_rules_for_context(project="myproj")
    ids = [x["id"] for x in r["rules"]]
    assert ids.index(unrated_id) < ids.index(rated_id)


def test_created_at_desc_tiebreak_newer_rule_first(store):
    """Two rules, same priority, both unrated → newer created_at ranks first."""
    older_id = _add_rule(store, "older rule", priority=5, created_at="2026-04-19T00:00:00Z")
    newer_id = _add_rule(store, "newer rule", priority=5, created_at="2026-04-20T00:00:00Z")

    r = store.get_rules_for_context(project="myproj")
    ids = [x["id"] for x in r["rules"]]
    assert ids.index(newer_id) < ids.index(older_id)


def test_phase_filter_applied_before_truncation(store):
    """Seed 19 core rules (priority 10) + 5 phase:plan rules (priority 9) +
    1 phase:build rule (priority 8) = 25 total. Pre-filter ranking puts the
    build rule outside the top 20 (19 cores + top plan rule fill the cap).
    Filtering phase='plan' rules out BEFORE truncation frees a slot for the
    build rule; the old bug truncated first, so the build rule was dropped
    before the phase filter ever saw it."""
    core_ids = [_add_rule(store, f"core {i}", priority=10) for i in range(19)]
    plan_ids = [_add_rule(store, f"plan {i}", priority=9, tags=["phase:plan"]) for i in range(5)]
    build_rule_id = _add_rule(store, "build-only rule", priority=8, tags=["phase:build"])

    r = store.get_rules_for_context(project="myproj", phase="build", limit=20)
    ids = [x["id"] for x in r["rules"]]
    # Identity check, not a count - 20 is also the old hardcoded cap, so a
    # count-only assertion could pass for the wrong reason.
    assert build_rule_id in ids
    assert not (set(plan_ids) & set(ids))
    assert set(ids) == set(core_ids) | {build_rule_id}


def test_explicit_limit_zero_returns_no_rules(store):
    """limit=0 → zero rules returned, and no rule's load counters move."""
    ids = [_add_rule(store, f"rule {i}") for i in range(5)]

    r = store.get_rules_for_context(project="myproj", limit=0)
    assert r["rules_count"] == 0
    assert r["rules"] == []

    for rid in ids:
        row = store.db.execute(
            "SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert (row["shown_count"] or 0) == 0
        assert row["last_fired"] is None


def test_negative_limit_returns_error_and_does_not_bump_load_counters(store):
    """A negative `limit` returns the same {"error": ...} shape as a bad
    `phase`, and neither truncates nor bumps shown_count/last_fired."""
    ids = [_add_rule(store, f"rule {i}") for i in range(5)]

    r = store.get_rules_for_context(project="myproj", limit=-1)
    assert "error" in r
    assert "rules" not in r

    for rid in ids:
        row = store.db.execute(
            "SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert (row["shown_count"] or 0) == 0
        assert row["last_fired"] is None


def test_total_matched_reflects_pre_truncation_count(store):
    """`total_matched` is the count after the phase filter, before `limit`
    truncation; `rules_count` is what was actually returned."""
    for i in range(25):
        _add_rule(store, f"rule {i}")

    r = store.get_rules_for_context(project="myproj", limit=10)
    assert r["total_matched"] == 25
    assert r["rules_count"] == 10


def test_load_counters_bumped_only_for_returned_rules(store):
    """A returned rule gets shown_count + last_fired (the stale-rules report
    reads last_fired); a rule cut by `limit` gets neither. A load never
    counts as a fire."""
    ids = [_add_rule(store, f"rule {i}") for i in range(5)]

    r = store.get_rules_for_context(project="myproj", limit=3)
    returned_ids = {x["id"] for x in r["rules"]}
    assert len(returned_ids) == 3

    for rid in ids:
        row = store.db.execute(
            "SELECT fire_count, shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert row["fire_count"] == 0
        if rid in returned_ids:
            assert row["shown_count"] == 1
            assert row["last_fired"] is not None
        else:
            assert (row["shown_count"] or 0) == 0
            assert row["last_fired"] is None


def test_self_rules_context_handler_honours_limit_via_real_inject_path(live_store):
    """Drive the MCP dispatcher end-to-end (`server._do`), not the Store
    method directly, so a wiring/signature regression in the handler would
    be caught."""
    s, server = live_store
    for i in range(25):
        _add_rule(s, f"rule {i}")

    raw = asyncio.run(server._do("self_rules_context", {"project": "myproj", "limit": 3}))
    out = json.loads(raw)
    assert out["rules_count"] == 3
    assert out["total_matched"] == 25


def test_manage_rule_list_no_cap_returns_all_35_active_rules(store):
    """35 active rules seeded → manage_rule(action="list") returns all 35
    (regression against the old hardcoded LIMIT 30)."""
    for i in range(35):
        _add_rule(store, f"rule {i}")

    r = store.manage_rule("sess-limit-test", "list", project="myproj")
    assert r["total"] == 35
    assert r["total_matched"] == 35
    assert len(r["rules"]) == 35


def test_manage_rule_list_explicit_limit_caps_result(store):
    """limit=10 parameter → exactly 10 returned, total_matched stays 35."""
    for i in range(35):
        _add_rule(store, f"rule {i}")

    r = store.manage_rule("sess-limit-test", "list", project="myproj", limit=10)
    assert r["total"] == 10
    assert r["total_matched"] == 35
    assert len(r["rules"]) == 10


def test_manage_rule_list_negative_limit_returns_error(store):
    """A negative `limit` returns the same {"error": ...} shape as
    get_rules_for_context's bad-limit guard, and does not truncate."""
    for i in range(5):
        _add_rule(store, f"rule {i}")

    r = store.manage_rule("sess-limit-test", "list", project="myproj", limit=-1)
    assert "error" in r
    assert "rules" not in r


def test_manage_rule_list_tiebreak_ignores_rating_status(store):
    """Same tie-break contract as get_rules_for_context: manage_rule(action=
    "list") must not let success_rate decide a same-priority tie either -
    restoring the score there would independently flip this ordering back."""
    rated_id = _add_rule(store, "rated rule", priority=5, created_at="2026-04-19T00:00:00Z")
    store.db.execute(
        "UPDATE rules SET success_count=10, fail_count=0, success_rate=1.0 WHERE id=?",
        (rated_id,),
    )
    unrated_id = _add_rule(store, "unrated newer rule", priority=5, created_at="2026-04-20T00:00:00Z")
    store.db.commit()

    r = store.manage_rule("sess-limit-test", "list", project="myproj")
    ids = [x["id"] for x in r["rules"]]
    assert ids.index(unrated_id) < ids.index(rated_id)


def _add_ranked_rules(store, n=10, content=None):
    """Seed n rules with distinct descending priorities, so the server ordering
    (priority DESC) is deterministic and index membership can be asserted by id."""
    return [
        _add_rule(store, content(i) if content else f"rule {i}", priority=n - i)
        for i in range(n)
    ]


def test_rules_index_lists_exactly_the_omitted_rules_in_order(store):
    """A truncated response carries `rules_index` with the matched-but-cut rules,
    in the same ordering, and rules + rules_index account for total_matched."""
    ids = _add_ranked_rules(store, 10)

    r = store.get_rules_for_context(project="myproj", limit=4)
    returned_ids = [x["id"] for x in r["rules"]]
    index_ids = [x["id"] for x in r["rules_index"]]

    assert returned_ids == ids[:4]
    assert index_ids == ids[4:]
    assert len(r["rules"]) + len(r["rules_index"]) == r["total_matched"] == 10
    assert set(r["rules_index"][0]) == {"id", "priority", "category", "head"}
    assert "self_rules(action='get'" in r["hint"]


def test_untruncated_response_has_no_rules_index_or_hint(store):
    """When nothing is cut the response shape is exactly what it was before -
    existing callers and tests depend on the key set."""
    _add_ranked_rules(store, 5)

    r = store.get_rules_for_context(project="myproj")
    assert set(r) == {"rules_count", "total_matched", "rules"}

    # limit exactly equal to the match count is still "nothing cut"
    r_exact = store.get_rules_for_context(project="myproj", limit=5)
    assert set(r_exact) == {"rules_count", "total_matched", "rules"}


def test_index_only_rules_do_not_bump_load_counters(store):
    """Appearing in `rules_index` is not an exposure: only delivered rules count
    as shown, which is what keeps self_patterns rule_effectiveness meaningful."""
    ids = _add_ranked_rules(store, 6)

    r = store.get_rules_for_context(project="myproj", limit=2)
    assert [x["id"] for x in r["rules_index"]] == ids[2:]

    for rid in ids:
        row = store.db.execute(
            "SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert (row["shown_count"] or 0) == (1 if rid in ids[:2] else 0)
        assert (row["last_fired"] is not None) == (rid in ids[:2])


def test_rules_index_head_is_first_80_chars_of_content(store):
    """`head` is a plain truncation - newlines kept, nothing reformatted."""
    long_content = "a" * 40 + "\n" + "b" * 60
    kept = _add_rule(store, "kept rule", priority=10)
    cut = _add_rule(store, long_content, priority=1)

    r = store.get_rules_for_context(project="myproj", limit=1)
    assert [x["id"] for x in r["rules"]] == [kept]
    entry = r["rules_index"][0]
    assert entry["id"] == cut
    assert entry["head"] == long_content[:80]
    assert len(entry["head"]) == 80
    assert "\n" in entry["head"]


def test_manage_rule_get_returns_full_content_and_counts_as_shown(store):
    """action="get" is the fetch path behind `rules_index`: full rows back, and
    the fetched rules count as shown like a load (the old sqlite3 workaround
    bumped nothing). A fetch is an exposure, not a fire."""
    ids = _add_ranked_rules(store, 5)
    wanted = [ids[3], ids[4]]

    r = store.manage_rule("sess-limit-test", "get", ids=wanted)
    assert r["total"] == 2
    assert sorted(r["returned_ids"]) == sorted(wanted)
    assert sorted(x["content"] for x in r["rules"]) == ["rule 3", "rule 4"]

    for rid in ids:
        row = store.db.execute(
            "SELECT fire_count, shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert row["fire_count"] == 0
        assert (row["shown_count"] or 0) == (1 if rid in wanted else 0)
        assert (row["last_fired"] is not None) == (rid in wanted)


def test_manage_rule_get_skips_unknown_and_retired_ids(store):
    """Non-active / non-existent ids are skipped, not fatal - `returned_ids`
    tells the caller what actually came back."""
    ids = _add_ranked_rules(store, 3)
    store.manage_rule("sess-limit-test", "retire", id=ids[1])

    r = store.manage_rule("sess-limit-test", "get", ids=[ids[0], ids[1], 999999])
    assert "error" not in r
    assert r["returned_ids"] == [ids[0]]
    assert r["total"] == 1


def test_manage_rule_get_caps_ids_at_50(store):
    """More than 50 ids -> only the first 50 are fetched and counted as shown."""
    ids = [_add_rule(store, f"rule {i}") for i in range(60)]

    r = store.manage_rule("sess-limit-test", "get", ids=ids)
    assert r["total"] == 50
    assert set(r["returned_ids"]) == set(ids[:50])

    for rid in ids[50:]:
        row = store.db.execute(
            "SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert (row["shown_count"] or 0) == 0
        assert row["last_fired"] is None


def test_manage_rule_get_rejects_missing_or_non_integer_ids(store):
    """Bad input returns the {"error": ...} shape used by the sibling actions."""
    assert "error" in store.manage_rule("sess-limit-test", "get")
    assert "error" in store.manage_rule("sess-limit-test", "get", ids=[])
    assert "error" in store.manage_rule("sess-limit-test", "get", ids=["7"])


def test_self_rules_handler_get_via_real_inject_path(live_store):
    """Drive the MCP dispatcher end-to-end for action="get", so a wiring
    regression in the handler would be caught."""
    s, server = live_store
    ids = [_add_rule(s, f"rule {i}") for i in range(3)]

    raw = asyncio.run(server._do("self_rules", {"action": "get", "ids": ids[:2]}))
    out = json.loads(raw)
    assert out["total"] == 2
    assert sorted(out["returned_ids"]) == sorted(ids[:2])


def test_self_rules_context_handler_returns_rules_index_via_real_inject_path(live_store):
    """The truncated shape must survive JSON serialization through the dispatcher."""
    s, server = live_store
    ids = _add_ranked_rules(s, 10)

    raw = asyncio.run(server._do("self_rules_context", {"project": "myproj", "limit": 3}))
    out = json.loads(raw)
    assert [x["id"] for x in out["rules_index"]] == ids[3:]
    assert "hint" in out


def test_self_rules_handler_list_honours_limit_via_real_inject_path(live_store):
    """Drive the MCP dispatcher end-to-end (`server._do`) for self_rules,
    not the Store method directly, so a wiring/signature regression in the
    handler would be caught."""
    s, server = live_store
    for i in range(35):
        _add_rule(s, f"rule {i}")

    raw = asyncio.run(server._do("self_rules", {"action": "list", "project": "myproj", "limit": 10}))
    out = json.loads(raw)
    assert out["total"] == 10
    assert out["total_matched"] == 35


def test_query_path_without_limit_caps_at_the_default_surface_limit(live_store):
    """`self_rules_context(query=...)` with no `limit` must not hand None to
    surface_rules (it does int(limit)); the query path caps at
    DEFAULT_SURFACE_LIMIT, MEMORY_RULES_LIMIT is a no-query setting."""
    s, server = live_store
    for i in range(15):
        _add_rule(s, f"run the test suite before every commit {i}")

    raw = asyncio.run(server._do("self_rules_context", {"project": "myproj", "query": "run the test suite"}))
    out = json.loads(raw)
    assert out["rules_count"] == 10  # DEFAULT_SURFACE_LIMIT, pinned as a literal
    assert all("surface_id" in r for r in out["rules"])


def test_no_query_path_honours_memory_rules_limit_and_rules_index(live_store, monkeypatch):
    """Without `query` the fork cap still applies: MEMORY_RULES_LIMIT caps the
    result and the cut rules come back in `rules_index`."""
    s, server = live_store
    monkeypatch.setattr(server, "RULES_CONTEXT_LIMIT", server._read_rules_limit({"MEMORY_RULES_LIMIT": "4"}))
    ids = _add_ranked_rules(s, 10)

    raw = asyncio.run(server._do("self_rules_context", {"project": "myproj"}))
    out = json.loads(raw)
    assert [x["id"] for x in out["rules"]] == ids[:4]
    assert [x["id"] for x in out["rules_index"]] == ids[4:]
    assert out["total_matched"] == 10


def test_query_path_limit_zero_returns_no_rules_and_shows_none(store):
    """surface_rules clamps a limit of 0 up to 1; the query path must honour 0."""
    ids = [_add_rule(store, f"run the test suite before every commit {i}") for i in range(3)]

    r = store.get_rules_for_context(project="myproj", query="run the test suite", limit=0)
    assert r["rules_count"] == 0
    assert r["rules"] == []

    for rid in ids:
        row = store.db.execute(
            "SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert (row["shown_count"] or 0) == 0
        assert row["last_fired"] is None


def test_query_path_load_sets_last_fired_and_shows_once(store):
    """The stale-rules report reads last_fired, so a query load must set it;
    shown_count moves once (by the surface record), not twice."""
    ids = [_add_rule(store, f"run the test suite before every commit {i}") for i in range(3)]

    r = store.get_rules_for_context(project="myproj", query="run the test suite")
    returned = {x["id"] for x in r["rules"]}
    assert returned

    for rid in ids:
        row = store.db.execute(
            "SELECT fire_count, shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert row["fire_count"] == 0
        assert (row["shown_count"] or 0) == (1 if rid in returned else 0)
        assert (row["last_fired"] is not None) == (rid in returned)


def test_ranked_inventory_includes_nonmatches_and_fetches_full_text(store):
    matched = _add_rule(store, "Run pytest before publishing")
    unmatched = _add_rule(store, "Preserve the owner's prose style")

    out = store.get_rules_for_context(project="myproj", query="pytest", limit=1)

    assert [r["id"] for r in out["rules"]] == [matched]
    assert out["total_matched"] == 2
    assert [r["id"] for r in out["rules_index"]] == [unmatched]
    row = store.db.execute("SELECT shown_count, last_fired FROM rules WHERE id=?", (unmatched,)).fetchone()
    assert (row["shown_count"] or 0, row["last_fired"]) == (0, None)
    fetched = store.manage_rule("sess-limit-test", "get", ids=[unmatched])
    assert fetched["returned_ids"] == [unmatched]
    assert fetched["rules"][0]["content"] == "Preserve the owner's prose style"


@pytest.mark.parametrize("limit", [None, 1, 0, 100])
def test_ranked_universal_pins_and_inventory_respect_scope_phase_and_limits(store, limit):
    pinned = [_add_rule(store, f"unrelated obligation {i}", scope="global", priority=10)
              for i in range(12)]
    match = _add_rule(store, "pytest", priority=9)
    project_critical = _add_rule(store, "project requirement", priority=10)
    global_lower = _add_rule(store, "global convention", scope="global", priority=9)
    category = _add_rule(store, "pytest category", scope="category:testing")
    excluded = [
        _add_rule(store, "pytest foreign", scope="project:foreign", priority=10),
        _add_rule(store, "pytest planning", scope="global", priority=10, tags=["phase:plan"]),
        _add_rule(store, "pytest retired", scope="global", priority=10),
    ]
    store.db.execute("UPDATE rules SET status='retired' WHERE id=?", (excluded[-1],))
    store.db.execute("UPDATE rules SET shown_count=100 WHERE id IN (%s)" % ",".join("?" * len(pinned)), pinned)
    store.db.commit()

    out = store.get_rules_for_context(project="myproj", categories=["testing"],
                                      phase="build", query="pytest", limit=limit)

    loaded = {r["id"] for r in out["rules"]}
    indexed = {r["id"] for r in out.get("rules_index", [])}
    applicable = set(pinned) | {match, project_critical, global_lower, category}
    assert loaded | indexed == applicable
    assert not loaded & indexed
    assert not (loaded | indexed) & set(excluded)
    assert out["total_matched"] == len(applicable)
    if limit == 0:
        assert loaded == set()
        assert out["pinned_rule_ids"] == []
    else:
        assert set(pinned) <= loaded
        assert out["pinned_rule_ids"] == pinned
        assert len(loaded) == (len(pinned) + 2 if limit == 100 else len(pinned))
        assert all("surface_id" in r for r in out["rules"])
    for rid in applicable:
        row = store.db.execute("SELECT shown_count, last_fired FROM rules WHERE id=?", (rid,)).fetchone()
        assert row["shown_count"] == (100 if rid in pinned else 0) + (rid in loaded)
        assert (row["last_fired"] is not None) == (rid in loaded)


def test_ranked_pins_use_slots_before_lexical_matches(store):
    pin = _add_rule(store, "Mandatory obligation", scope="global", priority=10)
    match = _add_rule(store, "pytest")
    omitted = _add_rule(store, "Unrelated convention")

    out = store.get_rules_for_context(project="myproj", query="pytest", limit=2)

    assert [r["id"] for r in out["rules"]] == [pin, match]
    assert [r["id"] for r in out["rules_index"]] == [omitted]


def test_ranked_context_caps_nonpinned_rules_at_maximum(store):
    ids = [_add_rule(store, f"pytest requirement {i}") for i in range(55)]

    out = store.get_rules_for_context(project="myproj", query="pytest", limit=100)

    assert out["rules_count"] == 50
    assert {r["id"] for r in out["rules"] + out["rules_index"]} == set(ids)


def test_ranked_context_pins_overflow_even_the_maximum_cap(store):
    ids = [_add_rule(store, f"universal obligation {i}", scope="global", priority=10)
           for i in range(51)]

    out = store.get_rules_for_context(project="myproj", query="unmatched", limit=50)

    assert out["rules_count"] == 51
    assert out["pinned_rule_ids"] == ids
    assert "rules_index" not in out
    assert "hint" not in out


def test_ranked_context_complete_inventory_survives_dispatch(live_store):
    s, server = live_store
    ids = [_add_rule(s, content) for content in ("pytest", "Other obligation")]

    raw = asyncio.run(server._do("self_rules_context", {"project": "myproj", "query": "pytest", "limit": 0}))
    out = json.loads(raw)

    assert out["rules"] == []
    assert out["total_matched"] == 2
    assert {r["id"] for r in out["rules_index"]} == set(ids)


def test_ranked_context_does_not_change_ambient_lexical_only_ranking(store):
    from rule_surfaces import RuleSurfacer

    _add_rule(store, "Mandatory unrelated obligation", scope="global", priority=10)
    match = _add_rule(store, "pytest")

    ranked = RuleSurfacer(store.db).rank_rules("pytest", "myproj", lexical_only=True)

    assert [r.rule_id for r in ranked] == [match]
