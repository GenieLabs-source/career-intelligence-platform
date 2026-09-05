"""A skill is identified by what the candidate wrote, not by a taxonomy slot.

SKILL_TAXONOMY holds 101 hand-written entries and is almost entirely software
engineering. Keying skills on it meant a QA engineer's resume lost 32 of its 39
skills: Selenium WebDriver, TestNG, Appium, Postman, RestAssured, TestRail,
STLC and the rest have no entry to map to, so they were diverted into the
review queue and rendered back to the candidate as "Additional Resume Details".
Two more, MySQL and MS SQL Server, were dropped as duplicates because "SQL" had
already claimed the one canonical id they all fuzzy-matched.

Nothing about that was a property of the resume. These tests pin the rule that
replaced it - store what the candidate wrote, attach the taxonomy when it
happens to recognise the term - and pin the constraint hazard that the fix has
to keep clear of.
"""

from __future__ import annotations

import json
import pathlib

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline


ROOT = pathlib.Path(__file__).resolve().parents[1]


# -- Identity ----------------------------------------------------------------


def test_the_same_wording_always_yields_the_same_node():
    """Two people writing "Selenium WebDriver" must share one node, so the
    corpus can later show which terms deserve promoting into the taxonomy."""
    assert (
        resume_pipeline._skill_node_id("Selenium WebDriver")
        == resume_pipeline._skill_node_id("selenium   webdriver")
    )


def test_different_skills_stay_different():
    for one, other in (
        ("SQL", "MySQL"),
        ("MySQL", "MS SQL Server"),
        ("Java", "JavaScript"),
    ):
        assert (
            resume_pipeline._skill_node_id(one)
            != resume_pipeline._skill_node_id(other)
        ), f"{one} and {other} collapsed"


def test_normalisation_folds_case_and_spacing_only():
    """Qualifiers are kept. Stripping "(basic)" or "(BDD)" would merge terms the
    candidate chose to distinguish - the same mistake, one level down."""
    assert resume_pipeline._normalize_skill_name("  Cucumber  (BDD) ") == "cucumber (bdd)"
    assert (
        resume_pipeline._skill_node_id("Python (basic)")
        != resume_pipeline._skill_node_id("Python")
    )


# -- What actually gets written ----------------------------------------------


QA_SKILLS = [
    "Selenium WebDriver", "TestNG", "Appium", "RestAssured", "STLC",
    "Java", "SQL", "MySQL", "MS SQL Server",
]

# Only Java and SQL exist in the taxonomy. MySQL and MS SQL Server fuzzy-match
# onto the same skill:sql that SQL already claimed - the collapse that silently
# deleted both. The rest have no entry at all.
QA_CANONICAL = [
    (None, 0.31),          # Selenium WebDriver
    (None, 0.22),          # TestNG
    (None, 0.18),          # Appium
    (None, 0.27),          # RestAssured
    (None, 0.11),          # STLC
    ("skill:java", 1.0),   # Java
    ("skill:sql", 1.0),    # SQL
    ("skill:sql", 0.85),   # MySQL
    ("skill:sql", 0.85),   # MS SQL Server
]


async def _ingest_qa_skills(monkeypatch):
    """Run a real ingest and return the Skill writes it produced."""
    from test_resume_ingestion_lossless import _v2_with_exact_evidence
    from memory import behavioral, episodic, semantic
    from ai_gateway import AIResponse

    extraction, resume_text = _v2_with_exact_evidence({
        "skills": [{"skill_raw": name} for name in QA_SKILLS],
    })

    class FakeGateway:
        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="test",
                model="test-extraction-model",
                input_tokens=10,
                output_tokens=20,
                metadata={"estimated_cost_usd": 0.001, "usage_source": "provider"},
            )

    writes: list[tuple[str, dict]] = []

    async def fake_run_write_batch(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def fake_canonicalize_batch(names):
        return [QA_CANONICAL[QA_SKILLS.index(name)] for name in names]

    async def noop(*args, **kwargs):
        return None

    from contextlib import asynccontextmanager

    async def no_snapshot(*args, **kwargs):
        return []

    @asynccontextmanager
    async def allow_ingestion(_person_id):
        yield

    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory, "person_ingestion_guard", allow_ingestion
    )
    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume("qa-person", resume_text)
    skills = [
        params for query, params in writes if "MERGE (s:Skill" in query
    ]
    evidence = [
        json.loads(params["data_json"])
        for query, params in writes
        if "MERGE (ae:AdditionalEvidence" in query
    ]
    return result, skills, evidence


@pytest.mark.asyncio
async def test_a_qa_resume_keeps_every_one_of_its_skills(monkeypatch):
    """Nine skills in, nine skills stored. Seven of them the taxonomy cannot
    describe, and that is no longer a reason to lose them."""
    _, skills, _ = await _ingest_qa_skills(monkeypatch)

    assert [params["skill_name"] for params in skills] == QA_SKILLS


@pytest.mark.asyncio
async def test_three_databases_no_longer_collapse_into_one(monkeypatch):
    """SQL, MySQL and MS SQL Server all fuzzy-match skill:sql. Keying on that
    kept the first and discarded the other two."""
    _, skills, _ = await _ingest_qa_skills(monkeypatch)

    stored = {params["skill_name"] for params in skills}
    assert {"SQL", "MySQL", "MS SQL Server"} <= stored
    # Distinct identities, one shared taxonomy link.
    ids = {params["skill_id"] for params in skills}
    assert len(ids) == len(skills)
    shared = [
        params["canonical_id"] for params in skills
        if params["skill_name"] in {"SQL", "MySQL", "MS SQL Server"}
    ]
    assert shared == ["skill:sql", "skill:sql", "skill:sql"]


@pytest.mark.asyncio
async def test_an_unmappable_skill_carries_no_taxonomy_link(monkeypatch):
    _, skills, _ = await _ingest_qa_skills(monkeypatch)

    unmapped = {
        params["skill_name"]: params["canonical_id"] for params in skills
    }
    assert unmapped["Selenium WebDriver"] is None
    assert unmapped["Appium"] is None
    assert unmapped["Java"] == "skill:java"


@pytest.mark.asyncio
async def test_no_skill_is_written_to_the_leftovers_list(monkeypatch):
    _, _, evidence = await _ingest_qa_skills(monkeypatch)

    assert not [item for item in evidence if item.get("skill_raw") in QA_SKILLS]


@pytest.mark.asyncio
async def test_low_confidence_is_still_reported_for_review(monkeypatch):
    """Storing the skill is not the same as claiming the taxonomy is complete."""
    result, _, _ = await _ingest_qa_skills(monkeypatch)

    # The five with no taxonomy entry at all. MySQL and MS SQL Server matched
    # skill:sql confidently, so they are mapped - just no longer collapsed.
    assert result["review_queue_size"] == 5


def test_every_extracted_skill_reaches_the_graph():
    """The whole point: nothing is dropped for failing to canonicalise."""
    source = (
        ROOT / "career_dna_service" / "ingestion" / "resume_pipeline.py"
    ).read_text(encoding="utf-8")

    # The two diversions that discarded skills are gone.
    assert 'reason="low_canonical_confidence"' not in source
    assert 'reason="duplicate_canonical_skill_entry"' not in source
    # Low confidence is still recorded, just not as a condition of storage.
    assert '"reason": "low_canonical_confidence"' in source


def test_the_taxonomy_link_never_lands_on_the_constrained_property():
    """Skill.canonical_id carries a UNIQUE constraint. Two skills sharing one
    taxonomy concept is normal and must not abort the write batch."""
    source = (
        ROOT / "career_dna_service" / "ingestion" / "resume_pipeline.py"
    ).read_text(encoding="utf-8")
    skill_write = source[source.index("MERGE (s:Skill"):]
    skill_write = skill_write[:skill_write.index("MERGE (p)-[hs:HAS_SKILL")]
    # A comment may name the constrained property in order to explain why it is
    # avoided; only what Neo4j executes counts.
    executed = "\n".join(
        line for line in skill_write.split("\n")
        if not line.strip().startswith("//")
    )

    assert "s.taxonomy_id = $canonical_id" in executed
    assert "s.canonical_id" not in executed


def test_the_schema_still_constrains_the_new_identity():
    schema = (ROOT / "infra" / "neo4j" / "init.cypher").read_text(encoding="utf-8")

    assert "CREATE CONSTRAINT skill_id IF NOT EXISTS" in schema
    assert "FOR (s:Skill) REQUIRE s.id IS UNIQUE" in schema
    # taxonomy_id must stay unconstrained; many skills share one concept.
    assert "REQUIRE s.taxonomy_id" not in schema


# -- Downstream: the skills now reach the things that consume them -----------


def test_embeddings_are_keyed_on_the_skill_not_the_taxonomy():
    """embed_profile_batch keyed skills on canonical_id, so it could only ever
    embed the handful that had cleared the gate."""
    source = (
        ROOT / "career_dna_service" / "embeddings.py"
    ).read_text(encoding="utf-8")

    assert 'skill.get("id"),\n                skill.get("canonical_id"),' in source
    assert "coalesce(s.id, s.canonical_id) = $id" in source


@pytest.mark.parametrize("reason", [
    "no_valid_items",
    "snapshot_superseded",
    "provider_unavailable",
])
def test_every_embedding_skip_is_logged(reason):
    """Four paths returned without logging, so a profile that embedded nothing
    was indistinguishable from one that was never attempted - which is why the
    logs could not say whether embeddings had ever worked."""
    source = (
        ROOT / "career_dna_service" / "embeddings.py"
    ).read_text(encoding="utf-8")

    assert f"reason={reason}" in source


def test_the_profile_load_failure_is_logged_too():
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")

    assert "reason=profile_unavailable" in source


# -- The page ----------------------------------------------------------------


def test_skills_are_no_longer_listed_as_leftover_resume_details():
    page = (ROOT / "ui" / "product" / "resume.html").read_text(encoding="utf-8")

    assert "=== 'skill') return false" in page.replace('"', "'")


def test_the_competency_list_is_not_truncated_below_a_real_resume():
    """A QA resume carries 39 skills; a cap of 18 hid half of them."""
    page = (ROOT / "ui" / "product" / "resume.html").read_text(encoding="utf-8")

    assert "model.skills.slice(0, 18)" not in page
    assert "model.skills.slice(0, 60)" in page
