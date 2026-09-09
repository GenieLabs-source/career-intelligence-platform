"""Compatibility contracts for Skill nodes written before and after schema v2."""

from __future__ import annotations

import pytest

from career_dna_service import cache
from career_dna_service import main as career_main
from career_dna_service.graph import neo4j_client
from career_dna_service.graph.queries import company, referrals, skill_gap, trajectory


def _one_line(query: str) -> str:
    return " ".join(query.split())


@pytest.mark.asyncio
async def test_compact_profile_reads_legacy_and_v2_skill_properties(monkeypatch):
    observed: dict[str, str] = {}

    async def query(cypher, params):
        observed["query"] = _one_line(cypher)
        assert params == {"person_id": "person-1"}
        return [{
            "person_id": "person-1",
            "roles": [],
            "skills": [{
                "skill_id": "skill-node-python",
                "taxonomy_id": "skill:python",
                "name": "Python",
            }],
        }]

    async def no_result(*_args, **_kwargs):
        return None

    monkeypatch.setattr(neo4j_client, "run_query", query)
    monkeypatch.setattr(career_main, "authorize_person", no_result)
    monkeypatch.setattr(career_main, "_require_readable_person", no_result)
    monkeypatch.setattr(career_main, "_active_identity_epoch", no_result)
    monkeypatch.setattr(cache, "get_career_dna", no_result)
    monkeypatch.setattr(cache, "set_career_dna", no_result)

    result = await career_main.get_career_dna_profile("person-1")

    assert result["skills"] == [{
        "skill_id": "skill-node-python",
        "taxonomy_id": "skill:python",
        "name": "Python",
    }]
    assert "skill_id: coalesce(s.id, s.canonical_id)" in observed["query"]
    assert "taxonomy_id: coalesce(s.taxonomy_id, s.canonical_id)" in observed["query"]
    assert "name: coalesce(s.name, s.display_name)" in observed["query"]


@pytest.mark.asyncio
async def test_skill_gap_groups_variants_once_per_peer_and_taxonomy(monkeypatch):
    queries: list[str] = []
    expected = [{"skill_id": "skill:sql", "peers_with_skill": 2}]

    async def query(cypher, params):
        queries.append(_one_line(cypher))
        if len(queries) == 1:
            assert params == {"target_role": "Data Engineer"}
            return [{"total": 3}]
        assert params == {
            "target_role": "Data Engineer",
            "candidate_id": "candidate-1",
            "total": 3,
        }
        return expected

    monkeypatch.setattr(skill_gap, "run_query", query)

    result = await skill_gap.skill_gap_query("candidate-1", "Data Engineer")

    assert result == expected
    gap_query = queries[1]
    assert (
        "coalesce(s.taxonomy_id, s.canonical_id, s.id) AS skill_id"
        in gap_query
    )
    assert "max(hs.proficiency) AS peer_proficiency" in gap_query
    assert "COUNT(DISTINCT target_peer) AS peers_with_skill" in gap_query
    assert gap_query.index("max(hs.proficiency)") < gap_query.index(
        "COUNT(DISTINCT target_peer)"
    )
    assert (
        "coalesce(cs.taxonomy_id, cs.canonical_id, cs.id) = skill_id"
        in gap_query
    )
    assert "max(chs.proficiency) AS candidate_proficiency" in gap_query


@pytest.mark.asyncio
async def test_trajectory_returns_v2_or_legacy_skill_identity(monkeypatch):
    observed: dict[str, str] = {}
    cases = [
        {
            "person_id": f"peer-{index}",
            "days_to_transition": index,
            "skills": ["skill-node-python"],
            "match_confidence": 1.0,
        }
        for index in range(5)
    ]

    async def query(cypher, _params):
        observed["query"] = _one_line(cypher)
        return cases

    monkeypatch.setattr(trajectory, "run_query", query)

    result = await trajectory.trajectory_query(
        "Engineer", "mid", "Senior Engineer"
    )

    assert result["comparable_cases"] == cases
    assert (
        "COLLECT(DISTINCT coalesce(s.id, s.canonical_id))[..8] AS skills"
        in observed["query"]
    )


@pytest.mark.asyncio
async def test_referrals_match_skill_identity_taxonomy_or_display_name(monkeypatch):
    observed: dict[str, str] = {}

    async def query(cypher, _params):
        observed["query"] = _one_line(cypher)
        return []

    async def no_erased_people(_person_ids):
        return frozenset()

    monkeypatch.setattr(referrals, "run_query", query)
    monkeypatch.setattr(referrals, "erased_person_ids", no_erased_people)

    assert await referrals.find_candidates_for_role(
        ["skill:python", "Python"], "any", None
    ) == []

    assert "coalesce(s.id, s.canonical_id) IN $skills" in observed["query"]
    assert (
        "coalesce(s.taxonomy_id, s.canonical_id) IN $skills"
        in observed["query"]
    )
    assert "coalesce(s.name, s.display_name) IN $skills" in observed["query"]
    assert (
        "coalesce(s.taxonomy_id, s.canonical_id, s.id) AS matched_skill"
        in observed["query"]
    )
    assert "COUNT(DISTINCT matched_skill) AS skill_matches" in observed["query"]


@pytest.mark.asyncio
async def test_shortlist_displays_v2_or_legacy_skill_name(monkeypatch):
    observed: dict[str, str] = {}

    async def query(cypher, params):
        observed["query"] = _one_line(cypher)
        assert params == {"jd_id": "jd-1"}
        return []

    monkeypatch.setattr(company, "run_query", query)

    assert await company.get_shortlist("jd-1") == []
    assert (
        "COLLECT(DISTINCT coalesce(s.name, s.display_name))[0..5] AS top_skills"
        in observed["query"]
    )
