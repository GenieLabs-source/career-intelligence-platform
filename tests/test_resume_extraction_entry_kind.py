"""A work_history entry says what kind of entry it is.

The extractor keeps every entry under a work or projects heading so that
nothing is lost (86c10b67 - five of eight entries were once dropped for having
no dates). That left one list holding both the positions a person held and the
projects delivered inside them, with nothing to tell them apart, so a
profile's Career History Timeline listed a resume's projects as jobs - three
rows at one employer over the same years - and every count and score built on
the list was inflated with them.

entry_kind is the label that separates the two. It is additive and optional:
no record is dropped, moved or required to carry it, and a record without it
reads as employment so nothing written before the field existed changes.
"""

from __future__ import annotations

import math

from datetime import date

import pytest

from career_dna_service import work_history
from career_dna_service.ingestion import resume_pipeline
from career_dna_service.ingestion.resume_pipeline import (
    EXTRACTION_SYSTEM,
    SECTION_ALLOWED_KEYS,
    WORK_ENTRY_KINDS,
    _CONTRACT_SECTION_FIELDS,
    _REQUIRED_V2_FIELDS,
    _normalize_extraction,
    _quarantine_unsupported_records,
    _work_entry_kind,
    validate_extraction_contract,
)
from career_dna_service.validation.cv_correlation import (
    _DERIVED_FIELDS,
    correlate_extraction_to_cv,
)


RESUME = (
    "Vishwas Talule\n"
    "WORK EXPERIENCE & PROJECTS\n"
    "Principal Engineer | Applied AI Consulting | Jan 2020 - Present\n"
    "Led the platform team.\n"
    "Scrum Master AI Agent | Jan 2020 - Present\n"
    "Designed the overall architecture for an AI-powered Scrum Master agent.\n"
)


def _extraction(**project_overrides):
    project = {
        "title_raw": "Scrum Master AI Agent",
        "title_confidence": 0.9,
        "start_date": "2020-01",
        "end_date": "present",
        "is_current": True,
        "entry_kind": "project",
        "description": (
            "Designed the overall architecture for an AI-powered Scrum Master agent."
        ),
        "source_evidence": [
            "Scrum Master AI Agent | Jan 2020 - Present",
            "Designed the overall architecture for an AI-powered Scrum Master agent.",
        ],
    }
    project.update(project_overrides)
    return {
        "contract_version": "resume_extraction.v2",
        "work_history": [
            {
                "title_raw": "Principal Engineer",
                "title_confidence": 0.95,
                "employer_raw": "Applied AI Consulting",
                "start_date": "2020-01",
                "end_date": "present",
                "is_current": True,
                "description": "Led the platform team.",
                "source_evidence": [
                    "Principal Engineer | Applied AI Consulting | Jan 2020 - Present",
                    "Led the platform team.",
                ],
            },
            project,
        ],
        "education": [], "skills": [], "achievements": [],
        "certifications": [], "additional_evidence": [],
    }


# -- The default is a position ------------------------------------------------


def test_a_missing_or_unknown_kind_reads_as_employment():
    """A model that omits the field, or an extraction from before it existed,
    must never turn a real job into a project."""
    assert _work_entry_kind({}) == "employment"
    assert _work_entry_kind({"entry_kind": None}) == "employment"
    assert _work_entry_kind({"entry_kind": ""}) == "employment"
    assert _work_entry_kind({"entry_kind": "gig"}) == "employment"
    assert _work_entry_kind(None) == "employment"


def test_a_recognised_kind_is_kept_whatever_its_case():
    assert _work_entry_kind({"entry_kind": "project"}) == "project"
    assert _work_entry_kind({"entry_kind": " Engagement "}) == "engagement"
    assert WORK_ENTRY_KINDS == {"employment", "engagement", "project"}


# -- The field survives the trip from the model to the graph -------------------
#
# Five places each silently lose a new work_history field: the contract table,
# the unmapped-field sweep, the provenance gate, the schema the model is shown,
# and the graph write. The pipeline tests below cover the first three end to
# end; the last two are pinned as text.


def test_the_contract_accepts_it_without_requiring_it():
    spec = _CONTRACT_SECTION_FIELDS["work_history"]["entry_kind"]
    assert spec == {"kind": "enum", "values": WORK_ENTRY_KINDS}
    # Optional: an older model response that omits it must still validate.
    assert "entry_kind" not in _REQUIRED_V2_FIELDS["work_history"]
    # And the sweep that shunts unknown keys into additional_evidence knows it.
    assert "entry_kind" in SECTION_ALLOWED_KEYS["work_history"]


def test_the_label_stays_on_the_record_through_normalisation():
    normalized = _normalize_extraction(_extraction(), RESUME)

    position, project = normalized["work_history"]
    assert "entry_kind" not in position
    assert project["entry_kind"] == "project"
    # Nothing was moved aside for carrying the field.
    assert normalized["additional_evidence"] == []


def test_the_label_is_not_a_claim_the_resume_has_to_support():
    """No resume writes "project" as a classification. Left off the derived
    list it would be an unsupported claim on every record, and the quarantine
    pass would drop the record - the regression 9d64fa05 describes."""
    assert "entry_kind" in _DERIVED_FIELDS["work_history"]

    normalized = _normalize_extraction(_extraction(), RESUME)
    correlation = correlate_extraction_to_cv(
        RESUME, normalized, allow_legacy_import=False
    )
    survivor, report, dropped = _quarantine_unsupported_records(
        RESUME, normalized, correlation
    )

    # Nothing was unsupported, so nothing was dropped and no recheck ran:
    # the report is the first pass, untouched.
    assert correlation.get("claims_unsupported") == 0, sorted(correlation)
    assert report is correlation
    assert dropped == []
    titles = [role["title_raw"] for role in survivor["work_history"]]
    assert titles == ["Principal Engineer", "Scrum Master AI Agent"]
    assert survivor["work_history"][1]["entry_kind"] == "project"


def test_a_value_outside_the_enum_is_a_contract_error_the_model_retries_on():
    """The contract names the three values, so a model that invents a fourth
    is told exactly what was expected - and if one ever slipped past, the
    graph write reads it as employment rather than storing it."""
    valid = validate_extraction_contract(_extraction())
    assert not [e for e in valid["errors"] if e["path"].endswith(".entry_kind")]

    invalid = validate_extraction_contract(_extraction(entry_kind="gig"))
    [error] = [e for e in invalid["errors"] if e["path"].endswith(".entry_kind")]
    assert error["path"] == "$.work_history[1].entry_kind"
    assert error["code"] == "invalid_value"
    assert error["expected"] == "one of: employment, engagement, project"
    assert _work_entry_kind({"entry_kind": "gig"}) == "employment"


# -- The model is told, and the rule that keeps projects is untouched ----------


def test_the_model_is_asked_to_label_every_entry():
    assert '"entry_kind": "employment|engagement|project"' in EXTRACTION_SYSTEM
    assert "label every work_history entry with entry_kind" in EXTRACTION_SYSTEM
    # The classification is not a quotation, so the provenance rule does not
    # apply to it - the prompt has to say so or the model invents excerpts.
    assert "not a quotation" in EXTRACTION_SYSTEM


def test_projects_still_belong_in_work_history():
    """The naive fix - stop extracting projects - re-drops the entries and
    every achievement under them, and reattaches the survivors to the wrong
    job, because achievements point at roles by array position."""
    assert (
        'a heading such as "WORK EXPERIENCE & PROJECTS" covers one list'
        in EXTRACTION_SYSTEM
    )
    assert "every entry listed under a work, experience, employment, or projects" in (
        EXTRACTION_SYSTEM
    )


def test_the_graph_write_carries_the_label():
    source = resume_pipeline.__file__
    text = open(source, encoding="utf-8").read()
    merge = text[text.index("MERGE (r:Role {id: $role_id})"):]
    merge = merge[:merge.index("MERGE (p)-[held:HELD_ROLE]->(r)")]
    assert "r.entry_kind         = $entry_kind," in merge
    assert '"entry_kind": _work_entry_kind(role),' in text


# -- Every reader agrees on positions, projects, and elapsed experience ------


def _role(title, start, end, *, kind=None, employer="Acme", sequence=0, current=False):
    row = {
        "title_raw": title,
        "employer_raw": employer,
        "start_date": start,
        "end_date": end,
        "sequence": sequence,
        "is_current": current,
    }
    if kind is not None:
        row["entry_kind"] = kind
    return row


def test_a_project_printed_before_its_job_still_nests_under_the_job():
    project = _role(
        "Payments migration", "2021-01", "2022-01",
        kind="project", sequence=0,
    )
    job = _role(
        "Staff Engineer", "2020-01", "2024-01",
        kind="employment", sequence=1,
    )

    grouped, standalone = work_history.payload([project, job])

    assert [position["title_raw"] for position in grouped] == ["Staff Engineer"]
    assert grouped[0]["engagements"] == [project]
    assert standalone == []


def test_explicit_overlapping_jobs_remain_two_positions():
    roles = [
        _role("Principal Engineer", "2020-01", "2024-01", kind="employment"),
        _role("Engineering Manager", "2021-01", "2023-01", kind="employment"),
    ]

    grouped, standalone = work_history.payload(roles)

    assert {position["title_raw"] for position in grouped} == {
        "Principal Engineer", "Engineering Manager",
    }
    assert all(position["engagements"] == [] for position in grouped)
    assert standalone == []


def test_unlabelled_legacy_duplicate_still_uses_the_compatibility_grouping():
    roles = [
        _role("Principal Engineer", "2020-01", "2024-01", sequence=0),
        _role("Payments platform", "2021-01", "2023-01", sequence=1),
    ]

    grouped, standalone = work_history.payload(roles)

    assert [position["title_raw"] for position in grouped] == ["Principal Engineer"]
    assert [item["title_raw"] for item in grouped[0]["engagements"]] == [
        "Payments platform"
    ]
    assert standalone == []


def test_a_dated_end_outweighs_a_stale_current_flag():
    """A row that says both is_current and an end date ended on that date.

    Letting the flag win stretched every such tenure to today: the dashboard
    showed 7.7 years for a role the record dates 2019 to 2024."""
    span = work_history.period({
        "start_date": "2019-01-01", "end_date": "2024-12-31", "is_current": True,
    })
    assert span.end == date(2024, 12, 31).toordinal()
    assert work_history.experience_years(
        [{"title": "Senior Backend Engineer", "start_date": "2019-01-01",
          "end_date": "2024-12-31", "is_current": True}],
        today=date(2026, 9, 20),
    ) == 6.0
    # And with no usable end, the flag still means open.
    assert work_history.period({"start_date": "2020-01", "is_current": True}).end == math.inf


def test_a_project_only_profile_has_no_current_position():
    assert work_history.current_position([
        _role(
            "Scrum Master AI Agent", "2022-01", "present",
            kind="project", current=True,
        )
    ]) is None


def test_experience_merges_overlapping_positions_and_ignores_projects():
    roles = [
        _role("Platform Engineer", "2010-01", "2024-01", kind="employment"),
        _role(
            "Platform rewrite", "2012-01", "2020-01",
            kind="project", sequence=1,
        ),
        _role(
            "Consultant", "2015-01", "2020-01",
            kind="employment", employer="ClientCo", sequence=2,
        ),
    ]

    assert work_history.experience_years(
        roles, today=date(2026, 1, 1)
    ) == 14.0


@pytest.mark.asyncio
async def test_semantic_memory_uses_merged_experience_and_position_title(monkeypatch):
    from memory import episodic, semantic

    semantic_calls = []
    episodic_calls = []

    async def upsert_many(person_id, facts, **kwargs):
        semantic_calls.append((person_id, facts, kwargs))

    async def write_event(**kwargs):
        episodic_calls.append(kwargs)

    monkeypatch.setattr(semantic, "upsert_many", upsert_many)
    monkeypatch.setattr(episodic, "write_event", write_event)

    await resume_pipeline._sync_resume_memory(
        "person-1",
        {
            "work_history": [
                _role(
                    "AI delivery programme", "2012-01", "2020-01",
                    kind="project", sequence=0, current=True,
                ),
                _role(
                    "Principal Engineer", "2010-01", "2024-01",
                    kind="employment", sequence=1,
                ),
            ],
            "skills": [],
        },
        resume_event_id="resume-1",
    )

    facts = {fact["fact_key"]: fact["fact_value"] for fact in semantic_calls[0][1]}
    assert facts["current_title"] == "Principal Engineer"
    assert facts["experience_years"] == "14"
    assert episodic_calls[0]["content"]["work_history_entries"] == 2
