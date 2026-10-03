"""Every achievement stays on the role it was written under.

An achievement names its role by position (in_role_sequence N is the N-th
work_history record). Each step that removes or replaces roles - a quote the
model mis-copied, a quarantined record, a re-reading - shifted every role after
it, and nothing re-pointed the achievements: the dropped role's achievement
landed on the next employer down and that employer's own fell off the end into
Additional Details. A probe on a three-role resume showed exactly that.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.resume_pipeline as resume_pipeline

RESUME = """EXPERIENCE
Staff Engineer, Gamma Inc, 2021 - Present
Led migration saving $2M annually.
Senior Engineer, Beta Labs, 2018 - 2021
Reduced build time by 60%.
Engineer, Alpha Co, 2015 - 2018
Shipped billing system serving 1M users.
"""

ROLES = [
    ("Staff Engineer", "Gamma Inc", "Staff Engineer, Gamma Inc, 2021 - Present"),
    ("Senior Engineer", "Beta Labs", "Senior Engineer, Beta Labs, 2018 - 2021"),
    ("Engineer", "Alpha Co", "Engineer, Alpha Co, 2015 - 2018"),
]
WINS = [
    "Led migration saving $2M annually.",
    "Reduced build time by 60%.",
    "Shipped billing system serving 1M users.",
]


def _extraction(*, misquote_role: int | None = None) -> dict:
    roles = []
    for index, (title, employer, line) in enumerate(ROLES):
        quote = line.replace(", 20", " - 20", 1) if index == misquote_role else line
        roles.append({
            "title_raw": title,
            "title_canonical": title,
            "title_confidence": 0.9,
            "employer_raw": employer,
            "source_evidence": [quote],
        })
    return {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": roles,
        "achievements": [
            {
                "description": win,
                "metric_type": "qualitative",
                "in_role_sequence": index + 1,
                "source_evidence": [win],
            }
            for index, win in enumerate(WINS)
        ],
        "education": [],
        "skills": [],
        "certifications": [],
        "additional_evidence": [],
    }


def _links(extraction: dict) -> dict[str, str | None]:
    """Achievement -> employer it points at (None when unlinked)."""
    roles = extraction["work_history"]
    links = {}
    for achievement in extraction["achievements"]:
        sequence = achievement.get("in_role_sequence")
        links[achievement["description"]] = (
            roles[sequence - 1]["employer_raw"]
            if isinstance(sequence, int) and 1 <= sequence <= len(roles)
            else None
        )
    return links


# -- Each way a role disappears ------------------------------------------------------


def test_a_role_dropped_for_a_misquote_takes_only_its_own_achievement():
    normalized = resume_pipeline._normalize_extraction(_extraction(misquote_role=1), RESUME)

    assert [role["employer_raw"] for role in normalized["work_history"]] == [
        "Gamma Inc", "Alpha Co",
    ]
    assert _links(normalized) == {
        WINS[0]: "Gamma Inc",
        WINS[1]: None,  # its role is gone; preserved unlinked, never moved
        WINS[2]: "Alpha Co",
    }


def test_a_quarantined_role_takes_only_its_own_achievement():
    extraction = _extraction()
    survivor = resume_pipeline._without_records(extraction, "work_history", {1})

    assert _links(survivor) == {
        WINS[0]: "Gamma Inc",
        WINS[1]: None,
        WINS[2]: "Alpha Co",
    }


def test_the_quarantine_pass_re_points_achievements(monkeypatch):
    extraction = _extraction()
    findings = {
        "passed": False,
        "unsupported_claims": [{
            "path": "$.work_history[1]",
            "evidence_failures": [{"field": "title_raw"}],
        }],
    }
    monkeypatch.setattr(
        resume_pipeline,
        "correlate_extraction_to_cv",
        lambda *_args, **_kwargs: {"passed": True, "unsupported_claims": []},
    )

    survivor, _report, _rechecked, paths = resume_pipeline._quarantine_once(
        RESUME, extraction, findings,
    )

    assert paths == ["$.work_history[1]"]
    assert _links(survivor) == {WINS[0]: "Gamma Inc", WINS[1]: None, WINS[2]: "Alpha Co"}


def test_an_unrepresentable_sequence_is_left_for_the_contract():
    achievements = [{"description": "x", "in_role_sequence": "first"}]
    assert resume_pipeline._repoint_achievements(achievements, {1: None}) == achievements


# -- A re-reading that reorders or restores roles --------------------------------------


def test_a_re_read_work_history_keeps_each_achievement_on_its_role():
    extraction = _extraction()
    reordered = [extraction["work_history"][index] for index in (2, 0, 1)]

    merged = resume_pipeline._with_work_history(extraction, reordered)

    assert _links(merged) == {
        WINS[0]: "Gamma Inc",
        WINS[1]: "Beta Labs",
        WINS[2]: "Alpha Co",
    }


def test_a_re_reading_that_loses_a_role_unlinks_its_achievement():
    extraction = _extraction()

    merged = resume_pipeline._with_work_history(
        extraction, [extraction["work_history"][0], extraction["work_history"][2]],
    )

    assert _links(merged) == {WINS[0]: "Gamma Inc", WINS[1]: None, WINS[2]: "Alpha Co"}


def test_a_partial_reading_links_only_where_both_numberings_agree():
    merged_roles = [
        {"title_raw": "Staff Engineer", "employer_raw": "Gamma Inc"},
        {"title_raw": "Engineer", "employer_raw": "Alpha Co"},
        {"title_raw": "Senior Engineer", "employer_raw": "Beta Labs"},  # restored, appended
    ]
    reading_roles = [
        {"title_raw": "Staff Engineer", "employer_raw": "Gamma Inc"},
        {"title_raw": "Senior Engineer", "employer_raw": "Beta Labs"},
    ]
    new = [
        {"description": "Agreed", "in_role_sequence": 1},
        {"description": "Ambiguous", "in_role_sequence": 2},
        {"description": "Already extracted", "in_role_sequence": 1},
    ]

    settled = resume_pipeline._settle_new_achievements(
        new, reading_roles, merged_roles, [{"description": "already  EXTRACTED"}],
    )

    assert settled == [
        {"description": "Agreed", "in_role_sequence": 1},
        {"description": "Ambiguous"},
    ]


def test_a_partial_reading_without_roles_keeps_the_resume_numbering():
    new = [{"description": "New win", "in_role_sequence": 2}]

    assert resume_pipeline._settle_new_achievements(new, [], [{"title_raw": "x"}]) == new


# -- End to end: what the graph is told ------------------------------------------------


def _gateway(extraction: dict):
    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="test",
                model="test-model",
                input_tokens=10,
                output_tokens=10,
                metadata={"estimated_cost_usd": 0.0},
            )

    return FakeGateway()


@pytest.fixture
def graph(monkeypatch):
    writes: list[tuple[str, dict]] = []

    async def no_snapshot(*_args, **_kwargs):
        return []

    @asynccontextmanager
    async def allow(_person_id, **_kwargs):
        yield 0

    async def capture(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    monkeypatch.setattr(resume_pipeline.semantic_memory, "person_ingestion_guard", allow)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)
    return writes


def _written_links(writes) -> dict[str, str]:
    employers = {
        params["role_id"]: params["employer_raw"]
        for query, params in writes
        if "MERGE (r:Role" in query
    }
    return {
        params["description"]: employers[params["role_id"]]
        for query, params in writes
        if "MERGE (a:Achievement" in query
    }


@pytest.mark.asyncio
async def test_a_misquoted_role_never_moves_an_achievement_in_the_graph(monkeypatch, graph):
    monkeypatch.setattr(
        resume_pipeline, "gateway", _gateway(_extraction(misquote_role=1)),
    )

    result = await resume_pipeline.ingest_resume("links-person", RESUME)

    assert result["status"] == "ok"
    links = _written_links(graph)
    assert links[WINS[0]] == "Gamma Inc"
    assert links[WINS[2]] == "Alpha Co"
    # The misquoted role's achievement is never written under another
    # employer; where it is linked at all, it is under its own.
    assert links.get(WINS[1]) in {None, "Beta Labs"}


@pytest.mark.asyncio
async def test_a_role_without_a_stated_confidence_stays_in_the_career_history(
    monkeypatch, graph,
):
    extraction = _extraction()
    for role in extraction["work_history"]:
        role.pop("title_confidence")
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(extraction))

    result = await resume_pipeline.ingest_resume("unscored-person", RESUME)

    assert result["status"] == "ok"
    assert result["skipped"] == 0
    assert _written_links(graph) == {
        WINS[0]: "Gamma Inc",
        WINS[1]: "Beta Labs",
        WINS[2]: "Alpha Co",
    }
