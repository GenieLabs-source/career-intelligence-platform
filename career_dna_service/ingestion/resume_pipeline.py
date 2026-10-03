from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import math
import os
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from ai_gateway import (
    ProviderConfigurationError,
    ProviderError,
    ProviderResponseError,
    extract_json,
    gateway,
    was_truncated,
)
from memory import semantic as semantic_memory

from ..graph.neo4j_client import run_query, run_write, run_write_batch
from ..validation.cv_correlation import (
    RESUME_STRUCTURAL_HEADINGS,
    RUNTIME_EXTRACTION_CONTRACT,
    correlate_extraction_to_cv,
    number_anchors,
    one_gate_pass,
    quote_found_in_source,
    value_grounded_in_source,
)
from .canonicalizer import canonicalize_batch
from .. import work_history
from ..work_history import WORK_ENTRY_KINDS


logger = logging.getLogger("resume_pipeline")

EXTRACTION_SYSTEM = """You are a structured resume extraction agent.
Extract all information and return valid JSON conforming to this schema:
{
  "contract_version": "resume_extraction.v2",
  "identity": [
    {
      "name_raw": "the person's full name exactly as printed",
      "source_evidence": ["the header line that carries the name"]
    }
  ],
  "work_history": [
    {
      "title_raw": "string",
      "title_canonical": "string",
      "title_confidence": 0.0-1.0,
      "employer_raw": "string",
      "employer_canonical": "string",
      "employer_confidence": 0.0-1.0,
      "start_date": "YYYY-MM or YYYY",
      "end_date": "YYYY-MM or present",
      "is_current": boolean,
      "employment_type": "full_time|part_time|contract|freelance",
      "entry_kind": "employment|engagement|project",
      "location_raw": "string",
      "description": "string",
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ],
  "education": [
    {
      "institution_raw": "string",
      "institution_canonical": "string",
      "degree_type": "bachelor|master|phd|diploma|certificate|other",
      "field": "string",
      "start_year": integer or null,
      "end_year": integer or null,
      "gpa": float or null,
      "honors": "string or null",
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ],
  "skills": [
    {
      "skill_raw": "string",
      "canonical_confidence": 0.0-1.0,
      "proficiency_inferred": 0.0-1.0,
      "proficiency_confidence": 0.0-1.0,
      "years_mentioned": float or null,
      "context_snippets": ["string"],
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ],
  "achievements": [
    {
      "description": "string",
      "metric_type": "percentage|absolute|ratio|time|qualitative",
      "metric_value": float or null,
      "metric_unit": "string or null",
      "context": "string",
      "in_role_sequence": integer,
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ],
  "certifications": [
    {
      "name": "string",
      "issuer": "string",
      "year": integer or null,
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ],
  "additional_evidence": [
    {
      "category": "project|publication|award|volunteering|language|interest|portfolio|contact|summary|methodology|other",
      "text": "verbatim source detail",
      "details": {"any_relevant_source_fields": "preserved values"},
      "source_evidence": ["exact excerpt copied from the resume"]
    }
  ]
}
Rules:
- title_canonical: normalize to standard job title (e.g. "Sr. SWE" → "Senior Software Engineer")
- canonical employer, institution, and title values are AI-derived normalization metadata,
  not source quotations; they must preserve the exact identity in the corresponding raw field
- never replace a raw employer, institution, or title with a different canonical identity
- employer_raw is the organisation the work was done for, named as such in the resume.
  A resume that names it as "Client: Acme" gives the employer "Acme"
- never derive an employer by splitting a title. A domain, product, platform, or
  industry label inside a title ("Offer Fulfillment Agents - Banking Domain") names
  the work, not the organisation - omit employer_raw rather than inventing one from it
- a resume may legitimately name no employer anywhere; omit the field, do not guess
- copy titles exactly as written, including punctuation, rather than normalising
  dashes, quotes, or spacing
- all confidence values: 0.0-1.0 floats
- extract every substantive fact present in the resume
- every entry listed under a work, experience, employment, or projects heading is a
  work_history record, including entries that give no dates. A missing date is not a
  reason to drop an entry: omit start_date and end_date and keep the record
- a heading such as "WORK EXPERIENCE & PROJECTS" covers one list; every entry under
  it belongs in work_history, whether it reads as a job, a client engagement, or a
  product
- label every work_history entry with entry_kind. "employment" is a position held at
  an organisation the person worked for; "engagement" is a client engagement delivered
  under such an organisation; "project" names a product, platform, tool or initiative
  rather than a position. An entry under a PROJECTS heading, or under a combined
  heading such as "WORK EXPERIENCE & PROJECTS" while naming no employer, is "project".
  entry_kind is a classification you assign, not a quotation - it is not expected to
  appear in the resume. When an entry is genuinely ambiguous, use "employment"
- identity holds at most one record: the full name of the person the resume is about,
  copied exactly from its header, with that header line as source_evidence. Omit the
  section when the resume names no one. Never take a name from a reference, a
  manager, or a client
- every bullet stating a result, scale, saving, or improvement is an achievements
  record, with in_role_sequence pointing at the entry it sits under. A result stated
  without a number is still an achievement: use metric_type "qualitative"
- if a fact does not fit work history, education, skills, achievements, or certifications, preserve it in additional_evidence
- do not discard projects, publications, awards, volunteering, languages, interests, portfolio links, or unusual domain experience
- if a canonical value is unknown, omit that value without omitting the source fact
- contract_version must be "resume_extraction.v2"
- every extracted record must include one or more source_evidence excerpts copied exactly from the resume
- source_evidence must directly support every material value in that record, including dates, metrics, GPA, locations, descriptions, and every value in additional_evidence.details
- copy free-text descriptions, contexts, and additional evidence text from the resume rather than paraphrasing them
- arbitrary source facts may use additional_evidence.details, but every preserved value must occur in source_evidence
- never attach an unrelated excerpt
- when a field is not present in the resume, omit it rather than inventing a value
- in_role_sequence: 1 = most recent role"""


# The v2 contract requires a verbatim `source_evidence` excerpt behind every
# extracted record, so the JSON is several times the size of the resume itself
# and grows with how much is correctly extracted rather than with the page count.
#
# A fixed ceiling was wrong twice for the same reason. 4096 severed two-page
# resumes mid-object and the caller saw only "extraction_parse_failed" - the
# JSON was unparseable because it was cut off, not because the model wrote it
# badly. 16000 then severed a five-thousand-character resume as soon as its
# entries stopped being dropped.
#
# So it scales with the document. Real extractions run about 1.7 to 2.3 output
# tokens per input character; 4.0 leaves room for a resume that is denser than
# any seen so far, and none of it is spent unless the model writes it, because
# output is billed per token generated and not per token allowed.
#
# The ceiling is not a quality setting and never was - it is the guard against
# a model that starts repeating itself and bills until something stops it. That
# is the only thing the cap is for, so it sits well clear of any real document
# and no higher than a model will accept - see _RESUME_EXTRACTION_CAP.
_RESUME_EXTRACTION_TOKENS_PER_CHAR = 4.0
_RESUME_EXTRACTION_FLOOR = 8000
# 64000 is the largest output any model in the tier table accepts; above it
# the provider answers 400 before generating, which read as "temporarily
# unavailable" for every resume over ~16,000 characters. A read that needs
# more is split by section (see _extraction_was_truncated).
_RESUME_EXTRACTION_CAP = 64000
_DEFAULT_RESUME_EXTRACTION_MAX_TOKENS = 32000


# Which schema sections need a model that reasons about the text and which
# only need it transcribed. Experience and achievements travel together because
# an achievement points at the role it sits under; skills need a proficiency
# inferred from context. Education, certifications, identity and the residue
# are copying.
#
# The groups are balanced by how much they make the model WRITE, because that
# is what an extraction costs in time: the contract quotes the resume back
# inside every record, and a single answer for a typical resume ran about two
# minutes on the production model. Read as three answers at once, the wall
# time is the largest group - the roles and their achievements - not the sum.
_EXTRACTION_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("extraction_reasoning", ("work_history", "achievements")),
    ("extraction_reasoning", ("skills",)),
    ("extraction", ("education", "certifications", "additional_evidence", "identity")),
)


def _parallel_extraction_enabled() -> bool:
    """RESUME_EXTRACTION_PARALLEL=true reads the groups concurrently on every
    resume; unset, the resume is read in one answer and the groups are the
    fallback for an answer that ran out of room."""
    return os.getenv("RESUME_EXTRACTION_PARALLEL", "").strip().lower() in {"1", "true", "yes"}


def _extraction_passes() -> tuple[tuple[str, tuple[str, ...] | None], ...]:
    """The model calls one extraction makes: (task, sections or None for all)."""
    if _parallel_extraction_enabled():
        return _EXTRACTION_GROUPS
    model_for = getattr(getattr(gateway, "config", None), "model_for", None)
    if model_for is None or model_for("extraction_reasoning") == model_for("extraction"):
        return (("extraction", None),)
    return _EXTRACTION_GROUPS


def _task_for_section(section: str) -> str:
    for task, sections in _extraction_passes():
        if sections is None or section in sections:
            return task
    return "extraction"


def _extraction_user_prompt(
    resume_text: str,
    sections: tuple[str, ...] | None,
) -> str:
    prompt = f"Resume text:\n\n{resume_text}"
    if sections is None:
        return prompt
    named = ", ".join(f'"{section}"' for section in sections)
    return (
        f"{prompt}\n\n"
        f"Return only the {named} section(s) of the schema, as complete and "
        "as literally copied as you can make it. Every other section must be "
        "an empty list."
    )


def _combine_usages(usages: list[dict[str, Any]]) -> dict[str, Any]:
    """One usage record for however many calls read the resume."""
    first = usages[0]
    return {
        "provider": first["provider"],
        "model": " + ".join(dict.fromkeys(str(u["model"]) for u in usages)),
        "input_tokens": sum(int(u["input_tokens"]) for u in usages),
        "output_tokens": sum(int(u["output_tokens"]) for u in usages),
        "total_tokens": sum(int(u["total_tokens"]) for u in usages),
        "estimated_cost_usd": sum(float(u["estimated_cost_usd"]) for u in usages),
        "usage_source": first["usage_source"],
        "usage_estimated": any(bool(u["usage_estimated"]) for u in usages),
    }


@dataclass
class _ExtractionRead:
    """What the model calls returned, merged back into one extraction."""

    extraction: dict[str, Any] | None
    raw: str
    usage: dict[str, Any]
    truncated: bool


async def _extraction_generate(task: str, user: str, resume_text: str) -> Any:
    """One reading of a resume by the model, on the terms extraction needs.

    Every call that reads a resume into the schema wants the same terms, so
    they are stated once here instead of at each call site.
    """
    return await gateway.generate(
        task=task,
        max_tokens=_resume_extraction_max_tokens(resume_text),
        system=EXTRACTION_SYSTEM,
        user=user,
        # Copying a document into a schema has one right answer. Sampling
        # returned a different set of records each run, so the same resume
        # was accepted once and refused the next time; at zero a fix can be
        # told from a lucky draw. A model that has removed sampling control
        # ignores this, and extraction is not reproducible on that model.
        temperature=0.0,
        # Extraction transcribes a document; it does not reason about one.
        # Where the model thinks by default, the thinking is billed as output
        # and drawn from the very ceiling the JSON needs - which cut real
        # resumes off mid-object while the ceiling still looked generous.
        reasoning=False,
    )


async def _off_loop(function: Any, *args: Any, **kwargs: Any) -> Any:
    """Run CPU-bound gate work in a worker thread, as one gate pass.

    The gate only reads its arguments and returns new values, so a thread
    changes nothing about its result - only that the event loop (status polls,
    lease heartbeats, /health) keeps answering while it runs. One pass folds
    the resume's typography once instead of once per search.
    """
    def run() -> Any:
        with one_gate_pass():
            return function(*args, **kwargs)

    return await asyncio.to_thread(run)


async def _gather_or_cancel(coroutines: Any) -> list[Any]:
    """Await model calls together; on the first failure, stop the rest.

    asyncio.gather leaves the other calls running when one raises, so a
    provider error that failed one extraction pass still paid for the other
    two to their end, for an answer nobody would read.
    """
    tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


_ExtractionPass = tuple[str, tuple[str, ...] | None]


@dataclass
class _PassReading:
    """One extraction call: what it was asked for and what it answered."""

    extraction_pass: _ExtractionPass
    response: Any
    parsed: Any
    truncated: bool


async def _read_passes(
    passes: tuple[_ExtractionPass, ...],
    resume_text: str,
) -> list[_PassReading]:
    responses = await _gather_or_cancel(
        _extraction_generate(
            task,
            _extraction_user_prompt(resume_text, sections),
            resume_text,
        )
        for task, sections in passes
    )
    readings: list[_PassReading] = []
    for extraction_pass, response in zip(passes, responses):
        try:
            parsed = extract_json(response.text.strip())
        except ProviderResponseError:
            parsed = None
        readings.append(_PassReading(
            extraction_pass, response, parsed, _extraction_was_truncated(response),
        ))
    return readings


def _merge_readings(
    readings: list[_PassReading],
    billed: list[_PassReading] | None = None,
) -> _ExtractionRead:
    """Merge the sections each reading owns; bill every call that was made."""
    usage = _combine_usages([_response_usage(r.response) for r in (billed or readings)])
    truncated = any(reading.truncated for reading in readings)
    raw = "\n".join(reading.response.text.strip() for reading in readings)
    merged: dict[str, Any] | None = None
    for reading in readings:
        parsed = reading.parsed
        sections = reading.extraction_pass[1]
        if not isinstance(parsed, dict):
            return _ExtractionRead(None, raw, usage, truncated)
        if sections is None:
            merged = parsed
            continue
        if merged is None:
            merged = {k: v for k, v in parsed.items() if k not in SECTION_ALLOWED_KEYS}
        merged.update({section: parsed.get(section) or [] for section in sections})
    return _ExtractionRead(merged, raw, usage, truncated)


async def _run_extraction_passes(
    passes: tuple[_ExtractionPass, ...],
    resume_text: str,
) -> _ExtractionRead:
    """Run the given passes together and merge the sections each one owns."""
    return _merge_readings(await _read_passes(passes, resume_text))


def _finer_passes(extraction_pass: _ExtractionPass) -> tuple[_ExtractionPass, ...]:
    """The next smaller reading of what one pass asked for, if there is one.

    The whole schema reads as the section groups; a group reads one section
    at a time; a single section has nothing smaller.
    """
    task, sections = extraction_pass
    if sections is None:
        return _EXTRACTION_GROUPS
    if len(sections) > 1:
        return tuple((task, (section,)) for section in sections)
    return ()


async def _read_resume(resume_text: str) -> _ExtractionRead:
    """Read the resume, splitting the reading when one answer cannot hold it.

    A pass that runs out of output budget has not met a resume that is too
    long. It has met a schema too large to emit in a single answer: the v2
    contract quotes the document back inside every record, so the JSON is a
    multiple of the resume and one cut-off object voids all of it.

    Asking for less at a time gives each answer the whole ceiling for a
    fraction of the schema. That is the difference between a retry that works
    and telling a candidate to shorten their CV. A whole-schema read that is
    cut off is read again as its section groups; a group that is cut off - the
    only way a parallel read could be cut off, and one that used to fail the
    upload outright - is read again one section at a time, while every group
    that finished keeps its answer. One level of splitting, so a model that
    truncates everything costs one more round, not three.
    """
    readings = await _read_passes(_extraction_passes(), resume_text)
    cut_off = [reading for reading in readings if reading.truncated]
    finer = tuple(
        smaller
        for reading in cut_off
        for smaller in _finer_passes(reading.extraction_pass)
    )
    if not finer:
        return _merge_readings(readings)

    first = _merge_readings(readings)
    logger.warning(
        "resume_extraction_truncated chars=%d ceiling=%d output_tokens=%s "
        "model=%s action=split passes=%d",
        len(resume_text),
        _resume_extraction_max_tokens(resume_text),
        first.usage["output_tokens"],
        first.usage["model"],
        len(finer),
    )
    retried = await _read_passes(finer, resume_text)
    kept = [reading for reading in readings if not reading.truncated] + retried
    # Every reading was billed, the cut-off ones included, so all of them
    # reach the spend log.
    read = _merge_readings(kept, billed=readings + retried)
    if read.truncated:
        logger.warning(
            "resume_extraction_truncated_after_split chars=%d ceiling=%d",
            len(resume_text),
            _resume_extraction_max_tokens(resume_text),
        )
    return read


def _resume_extraction_max_tokens(resume_text: str = "") -> int:
    """Room for the extraction this resume should produce, and no more.

    An explicit RESUME_EXTRACTION_MAX_TOKENS overrides the scaling entirely, so
    a deployment that has found its own number keeps it.
    """
    configured = os.getenv("RESUME_EXTRACTION_MAX_TOKENS", "")
    try:
        return min(_RESUME_EXTRACTION_CAP, max(4096, int(configured.strip())))
    except (AttributeError, TypeError, ValueError):
        pass
    if not resume_text:
        return _DEFAULT_RESUME_EXTRACTION_MAX_TOKENS
    scaled = len(resume_text) * _RESUME_EXTRACTION_TOKENS_PER_CHAR
    return int(min(_RESUME_EXTRACTION_CAP, max(_RESUME_EXTRACTION_FLOOR, scaled)))


# A response cut off by its output budget holds incomplete JSON, which is a
# different failure from a malformed response and needs a different message.
_extraction_was_truncated = was_truncated


# Reasons that mean "the AI vendor could not serve this request", as opposed to
# "this resume is unusable". Callers map these onto a 503 so a provider outage or
# an exhausted account balance is never reported as a bad upload.
AI_PROVIDER_ERROR_REASONS = frozenset(
    {
        "ai_provider_credentials_rejected",
        "ai_provider_unavailable",
        "llm_provider_not_configured",
        "missing_anthropic_api_key",
    }
)


def _provider_failure_response(error: ProviderError) -> dict[str, Any]:
    """Normalize an AI provider failure into a structured ingestion error.

    Nothing has been written to the graph at this point, so every branch tells
    the caller their resume is unchanged rather than leaving them guessing.
    """
    status_code = getattr(error, "status_code", None)
    if isinstance(error, ProviderConfigurationError):
        return {
            "status": "error",
            "reason": "llm_provider_not_configured",
            "message": (
                "Resume analysis is unavailable because the AI provider is not "
                "configured. Your saved resume data was not changed."
            ),
            "retryable": False,
            "provider_status_code": status_code,
        }
    if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in {
        401, 402, 403, 408, 429,
    }:
        # The provider refused the request itself - a body it will not
        # accept, most often max_tokens above the model's output limit.
        # This is not a blip: reported as "temporarily unavailable, retry"
        # it sent people back to retry a request that fails every time.
        return {
            "status": "error",
            "reason": "ai_provider_rejected_request",
            "message": (
                "The AI provider rejected this resume read, so it was not "
                "processed. Your saved resume data was not changed. A shorter "
                "resume may succeed; otherwise contact support with this message."
            ),
            "retryable": False,
            "provider_status_code": status_code,
        }
    if status_code in {401, 402, 403}:
        return {
            "status": "error",
            "reason": "ai_provider_credentials_rejected",
            "message": (
                "Resume analysis is unavailable because the AI provider "
                "rejected this account's credential or balance. Your saved "
                "resume data was not changed."
            ),
            "retryable": False,
            "provider_status_code": status_code,
        }
    return {
        "status": "error",
        "reason": "ai_provider_unavailable",
        "message": (
            "Resume analysis is temporarily unavailable because the AI "
            "provider did not respond. Your saved resume data was not "
            "changed. Please retry in a few minutes."
        ),
        "retryable": True,
        "provider_status_code": status_code,
    }


def _record_location(path: str) -> tuple[str, int] | None:
    """Split "$.work_history[2]" into ("work_history", 2) without a regex."""
    if not path.startswith("$.") or not path.endswith("]"):
        return None
    body = path[2:-1]
    section, sep, index = body.partition("[")
    if not sep or not index.isdigit() or section not in _CONTRACT_SECTION_FIELDS:
        return None
    return section, int(index)


_QUARANTINE_PASSES = 3

# Some claims are synthesised from several stored keys rather than being a key
# themselves: the achievements "metric" claim is the value/unit pair. Removing
# the claim means removing the keys it was built from, or the same failure
# repeats on every pass and the resume is rejected for a field that was never
# there to drop.
_SYNTHETIC_CLAIM_FIELDS = {"metric": ("metric_value", "metric_unit")}


def _claim_field_keys(field: str) -> tuple[str, ...]:
    root = field.split(".")[0].split("[")[0]
    return _SYNTHETIC_CLAIM_FIELDS.get(root, (root,))


# Re-reading costs a model call, so it is bounded and it is targeted: the
# sections that actually lost records, not the resume again.
_SECTION_RETRY_LIMIT = 2


def _sections_of(paths: list[str]) -> list[str]:
    """The extraction sections a list of quarantine paths belongs to."""
    sections: list[str] = []
    for path in paths:
        match = re.match(r"\$\.([A-Za-z_]+)", str(path))
        if match and match.group(1) not in sections:
            sections.append(match.group(1))
    return sections


async def _retry_dropped_sections(
    resume_text: str,
    extraction: dict[str, Any],
    correlation: dict[str, Any],
    quarantined: list[str],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Read the sections that lost records again, and keep the reading if better.

    A record dropped for bad provenance is a record the model got wrong, not
    one the resume lacks - the role is on the page either way. Asking again for
    just that section costs a fraction of an extraction and usually returns it
    intact, where re-reading the whole document would pay for every section to
    recover one.

    The retry earns its place or it is discarded. Its records go through the
    same gate, and they are kept only when the section ends up with more
    grounded records than it had. A second bad reading changes nothing.
    """
    sections = [
        section for section in _sections_of(quarantined)
        if section in SECTION_ALLOWED_KEYS
    ][:_SECTION_RETRY_LIMIT]
    if not sections:
        return extraction, correlation, []

    async def read_section(section: str) -> dict[str, Any]:
        response = await _extraction_generate(
            _task_for_section(section),
            _extraction_user_prompt(resume_text, (section,)),
            resume_text,
        )
        return await _off_loop(
            _sanitized_reading, extract_json(response.text), resume_text,
        )

    # Each re-read asks for one section of the same resume, so the model calls
    # do not depend on each other and run together; they took a minute or two
    # each, one after the other. Each reading is still accepted in turn,
    # against the extraction the one before it left, exactly as before.
    readings = await asyncio.gather(
        *(read_section(section) for section in sections),
        return_exceptions=True,
    )
    retried: list[str] = []
    for section, candidate in zip(sections, readings):
        before = len(extraction.get(section) or [])
        if isinstance(candidate, BaseException):
            if not isinstance(candidate, Exception):
                raise candidate  # cancellation is not a failed retry
            # A failed retry is not a failed ingest.
            logger.warning(
                "section_retry_failed section=%s error_type=%s",
                section,
                type(candidate).__name__,
            )
            continue
        records = candidate.get(section) or []
        if not isinstance(records, list) or not records:
            continue

        merged = (
            _with_work_history(extraction, records)
            if section == "work_history"
            else {**extraction, section: records}
        )
        survivor, rechecked = await _off_loop(_gate_merged, resume_text, merged)
        if len(survivor.get(section) or []) > before:
            extraction, correlation = survivor, rechecked
            retried.append(section)
    return extraction, correlation, retried


# The fields that decide whether two records are the same fact. These mirror
# the graph's own identity for each kind, so a merge here and a MERGE there
# agree about what is a duplicate.
_RECORD_IDENTITY_FIELDS = {
    "identity": ("name_raw",),
    "work_history": ("title_raw", "employer_raw", "start_date"),
    "education": ("institution_raw", "degree_type", "field"),
    "skills": ("skill_raw",),
    "achievements": ("description", "in_role_sequence"),
    "certifications": ("name", "issuer"),
    "additional_evidence": ("text",),
}


def _record_identity(section: str, item: Any) -> tuple[str, ...]:
    fields = _RECORD_IDENTITY_FIELDS.get(section)
    if not isinstance(item, dict) or not fields:
        return (json.dumps(item, sort_keys=True, default=str),)
    return tuple(
        str(item.get(field) or "").strip().casefold() for field in fields
    )


def _merge_new_records(
    section: str,
    existing: list[Any],
    incoming: list[Any],
) -> list[Any]:
    """Add only the records this section does not already hold.

    Asked for the lines nothing covers, a model may return the whole resume
    again. Appending that gave two of every role and two of every skill, and
    the duplicates were as grounded as the originals so nothing downstream
    refused them.
    """
    seen = {_record_identity(section, item) for item in existing}
    merged = list(existing)
    for item in incoming:
        identity = _record_identity(section, item)
        if identity in seen:
            continue
        seen.add(identity)
        merged.append(item)
    return merged


# An achievement names its role by position: in_role_sequence N is the N-th
# work_history record. Every step that removes or replaces roles - an
# unverifiable quote, a quarantined record, a contract repair, a re-reading -
# moves the roles after it, so each of those steps re-points the achievements
# through these helpers. Removing a role used to leave its achievements on the
# next role down, and that role's own on the one after: "Reduced build time by
# 60%" landed on an employer the candidate never said it about.


def _role_sequence(value: Any) -> int | None:
    """An in_role_sequence as an integer, from the forms a model writes it in."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, float) and value.is_integer() and value >= 1:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number >= 1 else None
    return None


def _repoint_achievements(
    achievements: Any,
    sequence_map: dict[int, int | None],
) -> Any:
    """Move each achievement to its role's new position.

    A role with no new position is gone, so its achievements lose their link
    and are preserved unlinked rather than attached to whichever role now
    holds the number.
    """
    if not isinstance(achievements, list):
        return achievements
    repointed: list[Any] = []
    for item in achievements:
        sequence = _role_sequence(item.get("in_role_sequence")) if isinstance(item, dict) else None
        if sequence is None:
            repointed.append(item)
            continue
        record = dict(item)
        target = sequence_map.get(sequence)
        if target is None:
            record.pop("in_role_sequence", None)
        else:
            record["in_role_sequence"] = target
        repointed.append(record)
    return repointed


def _settle_new_achievements(
    achievements: Any,
    reading_roles: Any,
    merged_roles: Any,
    existing: Any = None,
) -> Any:
    """Achievements from a partial re-reading, kept on roles both readings agree on.

    The reading was asked for lines nothing covers, so an achievement whose
    text is already extracted is a restatement and is left out. For the rest,
    a model may number the role within its own short answer or within the
    whole resume. Where those name different roles the link is dropped and the
    achievement is preserved unlinked rather than attached to a guess. A
    reading that returned no roles can only mean the resume's own numbering.
    """
    if not isinstance(achievements, list):
        return achievements
    known = {
        " ".join(str(item.get("description") or "").split()).casefold()
        for item in existing or []
        if isinstance(item, dict)
    }
    achievements = [
        item for item in achievements
        if not isinstance(item, dict)
        or " ".join(str(item.get("description") or "").split()).casefold() not in known
    ]
    if not isinstance(reading_roles, list) or not reading_roles:
        return achievements
    merged_positions: dict[tuple[str, ...], int] = {}
    for position, role in enumerate(merged_roles or [], start=1):
        merged_positions.setdefault(_record_identity("work_history", role), position)
    sequence_map: dict[int, int | None] = {}
    for sequence, role in enumerate(reading_roles, start=1):
        agreed = merged_positions.get(_record_identity("work_history", role)) == sequence
        sequence_map[sequence] = sequence if agreed else None
    return _repoint_achievements(achievements, sequence_map)


def _gate_merged(
    resume_text: str,
    merged: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Gate an extraction a re-reading was merged into: what survives, and why."""
    checked = correlate_extraction_to_cv(resume_text, merged, allow_legacy_import=False)
    survivor, rechecked, _dropped = _quarantine_unsupported_records(
        resume_text, merged, checked,
    )
    return survivor, rechecked


def _surviving_sequences(count: int, removed: set[int]) -> dict[int, int | None]:
    """Each role's new sequence after removing the given 0-based positions."""
    sequence_map: dict[int, int | None] = {}
    next_sequence = 0
    for index in range(count):
        if index in removed:
            continue
        next_sequence += 1
        sequence_map[index + 1] = next_sequence
    return sequence_map


def _without_records(
    extraction: dict[str, Any],
    section: str,
    positions: set[int],
) -> dict[str, Any]:
    """The extraction without the records at these 0-based positions."""
    items = extraction.get(section)
    if not positions or not isinstance(items, list):
        return extraction
    kept = [item for index, item in enumerate(items) if index not in positions]
    result = {**extraction, section: kept}
    if section == "work_history":
        result["achievements"] = _repoint_achievements(
            extraction.get("achievements"),
            _surviving_sequences(len(items), positions),
        )
    return result


def _with_work_history(
    extraction: dict[str, Any],
    roles: list[Any],
) -> dict[str, Any]:
    """Swap in a re-read work_history, keeping each achievement on its role.

    The re-reading may order its roles differently or add one the first
    reading lost; a role is followed by its identity, not its position.
    """
    new_positions: dict[tuple[str, ...], int] = {}
    for position, role in enumerate(roles, start=1):
        new_positions.setdefault(_record_identity("work_history", role), position)
    sequence_map = {
        position: new_positions.get(_record_identity("work_history", role))
        for position, role in enumerate(extraction.get("work_history") or [], start=1)
    }
    return {
        **extraction,
        "work_history": roles,
        "achievements": _repoint_achievements(
            extraction.get("achievements"), sequence_map,
        ),
    }


async def _structure_uncovered_lines(
    resume_text: str,
    extraction: dict[str, Any],
    lines: list[str],
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    """Read the lines nothing accounted for, as schema rather than as text.

    Preserving an uncovered line keeps the words and loses the shape: a role
    saved this way is a sentence in Additional Details, not a Role - no
    employer, no dates, absent from the timeline, uncounted in the total. That
    is better than dropping it and worse than reading it.

    So the lines get one more reading first, on their own rather than as part
    of the resume, and whatever comes back goes through the same gate as any
    other extraction. Records that ground are merged; the lines still spoken
    for by nothing are preserved as text by the caller, which is where this
    started.
    """
    if not lines:
        return extraction, None, []
    excerpt = "\n".join(lines)
    try:
        response = await _extraction_generate(
            "extraction",
            (
                f"Resume text:\n\n{resume_text}\n\n"
                f"These lines of that resume are not represented in any record "
                f"yet:\n\n{excerpt}\n\n"
                f"Return records covering only those lines. Every other part of "
                f"the resume is already extracted - do not return it again."
            ),
            resume_text,
        )
        candidate = await _off_loop(
            _sanitized_reading, extract_json(response.text), resume_text,
        )
    except Exception as exc:  # noqa: BLE001 - a failed reading is not a failed ingest
        logger.warning(
            "uncovered_line_structuring_failed error_type=%s", type(exc).__name__,
        )
        return extraction, None, []

    merged = dict(extraction)
    added: list[str] = []
    for section in SECTION_ALLOWED_KEYS:
        records = candidate.get(section)
        if section == "achievements":
            # work_history is merged first (SECTION_ALLOWED_KEYS order), so
            # the roles these achievements may name are already in place.
            records = _settle_new_achievements(
                records,
                candidate.get("work_history"),
                merged.get("work_history"),
                merged.get("achievements"),
            )
        if isinstance(records, list) and records:
            before = list(merged.get(section) or [])
            after = _merge_new_records(section, before, records)
            if len(after) > len(before):
                merged[section] = after
                added.append(section)
    if not added:
        return extraction, None, []

    survivor, rechecked = await _off_loop(_gate_merged, resume_text, merged)
    gained = any(
        len(survivor.get(section) or []) > len(extraction.get(section) or [])
        for section in added
    )
    if not gained:
        return extraction, None, []
    return survivor, rechecked, added


# A coverage shortfall means the resume said something the extraction did not
# carry. Refusing the upload for it throws away the rest of the document too,
# and the person is told to fix a file that was never wrong. These are the
# failures that can be answered by keeping the text instead.
_SALVAGEABLE_COMPLETENESS_FAILURES = frozenset({
    "insufficient_source_token_coverage",
    "insufficient_source_unit_coverage",
    "unpreserved_numeric_source_anchors",
})


def _uncovered_source_lines(
    resume_text: str,
    correlation: dict[str, Any],
) -> list[str]:
    """Resume lines no record accounts for, verbatim and de-duplicated."""
    completeness = correlation.get("completeness") or {}
    units = [
        unit for unit in (completeness.get("uncovered_units") or [])
        if isinstance(unit, str) and unit.strip()
    ]
    anchors = [
        str(a) for a in (completeness.get("unaccounted_numeric_anchors") or [])
    ]
    if anchors:
        for unit in _source_lines_holding(resume_text, anchors):
            if unit not in units:
                units.append(unit)
    return [
        unit for unit in dict.fromkeys(units)
        if quote_found_in_source(resume_text, unit)
    ]


async def _account_for_uncovered_source(
    resume_text: str,
    extraction: dict[str, Any],
    correlation: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str], list[str]]:
    """Read what nothing accounts for, then keep whatever is still unread.

    This used to run only when the gate failed, which left the ordinary case
    unhandled: a resume passing at 0.85 unit coverage dropped the other 0.15
    in silence, because passing meant nobody looked. Coverage is now answered
    whenever there is anything to answer, not only when it is bad enough to
    refuse over.

    Two steps, in this order. Read the uncovered lines as schema first, so a
    role the model skipped becomes a role. Whatever is still unaccounted after
    that is preserved verbatim, so the words survive even when the shape does
    not. Nothing is invented in either step: the structuring goes through the
    provenance gate like any extraction, and the preserved text is copied out
    of the resume.
    """
    lines = _uncovered_source_lines(resume_text, correlation)
    if not lines:
        return extraction, correlation, [], []

    extraction, restructured, structured_sections = await _structure_uncovered_lines(
        resume_text, extraction, lines,
    )
    if restructured is not None:
        correlation = restructured
        lines = _uncovered_source_lines(resume_text, correlation)

    extraction, correlation, preserved = await _off_loop(
        _preserve_uncovered_source, resume_text, extraction, correlation, lines,
    )
    return extraction, correlation, preserved, structured_sections


def _preserve_uncovered_source(
    resume_text: str,
    extraction: dict[str, Any],
    correlation: dict[str, Any],
    lines: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Keep the lines the extraction did not account for, rather than refusing.

    The gate measures what of the resume reached a claim, and it was the only
    all-or-nothing check left: one number the model did not carry through -
    a "360" inside a product name - refused a document whose every other claim
    was verified. The same resume passed on the next attempt, so acceptance
    turned on the draw rather than on the file.

    Nothing here invents a record. The uncovered lines are copied out of the
    resume verbatim and kept as evidence, which is what the contract already
    asks for anything that fits no other section, and being verbatim they are
    grounded by construction. The person keeps the whole document; what the
    model failed to structure is preserved as text instead of discarded.

    Only shortfalls are salvaged. An extraction with no records at all, or one
    that answered the whole resume with a single catch-all, has not fallen
    short of the document - it has failed to read it, and that still refuses.
    """
    completeness = correlation.get("completeness") or {}
    reasons = set(completeness.get("failure_reasons") or ())
    # A failure that is not a shortfall is not answered by keeping text. An
    # extraction with no records, or one answering the whole resume with a
    # single catch-all, has not fallen short of the document - it has failed to
    # read it, and that still refuses.
    if reasons and not reasons <= _SALVAGEABLE_COMPLETENESS_FAILURES:
        return extraction, correlation, []

    preserved = (
        list(lines) if lines is not None
        else _uncovered_source_lines(resume_text, correlation)
    )
    if not preserved:
        return extraction, correlation, []

    salvaged = dict(extraction)
    evidence = list(salvaged.get("additional_evidence") or [])
    evidence.extend(
        # Every field the contract requires, and not one more. An extra field
        # is a claim value like any other and one the resume does not contain:
        # tagging each preserved line with why it was preserved turned 77
        # grounded records into 77 unsupported ones. Leaving out "details" was
        # the same mistake from the other side - the contract requires it, so
        # every record written without it failed re-validation and the person
        # was told their upload had failed on the resume already in their graph.
        {
            "category": "other",
            "text": unit,
            "details": {},
            "source_evidence": [unit],
        }
        for unit in preserved
    )
    salvaged["additional_evidence"] = evidence
    rechecked = correlate_extraction_to_cv(
        resume_text, salvaged, allow_legacy_import=False,
    )
    # Preserving verbatim text can only add coverage, but it now runs on
    # resumes that were already passing, so a reading that somehow came back
    # worse must leave them exactly as they were.
    if not rechecked.get("passed") and correlation.get("passed"):
        return extraction, correlation, []
    if not rechecked.get("passed"):
        return extraction, correlation, []
    return salvaged, rechecked, preserved


def _source_lines_holding(resume_text: str, anchors: list[str]) -> list[str]:
    """Resume lines carrying a number the extraction did not preserve."""
    wanted = set(anchors)
    lines: list[str] = []
    for line in re.split(r"[\r\n]+", resume_text):
        stripped = line.strip()
        if not stripped:
            continue
        if wanted & set(number_anchors(stripped)):
            lines.append(stripped)
    return lines


def _quarantine_unsupported_records(
    resume_text: str,
    extraction: dict[str, Any],
    correlation: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Remove what failed provenance, then re-run the gate until it settles.

    Dropping a field can expose a second-order failure - a metric that was only
    reachable through the text just removed - so this iterates to a fixed point
    rather than assuming one pass is enough. Bounded, because a gate that will
    not settle should reject rather than loop.
    """
    survivor, report, dropped = extraction, correlation, []
    findings = correlation
    for _ in range(_QUARANTINE_PASSES):
        survivor, merged, rechecked, paths = _quarantine_once(
            resume_text,
            survivor,
            findings,
            correlation,
        )
        if not paths:
            # Nothing left to drop. Keep the report from the last pass that did
            # drop something - overwriting it here would discard the verdict
            # that pass reached.
            break
        report, findings = merged, rechecked
        # Iterate on what the recheck found, not on what the first pass found.
        # Feeding the original list back in made every pass re-drop the fields
        # already gone and never look at the failure that dropping them
        # exposed - so "iterate to a fixed point" repeated pass one instead.
        dropped.extend(path for path in paths if path not in dropped)
        if report.get("passed"):
            break
    if dropped:
        report = dict(report)
        report["quarantined_records"] = sorted(dropped)
    # Quarantine is meant to drop a bad record, never the whole document. On a
    # metric-dense resume the verifier can reject enough claims that nothing
    # material survives, and the completeness gate then reads the empty result
    # as "the model omitted the resume" - so a candidate whose CV is all
    # numbers is the one who cannot upload it. Keep what the model found when
    # dropping would leave nothing, and let it travel marked unverified rather
    # than not at all.
    if _material_record_total(extraction) and not _material_record_total(survivor):
        report = dict(report)
        # Recorded, not restored. Handing these back here would walk them into
        # canonicalisation and the graph, which is the one thing quarantine
        # exists to prevent: an ungrounded claim must never be written as a
        # fact. Persisting them as unverified needs a filter at every write
        # site, so until that exists the report carries them and the graph
        # does not.
        report["quarantine_reverted"] = True
        report["quarantine_reverted_paths"] = sorted(dropped)
        report["preserved_unverified"] = _mark_unverified(extraction, dropped)
    return survivor, report, dropped


_MATERIAL_RECORD_SECTIONS = (
    "work_history",
    "education",
    "skills",
    "achievements",
    "certifications",
    "additional_evidence",
)


def _material_record_total(extraction: dict[str, Any]) -> int:
    """How many records this extraction is actually carrying."""
    total = 0
    for section in _MATERIAL_RECORD_SECTIONS:
        value = extraction.get(section)
        if isinstance(value, list):
            total += len(value)
    return total


def _mark_unverified(
    extraction: dict[str, Any],
    dropped: list[str],
) -> dict[str, Any]:
    """Flag the records provenance could not confirm, without removing them.

    Downstream can then show a figure as unconfirmed instead of the page - and
    anything reading the graph can still tell verified from merely extracted.
    """
    if not dropped:
        return extraction
    flagged_indexes: dict[str, set[int]] = {}
    for path in dropped:
        match = re.match(r"^\$\.([A-Za-z_]+)\[(\d+)\]", path)
        if match:
            flagged_indexes.setdefault(match.group(1), set()).add(int(match.group(2)))
    if not flagged_indexes:
        return extraction
    marked = dict(extraction)
    for section, indexes in flagged_indexes.items():
        records = marked.get(section)
        if not isinstance(records, list):
            continue
        updated = list(records)
        for index in indexes:
            if 0 <= index < len(updated) and isinstance(updated[index], dict):
                record = dict(updated[index])
                record["provenance_verified"] = False
                updated[index] = record
        marked[section] = updated
    return marked


def _quarantine_once(
    resume_text: str,
    extraction: dict[str, Any],
    findings: dict[str, Any],
    original: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """One quarantine pass: drop what failed, re-verify what remains.

    `findings` is what to act on - the previous recheck once the loop is under
    way. `original` is what to report, so diagnostics keep showing the failure
    the model actually produced rather than whatever remained at the end.

    Returns the survivor, the report, the fresh findings to iterate on, and the
    paths dropped in this pass.
    """
    reported = original if original is not None else findings
    unsupported = findings.get("unsupported_claims") or []
    if findings.get("passed") or not unsupported:
        return extraction, reported, findings, []

    drops: dict[str, set[int]] = {}
    field_drops: dict[tuple[str, int], set[str]] = {}
    paths: list[str] = []
    for claim in unsupported:
        location = _record_location(str(claim.get("path", "")))
        if location is None:
            # A failure that does not name a droppable record must still reject.
            return extraction, reported, findings, []
        section, index = location
        failures = claim.get("evidence_failures") or []
        fields = {
            str(failure.get("field"))
            for failure in failures
            if isinstance(failure, dict) and failure.get("field")
        }
        required = _REQUIRED_V2_FIELDS.get(section, set())
        # Losing a whole role because its description paraphrases would discard
        # the title, employer and dates that were verified perfectly well. When
        # every failing field is optional, drop just those fields; a record only
        # goes when something it cannot exist without is unsupported.
        droppable_fields = {
            field
            for field in fields
            if not (set(_claim_field_keys(field)) & required)
        }
        if fields and droppable_fields == fields:
            field_drops.setdefault((section, index), set()).update(fields)
            paths.append(f"{claim.get('path')} ({', '.join(sorted(fields))})")
            continue
        drops.setdefault(section, set()).add(index)
        paths.append(str(claim.get("path")))

    survivor = dict(extraction)
    for (section, index), fields in field_drops.items():
        items = survivor.get(section)
        if not isinstance(items, list) or index >= len(items):
            continue
        record = dict(items[index])
        for field in fields:
            for key in _claim_field_keys(field):
                record.pop(key, None)
        items = list(items)
        items[index] = record
        survivor[section] = items
    for section, indexes in drops.items():
        survivor = _without_records(survivor, section, indexes)

    rechecked = correlate_extraction_to_cv(
        resume_text,
        survivor,
        allow_legacy_import=False,
    )
    # The two gates answer different questions. Provenance asks "is everything
    # we are about to store grounded?" - that is about the survivors. But
    # completeness asks "did the model read the whole resume?" - that is about
    # what it produced, and quarantining a record does not un-read the document.
    # Scoring completeness on the survivors would fail a resume for the very act
    # of protecting it.
    completeness = reported.get("completeness") or rechecked.get("completeness")
    # Report what the gate actually found - the unsupported claims and the
    # coverage it measured on the extraction the model returned. The recheck
    # decides only whether what survives may be stored; erasing the findings
    # would hide the reason a record was dropped from every diagnostic.
    merged = dict(reported)
    merged["completeness"] = completeness
    merged["recheck"] = {
        "claims_total": rechecked.get("claims_total"),
        "claims_supported": rechecked.get("claims_supported"),
        "claims_unsupported": rechecked.get("claims_unsupported"),
    }
    merged["passed"] = (
        not rechecked.get("unsupported_claims")
        and bool((completeness or {}).get("passed"))
    )
    merged["status"] = "passed" if merged["passed"] else reported.get("status")
    merged["disposition"] = (
        "accept" if merged["passed"] else reported.get("disposition")
    )
    merged["quarantined_records"] = sorted(paths)
    return survivor, merged, rechecked, sorted(paths)


async def ingest_resume(
    person_id: str,
    resume_text: str,
    upload_order: int | None = None,
    rebuild_graph: bool = False,
    reuse_extraction: bool = True,
    expected_identity_epoch: int | None = None,
) -> dict[str, Any]:
    """
    Full resume ingestion pipeline.
    Phase 2: writes work history, education, achievements, skills (with real canonicalization).

    ``rebuild_graph`` re-runs the graph write for a resume already on file,
    using the stored extraction rather than the model. Uploading the same file
    again cannot do this: it takes the snapshot-reuse path, which reports
    ``nodes_created: 0`` because the graph is assumed to match the snapshot.
    That assumption breaks whenever the write itself changes - as it did when
    skills stopped being keyed on the taxonomy - leaving existing profiles
    stranded on the old shape with no way forward short of editing the resume.

    ``reuse_extraction=False`` asks the model again instead. Replaying the
    stored extraction cannot recover what that extraction never contained, so a
    change to how a resume is *read* - a prompt, a ceiling, a provenance rule -
    reached new uploads of new files and nothing else. The stored copy is also
    post-quarantine: records dropped as ungrounded are already gone from it, so
    a fix that stops them being dropped has nothing to act on. This is the path
    for those, and it costs a full extraction, so it is never the default.
    """
    if not gateway.is_configured():
        anthropic_default = gateway.config.ai_provider == "anthropic"
        return {
            "status": "error",
            "reason": (
                "missing_anthropic_api_key"
                if anthropic_default
                else "llm_provider_not_configured"
            ),
            "message": (
                "Set ANTHROPIC_API_KEY to enable resume extraction."
                if anthropic_default
                else "Configure the selected AI provider to enable resume extraction."
            ),
            "retryable": False,
        }

    resume_fingerprint = _resume_fingerprint(resume_text)
    existing_snapshot: dict[str, Any] | None = None
    operation_identity_epoch = expected_identity_epoch
    try:
        initial_guard = (
            semantic_memory.person_ingestion_guard(person_id)
            if expected_identity_epoch is None
            else semantic_memory.person_ingestion_guard(
                person_id,
                expected_identity_epoch=expected_identity_epoch,
            )
        )
        async with initial_guard as observed_identity_epoch:
            if operation_identity_epoch is None:
                operation_identity_epoch = observed_identity_epoch
            if await _graph_person_is_tombstoned(person_id):
                raise semantic_memory.PersonErasedError(
                    "person has a graph erasure tombstone"
                )
            upload_state = await _current_resume_upload_state(person_id)
            conflict_reason = _resume_upload_conflict_reason(
                upload_order=upload_order,
                resume_fingerprint=resume_fingerprint,
                state=upload_state,
                identity_epoch=operation_identity_epoch,
            )
            if conflict_reason is not None:
                return _superseded_resume_response(
                    person_id=person_id,
                    resume_fingerprint=resume_fingerprint,
                    upload_order=upload_order,
                    current_upload_order=upload_state.get(
                        "current_resume_upload_order"
                    ),
                    current_resume_fingerprint=upload_state.get(
                        "current_resume_fingerprint"
                    ),
                    reason=conflict_reason,
                )
            existing_snapshot = await _load_resume_snapshot(
                person_id,
                resume_fingerprint,
            )
            if existing_snapshot is not None and not rebuild_graph:
                reused = await _reuse_resume_snapshot(
                    person_id=person_id,
                    resume_text=resume_text,
                    resume_fingerprint=resume_fingerprint,
                    snapshot=existing_snapshot,
                    upload_order=upload_order,
                )
                return reused
    except semantic_memory.PersonErasedError:
        return _erased_resume_response(
            person_id=person_id,
            resume_fingerprint=resume_fingerprint,
            reused_snapshot=existing_snapshot is not None,
        )

    # ── Step 1: LLM extraction ──────────────────────────────────────────────
    # A provider outage, an exhausted account balance, or a revoked key must not
    # escape as an unhandled 500. The caller needs a reason it can map onto a
    # retryable status and a message the resume page can show verbatim.
    # A rebuild re-runs the write, not the reading. The stored extraction
    # already cleared every gate when it was accepted; asking the model again
    # would spend a full extraction to reproduce it, and might not reproduce it
    # - the same resume does not always extract identically. Everything after
    # this point is the ordinary path, so a rebuilt profile is validated and
    # written exactly like a fresh upload.
    stored_extraction = (
        _snapshot_extraction(existing_snapshot)
        if rebuild_graph and reuse_extraction
        else None
    )
    if stored_extraction is not None:
        extraction = stored_extraction
        raw = ""
        tokens_used = 0
        extraction_usage = _reused_snapshot_ai_usage()["extraction"]
    else:
        try:
            phase_started = time.perf_counter()
            read = await _read_resume(resume_text)
            _log_phase("extraction", phase_started, chars=len(resume_text))
        except ProviderError as exc:
            return _provider_failure_response(exc)
        raw = read.raw
        tokens_used = read.usage["total_tokens"]
        extraction_usage = read.usage

        if read.extraction is None:
            truncated = read.truncated
            return {
                "status": "error",
                "reason": (
                    "extraction_truncated" if truncated
                    else "extraction_parse_failed"
                ),
                "message": (
                    "Reading this resume was cut off before it finished, even "
                    "after splitting it into smaller passes. Your saved resume "
                    "data was not changed. Please try again with a shorter "
                    "resume."
                    if truncated
                    else "Resume analysis returned a response that could not be "
                    "read. Your saved resume data was not changed. Please retry."
                ),
                "retryable": not truncated,
                "raw": raw[:300],
                "tokens_used": tokens_used,
                "estimated_cost_usd": extraction_usage["estimated_cost_usd"],
                "ai_usage": _resume_ai_usage(extraction_usage),
            }
        extraction = read.extraction

    # The gate below is pure CPU - thousands of excerpt searches over the
    # resume - and ran on the event loop: on a 0.25 vCPU task a long resume
    # held it for seconds per pass, and every status poll, lease heartbeat
    # and /health on the task waited behind it. Each step runs in a worker
    # thread; the functions only read their arguments and return new values.
    extraction = await _off_loop(_normalize_extraction, extraction, resume_text)
    extraction = await _off_loop(
        _recover_named_resume_sections, extraction, resume_text,
    )
    contract_validation = validate_extraction_contract(
        extraction,
        allow_legacy_import=False,
    )
    if not contract_validation["passed"]:
        extraction, contract_validation = await _off_loop(
            _repair_extraction_contract, extraction, contract_validation, resume_text,
        )
    if not contract_validation["passed"]:
        validation = _runtime_validation(
            contract_validation,
            {
                "gate": "cv_source_provenance",
                "status": "not_run",
                "passed": False,
                "reason": "extraction_contract_failed",
            },
        )
        return _quality_failure_response(
            reason="extraction_contract_failed",
            message="Resume extraction failed the nested data contract.",
            person_id=person_id,
            resume_text=resume_text,
            resume_fingerprint=resume_fingerprint,
            raw_extraction=raw,
            extraction=extraction,
            extraction_usage=extraction_usage,
            validation=validation,
        )

    correlation = await _off_loop(
        correlate_extraction_to_cv,
        resume_text,
        extraction,
        allow_legacy_import=False,
    )
    # One record the model could not ground must not cost the candidate their
    # whole resume. Drop the offending records and re-verify what remains: the
    # graph still receives only grounded claims, and the completeness gate below
    # is the interlock - if dropping loses a material part of the document, the
    # upload is still refused.
    # Diagnostics must keep showing what the model returned, not what survived:
    # the dropped record is precisely what someone debugging needs to see.
    model_extraction = extraction
    extraction, correlation, quarantined = await _off_loop(
        _quarantine_unsupported_records,
        resume_text,
        extraction,
        correlation,
    )
    # A record dropped for bad provenance is one the model got wrong, not one
    # the resume lacks. Ask again for that section alone before giving up on it.
    extraction, correlation, retried_sections = await _retry_dropped_sections(
        resume_text,
        extraction,
        correlation,
        quarantined,
    )

    # A shortfall in coverage is answered by keeping the lines behind it, not
    # by refusing the document. This is the last all-or-nothing check in the
    # path: quarantine already drops a bad field rather than the record, and a
    # bad record rather than the resume.
    (
        extraction,
        correlation,
        preserved_units,
        structured_sections,
    ) = await _account_for_uncovered_source(
        resume_text,
        extraction,
        correlation,
    )
    validation = _runtime_validation(contract_validation, correlation)
    # Refuse the document only when there is nothing to keep. A resume we did
    # read, whose records we did extract, is not improved by being rejected:
    # the candidate cannot act on "upload failed", and every downstream feature
    # - profile, coaching, roadmap - is gated behind having any Career DNA at
    # all. Provenance still decides what is marked verified; it no longer
    # decides whether the upload is allowed to exist.
    if not correlation["passed"] and not _material_record_total(extraction):
        # A quarantined record is the cause even when the symptom is thin
        # coverage: dropping an ungrounded claim is what removed the content.
        # Reporting "you omitted part of your resume" there would blame the
        # candidate for the model's unsupported claim.
        # Blame the claims only when claims are actually what failed. The
        # recheck is the one that decides: quarantine having dropped something
        # says nothing about whether what survived is grounded, and reporting
        # "unsupported claims" while the recheck shows 46 of 46 supported sent
        # someone hunting a provenance problem that did not exist. The real
        # failure there was completeness.
        recheck = correlation.get("recheck") or {}
        remaining_unsupported = recheck.get(
            "claims_unsupported",
            correlation.get("claims_unsupported", 0),
        )
        blame_claims = bool(remaining_unsupported)
        return _quality_failure_response(
            reason=(
                "unsupported_resume_claims"
                if blame_claims
                else "incomplete_resume_extraction"
            ),
            message=(
                "Resume extraction contains material claims without verified CV provenance."
                if blame_claims
                else "Resume extraction omitted a material portion of the submitted resume."
            ),
            person_id=person_id,
            resume_text=resume_text,
            resume_fingerprint=resume_fingerprint,
            raw_extraction=raw,
            extraction=model_extraction,
            extraction_usage=extraction_usage,
            validation=validation,
        )

    stats = {"nodes_created": 0, "edges_created": 0, "skipped": 0, "review_queue": []}
    canonicalization_usage = _empty_canonicalization_usage()
    additional_evidence = _collect_unmapped_extraction_fields(extraction)
    skills_written = 0
    written_achievement_indexes: set[int] = set()
    written_role_ids: list[str] = []
    written_certification_ids: list[str] = []
    written_achievement_ids: list[str] = []
    written_evidence_ids: list[str] = []
    graph_statements: list[tuple[str, dict[str, Any] | None]] = []
    role_identity_counts: dict[tuple[str, ...], int] = {}
    achievement_identity_counts: dict[tuple[str, ...], int] = {}
    degree_identity_counts: dict[tuple[str, ...], int] = {}

    # ── Step 2: Work history ────────────────────────────────────────────────
    for i, role in enumerate(extraction.get("work_history", []), start=1):
        # Only a confidence the model actually stated can be low. A role the
        # model gave no confidence for was read like any other; defaulting it
        # to zero moved it out of the career history into Additional Details.
        title_confidence = role.get("title_confidence")
        if _is_finite_number(title_confidence) and title_confidence < 0.5:
            stats["skipped"] += 1
            review_item = {"type": "role", "reason": "low_title_confidence", "data": role.get("title_raw")}
            stats["review_queue"].append(review_item)
            _add_additional_evidence(
                additional_evidence,
                category="role",
                reason="low_title_confidence",
                data=role,
                text=role.get("title_raw") or role.get("description") or "",
            )
            continue

        role_id = _resume_owned_record_id(
            "role",
            person_id,
            (
                role.get("title_raw"),
                role.get("employer_raw"),
                role.get("start_date"),
            ),
            role_identity_counts,
        )
        written_role_ids.append(role_id)
        employer_id = _source_entity_id(
            "employer",
            raw=role.get("employer_raw"),
        )

        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (r:Role {id: $role_id})
            SET r.title_raw          = $title_raw,
                r.title_canonical    = $title_canonical,
                r.title_raw_provenance = 'resume_text',
                r.title_canonical_provenance = CASE
                  WHEN $title_canonical IS NULL THEN null
                  ELSE 'ai_derived_normalization' END,
                r.title_confidence   = $title_confidence,
                r.seniority_band     = $seniority,
                r.function_canonical = $function,
                r.start_date_raw     = $start_date_raw,
                r.end_date_raw       = $end_date_raw,
                r.start_date         = CASE WHEN $start_date IS NULL THEN null ELSE date($start_date) END,
                r.end_date           = CASE WHEN $end_date IS NULL THEN null ELSE date($end_date) END,
                r.is_current         = $is_current,
                r.employment_type    = $employment_type,
                r.entry_kind         = $entry_kind,
                r.location_raw       = $location_raw,
                r.description        = $description,
                r.source             = 'resume',
                r.resume_fingerprint = $resume_fingerprint,
                r.title_embedding    = null,
                r.schema_version     = 2
            MERGE (p)-[held:HELD_ROLE]->(r)
            SET held.sequence = $sequence,
                held.source = 'resume',
                held.resume_fingerprint = $resume_fingerprint
            WITH r
            OPTIONAL MATCH (r)-[old_rel:AT_EMPLOYER]->(old_e:Employer)
            WHERE $employer_id IS NULL OR old_e.canonical_id <> $employer_id
            WITH r, collect(old_rel) AS old_rels
            FOREACH (rel IN old_rels | DELETE rel)
            WITH r
            FOREACH (_ IN CASE WHEN $employer_id IS NULL THEN [] ELSE [1] END |
              MERGE (e:Employer {canonical_id: $employer_id})
              SET e.name_canonical = $employer_name,
                  e.name_raw = $employer_raw,
                  e.identity_source = 'resume_text',
                  e.name_raw_provenance = 'resume_text',
                  e.name_canonical_provenance = CASE
                    WHEN $employer_name IS NULL THEN null
                    ELSE 'ai_derived_normalization' END,
                  e.source = 'resume',
                  e.schema_version = 2
              MERGE (r)-[at:AT_EMPLOYER]->(e)
              SET at.confidence = $employer_confidence,
                  at.source = 'resume',
                  at.raw_name = $employer_raw
            )
            """,
            {
                "person_id": person_id,
                "employer_id": employer_id,
                "employer_name": _meaningful_text(role.get("employer_canonical")),
                "employer_raw": role.get("employer_raw", ""),
                "employer_confidence": role.get("employer_confidence"),
                "role_id": role_id,
                "title_raw": role.get("title_raw", ""),
                "title_canonical": _meaningful_text(role.get("title_canonical")),
                "title_confidence": role.get("title_confidence"),
                "seniority": _infer_seniority(role.get("title_canonical", "")),
                "function": _infer_function(role.get("title_canonical", "")),
                "start_date_raw": role.get("start_date"),
                "end_date_raw": role.get("end_date"),
                "start_date": _normalize_optional_date(role.get("start_date")),
                "end_date": _normalize_optional_date(role.get("end_date"), present_as_none=True),
                "is_current": role.get("is_current", False),
                "employment_type": role.get("employment_type"),
                "entry_kind": _work_entry_kind(role),
                "location_raw": role.get("location_raw"),
                "description": role.get("description", ""),
                "sequence": i,
                "resume_fingerprint": resume_fingerprint,
            },
        ))
        stats["nodes_created"] += 1 + int(employer_id is not None)
        stats["edges_created"] += 1 + int(employer_id is not None)

        # Achievements for this role
        for ach_index, ach in enumerate(extraction.get("achievements", []), start=1):
            if ach.get("in_role_sequence") == i:
                ach_id = _resume_owned_record_id(
                    "achievement",
                    person_id,
                    (role_id, ach.get("description")),
                    achievement_identity_counts,
                )
                written_achievement_ids.append(ach_id)
                graph_statements.append((
                    """
                    MATCH (r:Role {id: $role_id})
                    MERGE (a:Achievement {id: $ach_id})
                    SET a.description = $description,
                        a.metric_type = $metric_type,
                        a.metric_value = $metric_value,
                        a.metric_unit = $metric_unit,
                        a.context = $context,
                        a.in_role_sequence = $in_role_sequence,
                        a.source = 'resume',
                        a.resume_fingerprint = $resume_fingerprint,
                        a.schema_version = 2
                    MERGE (r)-[:HAS_ACHIEVEMENT]->(a)
                    """,
                    {
                        "role_id": role_id,
                        "ach_id": ach_id,
                        "description": ach.get("description", ""),
                        "metric_type": ach.get("metric_type", "qualitative"),
                        "metric_value": ach.get("metric_value"),
                        "metric_unit": ach.get("metric_unit"),
                        "context": ach.get("context", ""),
                        "in_role_sequence": ach.get("in_role_sequence"),
                        "resume_fingerprint": resume_fingerprint,
                    },
                ))
                stats["nodes_created"] += 1
                stats["edges_created"] += 1
                written_achievement_indexes.add(ach_index)

    _preserve_unlinked_achievements(
        additional_evidence,
        extraction.get("achievements", []),
        written_achievement_indexes,
    )

    # ── Step 3: Education ───────────────────────────────────────────────────
    for edu_index, edu in enumerate(extraction.get("education", []), start=1):
        edu_id = _resume_owned_record_id(
            "degree",
            person_id,
            (
                edu.get("institution_raw"),
                edu.get("degree_type"),
                edu.get("field"),
                edu.get("end_year"),
            ),
            degree_identity_counts,
        )
        inst_id = _source_entity_id(
            "inst",
            raw=edu.get("institution_raw"),
        )

        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (d:Degree {id: $edu_id})
            SET d.degree_type = $degree_type,
                d.field = $field,
                d.start_year = $start_year,
                d.end_year = $end_year,
                d.gpa = $gpa,
                d.honors = $honors,
                d.institution_raw = $institution_raw,
                d.institution_canonical = $institution_canonical,
                d.institution_raw_provenance = 'resume_text',
                d.institution_canonical_provenance = CASE
                  WHEN $institution_canonical IS NULL THEN null
                  ELSE 'ai_derived_normalization' END,
                d.source = 'resume',
                d.resume_fingerprint = $resume_fingerprint,
                d.schema_version = 2
            MERGE (p)-[earned:EARNED_DEGREE]->(d)
            SET earned.source = 'resume',
                earned.resume_fingerprint = $resume_fingerprint
            WITH d
            OPTIONAL MATCH (d)-[old_rel:FROM_INSTITUTION]->(old_inst:Institution)
            WHERE $inst_id IS NULL OR old_inst.canonical_id <> $inst_id
            WITH d, collect(old_rel) AS old_rels
            FOREACH (rel IN old_rels | DELETE rel)
            WITH d
            FOREACH (_ IN CASE WHEN $inst_id IS NULL THEN [] ELSE [1] END |
              MERGE (inst:Institution {canonical_id: $inst_id})
              SET inst.name = $inst_name,
                  inst.name_raw = $institution_raw,
                  inst.name_canonical = $institution_canonical,
                  inst.identity_source = 'resume_text',
                  inst.name_raw_provenance = 'resume_text',
                  inst.name_canonical_provenance = CASE
                    WHEN $institution_canonical IS NULL THEN null
                    ELSE 'ai_derived_normalization' END,
                  inst.source = 'resume',
                  inst.schema_version = 2
              MERGE (d)-[from_inst:FROM_INSTITUTION]->(inst)
              SET from_inst.source = 'resume'
            )
            """,
            {
                "person_id": person_id,
                "inst_id": inst_id,
                "inst_name": edu.get("institution_raw", ""),
                "institution_raw": edu.get("institution_raw"),
                "institution_canonical": _meaningful_text(
                    edu.get("institution_canonical")
                ),
                "edu_id": edu_id,
                "degree_type": edu.get("degree_type"),
                "field": edu.get("field", ""),
                "start_year": edu.get("start_year"),
                "end_year": edu.get("end_year"),
                "gpa": edu.get("gpa"),
                "honors": edu.get("honors"),
                "resume_fingerprint": resume_fingerprint,
            },
        ))
        stats["nodes_created"] += 1 + int(inst_id is not None)
        stats["edges_created"] += 1 + int(inst_id is not None)

    # ── Step 4: Skills, identified by what the candidate wrote ───────────────
    # A skill's identity is its own wording, not a slot in SKILL_TAXONOMY. The
    # taxonomy holds 101 hand-written entries and cannot describe most careers:
    # a QA engineer's Selenium, TestNG, Appium, RestAssured and STLC have no
    # entry at all. Keying skills on it dropped 32 of 39 real skills from one
    # resume into the review queue, which the profile then rendered back to the
    # candidate as "Additional Resume Details".
    #
    # So canonical_id is an attribute now, not the key. It is attached when the
    # taxonomy recognises the skill and left absent otherwise; absent means "not
    # resolved yet", never "not a skill". Matching is the vector index's job.
    raw_skills = extraction.get("skills", [])
    raw_skill_names = [s.get("skill_raw", "") for s in raw_skills]

    if raw_skill_names:
        phase_started = time.perf_counter()
        canonical_results = await canonicalize_batch(raw_skill_names)
        _log_phase("canonicalization", phase_started, skills=len(raw_skill_names))
        canonicalization_usage = _canonicalization_usage(canonical_results)
        seen_skill_ids: set[str] = set()

        for skill_index, skill_data in enumerate(raw_skills, start=1):
            if skill_index <= len(canonical_results):
                canonical_id, canon_conf = canonical_results[skill_index - 1]
            else:
                canonical_id, canon_conf = None, 0.0
            if canonical_id is None or canon_conf < 0.80:
                # Still worth reviewing - the taxonomy may want this term - but
                # review is no longer a condition of being stored.
                stats["review_queue"].append({
                    "type": "skill",
                    "reason": "low_canonical_confidence",
                    "raw": skill_data.get("skill_raw"),
                    "confidence": canon_conf,
                })
                canonical_id, canon_conf = None, 0.0

            skill_name = _meaningful_text(skill_data.get("skill_raw"))
            if skill_name is None:
                _add_additional_evidence(
                    additional_evidence,
                    category="skill",
                    reason="skill_without_identity",
                    data={"index": skill_index, **skill_data},
                    text=skill_data.get("skill_raw") or "",
                )
                continue

            # Identity is the candidate's wording. Two people writing "Selenium
            # WebDriver" share a node; "SQL", "MySQL" and "MS SQL Server" no
            # longer collapse into each other because one taxonomy id was free
            # and the others were not.
            skill_id = _skill_node_id(skill_name)
            if skill_id in seen_skill_ids:
                _add_additional_evidence(
                    additional_evidence,
                    category="skill",
                    reason="duplicate_skill_entry",
                    data={"index": skill_index, **skill_data},
                    text=skill_data.get("skill_raw") or "",
                )
                continue
            seen_skill_ids.add(skill_id)

            graph_statements.append((
                """
                MERGE (p:Person {id: $person_id})
                MERGE (s:Skill {id: $skill_id})
                  ON CREATE SET s.name = $skill_name, s.schema_version = 2
                // Not s.canonical_id: that property carries a UNIQUE
                // constraint, so two skills sharing one taxonomy concept -
                // which is what a taxonomy is for - would abort the batch.
                // The link is an attribute here, and many may share it.
                SET s.taxonomy_id = $canonical_id,
                    s.taxonomy_mapped = $canonical_id IS NOT NULL
                MERGE (p)-[hs:HAS_SKILL {source: 'resume'}]->(s)
                SET hs.skill_raw = $skill_name,
                    hs.proficiency = $proficiency,
                    hs.years_of_use = $years,
                    hs.confidence = $confidence,
                    hs.canonical_conf = $canon_conf,
                    hs.extraction_canonical_confidence = $extraction_canon_conf,
                    hs.source = 'resume',
                    hs.is_primary = $is_primary,
                    hs.context_snippets_json = $context_snippets_json,
                    hs.resume_fingerprint = $resume_fingerprint
                """,
                {
                    "person_id": person_id,
                    "skill_id": skill_id,
                    "canonical_id": canonical_id,
                    "skill_name": skill_name,
                    "proficiency": skill_data.get("proficiency_inferred"),
                    "years": skill_data.get("years_mentioned"),
                    "confidence": skill_data.get("proficiency_confidence"),
                    "canon_conf": canon_conf,
                    "extraction_canon_conf": skill_data.get("canonical_confidence"),
                    "is_primary": (
                        skill_data.get("proficiency_inferred") >= 0.7
                        if isinstance(skill_data.get("proficiency_inferred"), (int, float))
                        else None
                    ),
                    "context_snippets_json": json.dumps(skill_data.get("context_snippets") or [], default=str),
                    "resume_fingerprint": resume_fingerprint,
                },
            ))
            stats["nodes_created"] += 1
            stats["edges_created"] += 1
            skills_written += 1

    # ── Step 5: Certifications ───────────────────────────────────────────────
    for cert_index, cert in enumerate(extraction.get("certifications", []), start=1):
        if not _meaningful_text(cert.get("name")) and not _meaningful_text(cert.get("issuer")):
            _add_additional_evidence(
                additional_evidence,
                category="certification",
                reason="certification_without_identity",
                data={"index": cert_index, **cert},
                text=_evidence_text(cert),
            )
            continue

        cert_id = _stable_id(
            "certification",
            str(cert.get("name") or "").casefold(),
            str(cert.get("issuer") or "").casefold(),
        )
        written_certification_ids.append(cert_id)
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (c:Certification {id: $cert_id})
            SET c.name = $name,
                c.issuer = $issuer,
                c.source = 'resume',
                c.schema_version = 2
            MERGE (p)-[hc:HAS_CERTIFICATION {source: 'resume'}]->(c)
            SET hc.year = $year,
                hc.source = 'resume',
                hc.resume_fingerprint = $resume_fingerprint
            """,
            {
                "person_id": person_id,
                "cert_id": cert_id,
                "name": cert.get("name", ""),
                "issuer": cert.get("issuer", ""),
                "year": cert.get("year"),
                "resume_fingerprint": resume_fingerprint,
            },
        ))
        stats["nodes_created"] += 1
        stats["edges_created"] += 1

    # ── Step 6: Preserve unmapped / low-confidence evidence ──────────────────
    for evidence in additional_evidence:
        data_json = json.dumps(evidence.get("data", {}), default=str, sort_keys=True)
        evidence_text = evidence.get("text", "")
        data_hash = _evidence_hash(
            evidence["category"], evidence["reason"], evidence_text, data_json
        )
        evidence_id = _stable_id(
            "additional-evidence", person_id, data_hash
        )
        written_evidence_ids.append(evidence_id)
        graph_statements.append((
            """
            MERGE (p:Person {id: $person_id})
            MERGE (ae:AdditionalEvidence {id: $evidence_id})
              ON CREATE SET ae.created_at = datetime()
            SET ae.person_id = $person_id,
                ae.category = $category,
                ae.reason = $reason,
                ae.text = $text,
                ae.data_json = $data_json,
                ae.data_hash = $data_hash,
                ae.source = 'resume_pipeline',
                ae.resume_fingerprint = $resume_fingerprint,
                ae.schema_version = 2,
                ae.updated_at = datetime()
            MERGE (p)-[has_evidence:HAS_ADDITIONAL_EVIDENCE]->(ae)
            SET has_evidence.source = 'resume',
                has_evidence.resume_fingerprint = $resume_fingerprint
            """,
            {
                "person_id": person_id,
                "evidence_id": evidence_id,
                "category": evidence["category"],
                "reason": evidence["reason"],
                "text": evidence_text,
                "data_json": data_json,
                "data_hash": data_hash,
                "resume_fingerprint": resume_fingerprint,
            },
        ))
        stats["nodes_created"] += 1
        stats["edges_created"] += 1

    ai_usage = _resume_ai_usage(extraction_usage, canonicalization_usage)
    ingestion_summary = {
        "nodes_created": stats["nodes_created"],
        "edges_created": stats["edges_created"],
        "work_history_entries": len(extraction.get("work_history", [])),
        "education_entries": len(extraction.get("education", [])),
        "skills_extracted": len(raw_skills),
        "skills_written": skills_written,
        "certifications": len(extraction.get("certifications", [])),
        "additional_evidence": len(additional_evidence),
        "skipped": stats["skipped"],
        "review_queue_size": len(stats["review_queue"]),
        "validation_status": validation["status"],
        "provenance_mode": correlation["mode"],
        # What the ingest had to do to accept the document. Silence here would
        # make a salvaged resume indistinguishable from a cleanly read one, and
        # the difference is exactly what tells us the reading needs work.
        "quarantined_records": len(quarantined),
        "retried_sections": retried_sections,
        "structured_sections": structured_sections,
        "preserved_source_lines": len(preserved_units),
    }
    source_id = _stable_id("resume-source", person_id)
    graph_statements.append((
        """
        MERGE (p:Person {id: $person_id})
        MERGE (source:ResumeSource {id: $source_id})
          ON CREATE SET source.created_at = datetime()
        SET source.person_id = $person_id,
            source.resume_fingerprint = $resume_fingerprint,
            source.resume_text = $resume_text,
            source.content_sha256 = $resume_fingerprint,
            source.content_characters = $content_characters,
            source.content_bytes = $content_bytes,
            source.extraction_json = $extraction_json,
            source.ingestion_summary_json = $ingestion_summary_json,
            source.validation_json = $validation_json,
            source.extraction_provider = $extraction_provider,
            source.extraction_model = $extraction_model,
            source.upload_order = $upload_order,
            source.ingestion_status = 'graph_committed',
            source.memory_sync_status = 'pending',
            source.schema_version = 1,
            source.updated_at = datetime()
        MERGE (p)-[has_source:HAS_RESUME_SOURCE]->(source)
        SET has_source.resume_fingerprint = $resume_fingerprint,
            has_source.upload_order = $upload_order,
            has_source.is_current = false
        """,
        {
            "person_id": person_id,
            "source_id": source_id,
            "resume_fingerprint": resume_fingerprint,
            "resume_text": resume_text,
            "content_characters": len(resume_text),
            "content_bytes": len(resume_text.encode("utf-8")),
            "extraction_json": json.dumps(extraction, default=str, sort_keys=True),
            "ingestion_summary_json": json.dumps(
                ingestion_summary, default=str, sort_keys=True
            ),
            "validation_json": json.dumps(validation, sort_keys=True),
            # Not response.provider: a rebuild has no response, because it
            # reuses the stored extraction instead of calling the model.
            "extraction_provider": extraction_usage.get("provider"),
            "extraction_model": extraction_usage.get("model"),
            "upload_order": upload_order,
        },
    ))
    graph_statements.append((
        """
        MERGE (p:Person {id: $person_id})
        WITH p
        OPTIONAL MATCH (p)-[source_rel:HAS_RESUME_SOURCE]->(source:ResumeSource)
        SET source_rel.is_current = CASE
              WHEN source.id = $source_id THEN true ELSE false END
        WITH DISTINCT p
        SET p.resume_name = CASE WHEN $resume_name IS NULL THEN p.resume_name ELSE $resume_name END,
            p.current_resume_fingerprint = $resume_fingerprint,
            p.current_resume_upload_order = CASE
              WHEN $upload_order IS NULL THEN p.current_resume_upload_order
              ELSE $upload_order END,
            p.embedding = null,
            p.resume_snapshot_updated_at = datetime()
        """,
        {
            "person_id": person_id,
            "source_id": source_id,
            "resume_fingerprint": resume_fingerprint,
            "upload_order": upload_order,
            "resume_name": _resume_identity_name(extraction),
        },
    ))
    graph_statements.extend(
        _resume_graph_prune_statements(
            person_id=person_id,
            resume_fingerprint=resume_fingerprint,
            source_id=source_id,
            written_role_ids=written_role_ids,
            written_certification_ids=written_certification_ids,
            written_achievement_ids=written_achievement_ids,
            written_evidence_ids=written_evidence_ids,
        )
    )
    try:
        status, memory_sync, concurrent_reuse = await _commit_resume_snapshot(
            person_id=person_id,
            source_id=source_id,
            extraction=extraction,
            graph_statements=graph_statements,
            resume_text=resume_text,
            resume_fingerprint=resume_fingerprint,
            upload_order=upload_order,
            rebuild_graph=rebuild_graph,
            expected_identity_epoch=operation_identity_epoch,
        )
    except ResumeUploadSuperseded as exc:
        return _superseded_resume_response(
            person_id=person_id,
            resume_fingerprint=resume_fingerprint,
            upload_order=upload_order,
            current_upload_order=exc.current_upload_order,
            current_resume_fingerprint=exc.current_resume_fingerprint,
            reason=exc.reason,
            extraction_usage=extraction_usage,
            canonicalization_usage=canonicalization_usage,
            validation=validation,
        )
    except semantic_memory.PersonErasedError:
        return _erased_resume_response(
            person_id=person_id,
            resume_fingerprint=resume_fingerprint,
            extraction_usage=extraction_usage,
            canonicalization_usage=canonicalization_usage,
            reused_snapshot=False,
        )

    if concurrent_reuse is not None:
        return {
            **concurrent_reuse,
            "tokens_used": tokens_used + canonicalization_usage["total_tokens"],
            "estimated_cost_usd": round(
                extraction_usage["estimated_cost_usd"]
                + canonicalization_usage["estimated_cost_usd"],
                10,
            ),
            "ai_usage": ai_usage,
            "concurrent_reuse": True,
        }

    return {
        "status": status,
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "upload_order": upload_order,
        "graph_status": "committed",
        "reused_snapshot": False,
        "memory_sync": memory_sync,
        "validation": validation,
        **ingestion_summary,
        "tokens_used": tokens_used + canonicalization_usage["total_tokens"],
        "estimated_cost_usd": round(
            extraction_usage["estimated_cost_usd"]
            + canonicalization_usage["estimated_cost_usd"],
            10,
        ),
        "ai_usage": ai_usage,
    }


# ── Helpers ──────────────────────────────────────────────────────────────────

class ResumeSourceIntegrityError(RuntimeError):
    """Stored source content cannot be trusted for snapshot reuse."""


class ResumeUploadSuperseded(RuntimeError):
    """This upload cannot replace the current ordered resume snapshot."""

    def __init__(
        self,
        *,
        reason: str,
        current_upload_order: int | None,
        current_resume_fingerprint: str | None,
    ):
        super().__init__(reason)
        self.reason = reason
        self.current_upload_order = current_upload_order
        self.current_resume_fingerprint = current_resume_fingerprint


def _resume_fingerprint(resume_text: str) -> str:
    return hashlib.sha256(resume_text.encode("utf-8")).hexdigest()


def _resume_owned_record_id(
    kind: str,
    person_id: str,
    identity_parts: tuple[Any, ...],
    occurrences: dict[tuple[str, ...], int],
) -> str:
    """Return a stable source identity while preserving repeated equal records."""

    identity = tuple(
        ("" if part is None else str(part)).strip().casefold()
        for part in identity_parts
    )
    occurrence = occurrences.get(identity, 0) + 1
    occurrences[identity] = occurrence
    return _stable_id(kind, person_id, *identity, occurrence)


def _same_resume_prune_statements(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Drop records this resume used to produce but no longer does.

    Every other prune here keys on the fingerprint changing, which answers "a
    new resume replaced the old one" and nothing else. Reading the same resume
    again is not that case: the fingerprint is identical, so a record the new
    reading corrects is not stale by that test and both survive. Identity
    covers the fields being corrected - a role is keyed on title, employer and
    start date - so fixing an employer does not update a role, it mints a
    second one beside the first. One resume produced ten roles for eight
    entries that way, and four certifications for two.

    So the current reading also says which records it wrote, and anything else
    this resume owns goes. Empty role/achievement/certification lists prune
    nothing: a run that wrote no roles has not established that the person
    holds none. Additional evidence is the exception because the accepted
    extraction is authoritative for that catch-all, including an empty list;
    otherwise a rebuild can never remove old heading-only or partial records.
    """
    statements: list[tuple[str, dict[str, Any]]] = []
    if params.get("written_role_ids"):
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[held:HELD_ROLE]->(role:Role)
            WHERE coalesce(role.resume_fingerprint, held.resume_fingerprint, '')
                    = $resume_fingerprint
              AND NOT role.id IN $written_role_ids
            OPTIONAL MATCH (role)-[:HAS_ACHIEVEMENT]->(achievement:Achievement)
            WITH collect(DISTINCT role) AS stale_roles,
                 collect(DISTINCT achievement) AS stale_achievements
            FOREACH (node IN stale_achievements | DETACH DELETE node)
            FOREACH (node IN stale_roles | DETACH DELETE node)
            """,
            params,
        ))
    if params.get("written_achievement_ids"):
        # An achievement is keyed on its role and its description, so a reading
        # that returns the same sentence with a full stop on the end writes a
        # second one. The role it hangs off is unchanged, so the prune above
        # never sees it.
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[:HELD_ROLE]->(:Role)
                  -[:HAS_ACHIEVEMENT]->(achievement:Achievement)
            WHERE coalesce(achievement.resume_fingerprint, '') = $resume_fingerprint
              AND NOT achievement.id IN $written_achievement_ids
            DETACH DELETE achievement
            """,
            params,
        ))
    if params.get("written_certification_ids"):
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[cert:HAS_CERTIFICATION]
                  ->(certification:Certification)
            WHERE coalesce(cert.resume_fingerprint, '') = $resume_fingerprint
              AND NOT certification.id IN $written_certification_ids
            DELETE cert
            """,
            params,
        ))
    if "written_evidence_ids" in params:
        statements.append((
            """
            MATCH (p:Person {id: $person_id})-[rel:HAS_ADDITIONAL_EVIDENCE]
                  ->(evidence:AdditionalEvidence)
            WHERE coalesce(evidence.resume_fingerprint, rel.resume_fingerprint, '')
                    = $resume_fingerprint
              AND NOT evidence.id IN $written_evidence_ids
            WITH collect(DISTINCT evidence) AS stale_evidence
            FOREACH (node IN stale_evidence | DETACH DELETE node)
            """,
            params,
        ))
    return statements


_RESUME_GRAPH_SOURCES = (
    "resume",
    "resume_pipeline",
    "resume_upload",
    "cv",
    "cv_import",
    "legacy",
    "legacy_import",
)
_LEGACY_UUID_PATTERN = (
    "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    "[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)


def _resume_graph_prune_statements(
    *,
    person_id: str,
    resume_fingerprint: str,
    source_id: str,
    written_role_ids: list[str] | None = None,
    written_certification_ids: list[str] | None = None,
    written_achievement_ids: list[str] | None = None,
    written_evidence_ids: list[str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Delete stale person-owned resume facts after current upserts succeed."""

    params = {
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "source_id": source_id,
        "resume_sources": list(_RESUME_GRAPH_SOURCES),
        "legacy_uuid_pattern": _LEGACY_UUID_PATTERN,
        "written_role_ids": list(written_role_ids or []),
        "written_certification_ids": list(written_certification_ids or []),
        "written_achievement_ids": list(written_achievement_ids or []),
    }
    # None means this caller did not produce an authoritative extraction (the
    # same-file snapshot-reuse path, for example). An explicit empty list means
    # it did, and that no AdditionalEvidence belongs to this resume anymore.
    if written_evidence_ids is not None:
        params["written_evidence_ids"] = list(written_evidence_ids)
    return _same_resume_prune_statements(params) + [
        (
            """
            MATCH (p:Person {id: $person_id})-[cert:HAS_CERTIFICATION]
                  ->(certification:Certification)
            WHERE cert.resume_fingerprint IS NULL
              AND cert.source IS NULL
              AND certification.id IS NULL
              AND certification.source IS NULL
              AND certification.schema_version = 1
            SET cert.source = 'legacy_import',
                cert.resume_fingerprint = 'legacy_unversioned',
                certification.legacy_resume_migration = true
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[held:HELD_ROLE]->(role:Role)
            WHERE role.resume_fingerprint IS NULL
              AND held.resume_fingerprint IS NULL
              AND role.source IS NULL
              AND held.source IS NULL
              AND role.schema_version = 1
              AND held.sequence IS NOT NULL
              AND toString(role.id) =~ $legacy_uuid_pattern
            SET role.source = 'legacy_import',
                role.resume_fingerprint = 'legacy_unversioned',
                held.source = 'legacy_import',
                held.resume_fingerprint = 'legacy_unversioned'
            WITH role
            OPTIONAL MATCH (role)-[:HAS_ACHIEVEMENT]->(achievement:Achievement)
            WHERE achievement.resume_fingerprint IS NULL
              AND achievement.source IS NULL
            SET achievement.source = 'legacy_import',
                achievement.resume_fingerprint = 'legacy_unversioned'
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[earned]->(degree:Degree)
            WHERE type(earned) IN ['EARNED_DEGREE', 'HAS_EDUCATION']
              AND degree.resume_fingerprint IS NULL
              AND earned.resume_fingerprint IS NULL
              AND degree.source IS NULL
              AND earned.source IS NULL
              AND degree.schema_version = 1
              AND toString(degree.id) =~ $legacy_uuid_pattern
            SET degree.source = 'legacy_import',
                degree.resume_fingerprint = 'legacy_unversioned',
                earned.source = 'legacy_import',
                earned.resume_fingerprint = 'legacy_unversioned'
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[held:HELD_ROLE]->(role:Role)
            WHERE coalesce(role.resume_fingerprint, held.resume_fingerprint, '')
                    <> $resume_fingerprint
              AND (
                role.resume_fingerprint IS NOT NULL OR
                held.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(held.source, role.source, '')) IN $resume_sources
              )
            OPTIONAL MATCH (role)-[:HAS_ACHIEVEMENT]->(achievement:Achievement)
            WITH collect(DISTINCT role) AS stale_roles,
                 collect(DISTINCT achievement) AS stale_achievements
            FOREACH (node IN stale_achievements | DETACH DELETE node)
            FOREACH (node IN stale_roles | DETACH DELETE node)
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[:HELD_ROLE]->(:Role)
                  -[:HAS_ACHIEVEMENT]->(achievement:Achievement)
            WHERE coalesce(achievement.resume_fingerprint, '')
                    <> $resume_fingerprint
              AND (
                achievement.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(achievement.source, '')) IN $resume_sources
              )
            WITH collect(DISTINCT achievement) AS stale_achievements
            FOREACH (node IN stale_achievements | DETACH DELETE node)
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[rel:HAS_ACHIEVEMENT]
                  ->(achievement:Achievement)
            WHERE coalesce(achievement.resume_fingerprint, rel.resume_fingerprint, '')
                    <> $resume_fingerprint
              AND (
                achievement.resume_fingerprint IS NOT NULL OR
                rel.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(rel.source, achievement.source, '')) IN $resume_sources
              )
            WITH collect(DISTINCT achievement) AS stale_achievements
            FOREACH (node IN stale_achievements | DETACH DELETE node)
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[rel]->(degree)
            WHERE type(rel) IN ['EARNED_DEGREE', 'HAS_EDUCATION']
              AND coalesce(degree.resume_fingerprint, rel.resume_fingerprint, '')
                    <> $resume_fingerprint
              AND (
                degree.resume_fingerprint IS NOT NULL OR
                rel.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(rel.source, degree.source, '')) IN $resume_sources
              )
            WITH collect(DISTINCT degree) AS stale_degrees
            FOREACH (node IN stale_degrees | DETACH DELETE node)
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[rel:HAS_ADDITIONAL_EVIDENCE]
                  ->(evidence:AdditionalEvidence)
            WHERE coalesce(evidence.resume_fingerprint, rel.resume_fingerprint, '')
                    <> $resume_fingerprint
              AND (
                evidence.resume_fingerprint IS NOT NULL OR
                rel.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(rel.source, evidence.source, '')) IN $resume_sources
              )
            WITH collect(DISTINCT evidence) AS stale_evidence
            FOREACH (node IN stale_evidence | DETACH DELETE node)
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[rel]->()
            WHERE type(rel) IN ['HAS_SKILL', 'HAS_CERTIFICATION']
              AND coalesce(rel.resume_fingerprint, '') <> $resume_fingerprint
              AND (
                rel.resume_fingerprint IS NOT NULL OR
                toLower(coalesce(rel.source, '')) IN $resume_sources
              )
            DELETE rel
            """,
            params,
        ),
        (
            """
            MATCH (certification:Certification {legacy_resume_migration: true})
            WHERE NOT ()-[:HAS_CERTIFICATION]->(certification)
            DETACH DELETE certification
            """,
            params,
        ),
        (
            """
            MATCH (p:Person {id: $person_id})-[rel:HAS_RESUME_SOURCE]
                  ->(source:ResumeSource)
            WHERE source.id <> $source_id
            DELETE rel
            WITH source
            OPTIONAL MATCH ()-[other:HAS_RESUME_SOURCE]->(source)
            WITH source, count(other) AS remaining_owners
            WHERE remaining_owners = 0
            DETACH DELETE source
            """,
            params,
        ),
    ]


async def _load_resume_snapshot(
    person_id: str,
    resume_fingerprint: str,
) -> dict[str, Any] | None:
    source_id = _stable_id("resume-source", person_id)
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})
        OPTIONAL MATCH (p)-[:HAS_RESUME_SOURCE]->(source:ResumeSource {id: $source_id})
        WHERE p.current_resume_fingerprint = $resume_fingerprint
          AND source.content_sha256 = $resume_fingerprint
        RETURN p.current_resume_fingerprint AS current_resume_fingerprint,
               source.id AS source_id,
               source.resume_text AS resume_text,
               source.content_sha256 AS content_sha256,
               source.extraction_json AS extraction_json,
               source.ingestion_summary_json AS ingestion_summary_json,
               source.memory_sync_status AS memory_sync_status
        """,
        {
            "person_id": person_id,
            "source_id": source_id,
            "resume_fingerprint": resume_fingerprint,
        },
    )
    if not rows or not rows[0].get("source_id"):
        return None
    return rows[0]


async def load_current_resume(person_id: str) -> dict[str, Any] | None:
    """The resume this person actually uploaded, as it was read at upload.

    The Resume Optimizer used to rebuild a resume out of the graph, which meant
    it could only ever show what extraction managed to capture: a role whose
    employer was dropped, or an achievement that failed provenance, simply was
    not there. People read that as their resume having been lost. The text is
    on file either way, so serve the file.
    """
    state = await _current_resume_upload_state(person_id)
    fingerprint = state.get("current_resume_fingerprint")
    if not fingerprint:
        return None
    snapshot = await _load_resume_snapshot(person_id, str(fingerprint))
    if not snapshot:
        return None
    text = snapshot.get("resume_text")
    if not isinstance(text, str) or not text.strip():
        return None
    return {
        "resume_text": text,
        "resume_fingerprint": str(fingerprint),
        "upload_order": state.get("current_resume_upload_order"),
        "characters": len(text),
    }


async def _current_resume_upload_state(person_id: str) -> dict[str, Any]:
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})
        RETURN p.current_resume_upload_order AS current_resume_upload_order,
               p.current_resume_fingerprint AS current_resume_fingerprint,
               p.latest_resume_upload_order AS latest_resume_upload_order,
               coalesce(p.latest_resume_identity_epoch, 0)
                 AS latest_resume_identity_epoch
        """,
        {"person_id": person_id},
    )
    if not rows:
        return {
            "current_resume_upload_order": None,
            "current_resume_fingerprint": None,
            "latest_resume_upload_order": None,
            "latest_resume_identity_epoch": None,
        }
    return rows[0]


def _resume_upload_conflict_reason(
    *,
    upload_order: int | None,
    resume_fingerprint: str,
    state: dict[str, Any],
    identity_epoch: int | None = None,
) -> str | None:
    current_order = state.get("current_resume_upload_order")
    current_fingerprint = state.get("current_resume_fingerprint")
    latest_order = state.get("latest_resume_upload_order")
    latest_identity_epoch = state.get("latest_resume_identity_epoch")
    if upload_order is None:
        return "missing_resume_upload_order" if type(current_order) is int else None
    if type(upload_order) is not int or upload_order < 1:
        return "invalid_resume_upload_order"
    if (
        type(identity_epoch) is int
        and latest_identity_epoch != identity_epoch
    ):
        return "resume_identity_epoch_conflict"
    if type(latest_order) is int and upload_order > latest_order:
        return "unreserved_resume_upload_order"
    if type(current_order) is not int:
        return None
    if upload_order < current_order:
        return "newer_resume_upload_committed"
    if upload_order == current_order and resume_fingerprint != current_fingerprint:
        return "resume_upload_order_conflict"
    return None


def _record_resume_upload_order_statement(
    *,
    person_id: str,
    source_id: str,
    upload_order: int,
) -> tuple[str, dict[str, Any]]:
    return (
        """
        MATCH (p:Person {id: $person_id})
              -[has_source:HAS_RESUME_SOURCE]->(source:ResumeSource {id: $source_id})
        SET p.current_resume_upload_order = $upload_order,
            source.upload_order = $upload_order,
            has_source.upload_order = $upload_order
        """,
        {
            "person_id": person_id,
            "source_id": source_id,
            "upload_order": upload_order,
        },
    )


async def reserve_resume_upload_order(
    person_id: str,
    *,
    expected_identity_epoch: int | None = None,
    idempotency_key: str | None = None,
) -> int:
    """Issue a person-scoped order before UI extraction starts.

    A client-generated key makes the reservation safe to replay when its first
    response is lost. The key is scoped by both person and identity epoch; old
    clients that omit it retain the original allocate-on-every-call behavior.
    """

    idempotency_key = str(idempotency_key or "").strip() or None

    guard = (
        semantic_memory.person_ingestion_guard(person_id)
        if expected_identity_epoch is None
        else semantic_memory.person_ingestion_guard(
            person_id,
            expected_identity_epoch=expected_identity_epoch,
        )
    )
    async with guard as identity_epoch:
        identity_epoch = identity_epoch if type(identity_epoch) is int else 0
        if await _graph_person_is_tombstoned(person_id):
            raise semantic_memory.PersonErasedError(
                "person has a graph erasure tombstone"
            )
        rows = await run_write(
            """
            MERGE (p:Person {id: $person_id})
            SET p.latest_resume_upload_order = CASE
                  WHEN $idempotency_key IS NOT NULL
                       AND p.latest_resume_reservation_key = $idempotency_key
                       AND coalesce(p.latest_resume_identity_epoch, 0)
                           = $identity_epoch
                       AND p.latest_resume_upload_order IS NOT NULL
                  THEN p.latest_resume_upload_order
                  WHEN coalesce(p.latest_resume_upload_order, 0)
                       >= coalesce(p.current_resume_upload_order, 0)
                  THEN coalesce(p.latest_resume_upload_order, 0) + 1
                  ELSE coalesce(p.current_resume_upload_order, 0) + 1
                END,
                p.latest_resume_identity_epoch = $identity_epoch,
                p.latest_resume_reservation_key = $idempotency_key,
                p.resume_upload_reserved_at = datetime()
            RETURN p.latest_resume_upload_order AS upload_order
            """,
            {
                "person_id": person_id,
                "identity_epoch": identity_epoch,
                "idempotency_key": idempotency_key,
            },
        )
        if not rows or type(rows[0].get("upload_order")) is not int:
            raise RuntimeError("resume upload reservation did not return an order")
        return rows[0]["upload_order"]


def _repair_stored_extraction(extraction: dict[str, Any]) -> dict[str, Any]:
    """Fill in what a stored extraction is missing but the contract requires.

    Records preserved from uncovered source lines were written without their
    ``details`` field, so re-reading them failed the contract and refused an
    upload of a resume that was already on file and already in the graph. New
    ones carry it; these are the ones already written.

    Only the absent field is added, and it is added empty. There is nothing to
    put in it - the record is one verbatim line of the resume, which is already
    in ``text`` - so this restores the shape without inventing content.
    """
    records = extraction.get("additional_evidence")
    if not isinstance(records, list):
        return extraction
    repaired = [
        {**record, "details": {}}
        if isinstance(record, dict) and "details" not in record
        else record
        for record in records
    ]
    if repaired == records:
        return extraction
    return {**extraction, "additional_evidence": repaired}


def _snapshot_extraction(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """The extraction stored alongside a resume, or None if unusable.

    A rebuild is a convenience, not a correctness boundary: if the stored JSON
    is missing or malformed there is nothing to rebuild from, and the caller is
    told to re-upload rather than being handed a half-written profile.
    """
    if not snapshot:
        return None
    try:
        extraction = json.loads(str(snapshot.get("extraction_json") or ""))
    except (TypeError, ValueError):
        return None
    if not isinstance(extraction, dict):
        return None
    return _repair_stored_extraction(extraction)


async def rebuild_profile_from_snapshot(
    person_id: str,
    *,
    re_extract: bool = False,
    expected_identity_epoch: int | None = None,
) -> dict[str, Any]:
    """Re-run the graph write for the resume already on file.

    Uploading the same resume again cannot achieve this - that path reuses the
    snapshot and reports ``nodes_created: 0`` - so a change to how the graph is
    written would otherwise only ever reach people who happen to upload a
    different file.
    """
    operation_identity_epoch = expected_identity_epoch
    if operation_identity_epoch is None:
        operation_identity_epoch = await semantic_memory.person_identity_epoch(
            person_id
        )
        operation_identity_epoch = (
            operation_identity_epoch
            if type(operation_identity_epoch) is int
            else 0
        )

    state = await _current_resume_upload_state(person_id)
    resume_fingerprint = state.get("current_resume_fingerprint")
    if not resume_fingerprint:
        return {
            "status": "error",
            "reason": "no_resume_on_file",
            "message": "There is no stored resume to rebuild from.",
            "retryable": False,
        }

    snapshot = await _load_resume_snapshot(person_id, str(resume_fingerprint))
    resume_text = (snapshot or {}).get("resume_text")
    if not isinstance(resume_text, str) or not resume_text:
        return {
            "status": "error",
            "reason": "resume_snapshot_unavailable",
            "message": (
                "The stored resume could not be read, so the profile cannot be "
                "rebuilt. Please upload the resume again."
            ),
            "retryable": False,
        }

    return await ingest_resume(
        person_id,
        resume_text,
        upload_order=state.get("current_resume_upload_order"),
        rebuild_graph=True,
        reuse_extraction=not re_extract,
        expected_identity_epoch=operation_identity_epoch,
    )


async def _reuse_resume_snapshot(
    *,
    person_id: str,
    resume_text: str,
    resume_fingerprint: str,
    snapshot: dict[str, Any],
    upload_order: int | None = None,
) -> dict[str, Any]:
    stored_text = snapshot.get("resume_text")
    if (
        not isinstance(stored_text, str)
        or snapshot.get("content_sha256") != resume_fingerprint
        or _resume_fingerprint(stored_text) != resume_fingerprint
        or stored_text != resume_text
    ):
        raise ResumeSourceIntegrityError(
            "Stored resume source failed its integrity check"
        )

    try:
        extraction = json.loads(str(snapshot.get("extraction_json") or ""))
    except (TypeError, ValueError) as exc:
        raise ResumeSourceIntegrityError(
            "Stored resume extraction is not valid JSON"
        ) from exc
    if not isinstance(extraction, dict):
        raise ResumeSourceIntegrityError(
            "Stored resume extraction must be a JSON object"
        )
    extraction = _repair_stored_extraction(extraction)

    contract_validation = validate_extraction_contract(
        extraction,
        allow_legacy_import=True,
    )
    correlation = (
        await _off_loop(
            correlate_extraction_to_cv,
            resume_text,
            extraction,
            allow_legacy_import=True,
        )
        if contract_validation["passed"]
        else {
            "gate": "cv_source_provenance",
            "status": "not_run",
            "passed": False,
            "reason": "extraction_contract_failed",
        }
    )
    # Re-uploading the same file lands here, and this re-gates an extraction
    # that already cleared the gate when it was written and is already in the
    # graph. Rejecting it now tells someone their upload failed while their
    # profile sits there intact, and every answer the ingest path has for a
    # shortfall - quarantine a bad field, keep the lines nothing covered - was
    # built into that path and never reached this one.
    #
    # So account for it the same way before refusing. The stored extraction is
    # not rewritten from here: this decides whether the upload is accepted, and
    # a re-upload that changes nothing should be accepted, because nothing
    # about the resume changed.
    if correlation.get("passed") is False:
        _survivor, correlation, _dropped = await _off_loop(
            _quarantine_unsupported_records, resume_text, extraction, correlation,
        )
        if not correlation.get("passed"):
            _survivor, correlation, _preserved = await _off_loop(
                _preserve_uncovered_source, resume_text, _survivor, correlation,
            )
    validation = _runtime_validation(contract_validation, correlation)
    if not validation["passed"]:
        reused_usage = _reused_snapshot_ai_usage()["extraction"]
        return _quality_failure_response(
            reason="stored_extraction_quality_failed",
            message="Stored resume extraction failed the runtime quality gate.",
            person_id=person_id,
            resume_text=resume_text,
            resume_fingerprint=resume_fingerprint,
            raw_extraction=str(snapshot.get("extraction_json") or ""),
            extraction=extraction,
            extraction_usage=reused_usage,
            validation=validation,
            reused_snapshot=True,
        )

    summary = {
        **_snapshot_summary(snapshot, extraction),
        "nodes_created": 0,
        "edges_created": 0,
    }
    is_current = snapshot.get("current_resume_fingerprint") == resume_fingerprint
    graph_status = "unchanged" if is_current else "reactivated"
    if not is_current:
        await _activate_resume_snapshot(person_id, resume_fingerprint, snapshot["source_id"])
    cleanup_statements = _resume_graph_prune_statements(
        person_id=person_id,
        resume_fingerprint=resume_fingerprint,
        source_id=snapshot["source_id"],
    )
    if upload_order is not None:
        cleanup_statements.append(
            _record_resume_upload_order_statement(
                person_id=person_id,
                source_id=snapshot["source_id"],
                upload_order=upload_order,
            )
        )
    await run_write_batch(cleanup_statements)

    memory_sync: dict[str, Any]
    status = "ok"
    if is_current and snapshot.get("memory_sync_status") == "synced":
        memory_sync = {"status": "synced", "operation": "unchanged"}
    else:
        try:
            await _sync_resume_memory(
                person_id,
                extraction,
                resume_event_id=resume_fingerprint,
            )
            memory_sync = {"status": "synced", "operation": "replayed"}
        except Exception as mem_exc:
            logger.warning(
                "Resume memory replay failed; error_type=%s",
                type(mem_exc).__name__,
            )
            status = "partial"
            memory_sync = {
                "status": "failed",
                "graph_status": graph_status,
                "retryable": True,
                "message": (
                    "Career graph snapshot is available, but semantic memory "
                    "synchronization did not complete. Re-upload the same resume to retry."
                ),
            }

        try:
            await _record_memory_sync_status(snapshot["source_id"], memory_sync["status"])
        except Exception as marker_exc:
            logger.warning(
                "Resume memory replay status could not be recorded; error_type=%s",
                type(marker_exc).__name__,
            )
            status = "partial"
            memory_sync["tracking_status"] = "unconfirmed"

    return {
        "status": status,
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "upload_order": upload_order,
        "graph_status": graph_status,
        "reused_snapshot": True,
        "memory_sync": memory_sync,
        "validation": validation,
        **summary,
        "tokens_used": 0,
        "estimated_cost_usd": 0.0,
        "ai_usage": _reused_snapshot_ai_usage(),
    }


def _snapshot_summary(
    snapshot: dict[str, Any], extraction: dict[str, Any]
) -> dict[str, Any]:
    try:
        summary = json.loads(str(snapshot.get("ingestion_summary_json") or ""))
    except (TypeError, ValueError):
        summary = None
    if isinstance(summary, dict):
        return summary
    return {
        "nodes_created": 0,
        "edges_created": 0,
        "work_history_entries": len(extraction.get("work_history", [])),
        "education_entries": len(extraction.get("education", [])),
        "skills_extracted": len(extraction.get("skills", [])),
        "skills_written": 0,
        "certifications": len(extraction.get("certifications", [])),
        "additional_evidence": len(extraction.get("additional_evidence", [])),
        "skipped": 0,
        "review_queue_size": 0,
    }


async def _activate_resume_snapshot(
    person_id: str, resume_fingerprint: str, source_id: str
) -> None:
    await run_write_batch([(
        """
        MATCH (p:Person {id: $person_id})
              -[:HAS_RESUME_SOURCE]->(selected:ResumeSource {id: $source_id})
        OPTIONAL MATCH (p)-[source_rel:HAS_RESUME_SOURCE]->(source:ResumeSource)
        SET source_rel.is_current = CASE
              WHEN source.id = selected.id THEN true ELSE false END
        WITH DISTINCT p, selected
        SET p.current_resume_fingerprint = $resume_fingerprint,
            p.resume_snapshot_updated_at = datetime(),
            selected.memory_sync_status = 'pending',
            selected.updated_at = datetime()
        """,
        {
            "person_id": person_id,
            "resume_fingerprint": resume_fingerprint,
            "source_id": source_id,
        },
    )])


async def _sync_resume_memory(
    person_id: str,
    extraction: dict[str, Any],
    *,
    resume_event_id: str,
) -> None:
    from memory import episodic, semantic

    entries = extraction.get("work_history", [])
    if not isinstance(entries, list):
        entries = []
    # A position, never a project delivered inside one: a project row is
    # is_current too, and is entries[0] on a resume that lists PROJECTS first.
    current_role = work_history.current_position(entries) or {}
    # Semantic memory stores the source fact. The AI-normalized title remains graph
    # metadata with explicit derived provenance.
    current_title = (
        current_role.get("title_raw")
        or current_role.get("title_canonical", "")
    )

    # Overlapping ranges count once. Summed, two projects dated alongside the
    # job they were delivered in added their years on top of it, and this
    # fact - asserted by the coach at confidence 0.9 for the life of the
    # profile - read close to double for a fourteen-year career.
    experience_years = int(round(work_history.experience_years(entries) or 0))

    raw_skills = extraction.get("skills", [])
    if not isinstance(raw_skills, list):
        raw_skills = []
    skill_names = [
        skill.get("skill_raw", "")
        for skill in raw_skills
        if isinstance(skill, dict) and skill.get("skill_raw")
    ]
    semantic_facts = [
        {
            "fact_type": "career_intent",
            "fact_key": "current_title",
            "fact_value": current_title,
            "confidence": 0.95,
        },
        {
            "fact_type": "career_intent",
            "fact_key": "experience_years",
            "fact_value": str(experience_years),
            "confidence": 0.9,
        },
        {
            "fact_type": "career_intent",
            "fact_key": "resume_ingested",
            "fact_value": True,
            "confidence": 1.0,
        },
    ]
    semantic_facts.extend(
        {
            "fact_type": "skills",
            "fact_key": skill.lower(),
            "fact_value": skill,
            "confidence": 0.85,
        }
        for skill in skill_names
    )
    await semantic.upsert_many(
        person_id,
        semantic_facts,
        source="resume_pipeline",
        replace_source=True,
    )
    try:
        await episodic.write_event(
            person_id=person_id,
            turn_type="resume_uploaded",
            content={
                "current_title": current_title,
                "experience_years": experience_years,
                "skills_count": len(skill_names),
                "work_history_entries": len(entries),
            },
            source="resume_pipeline",
            idempotency_key=f"resume_uploaded:{resume_event_id}",
        )
    except episodic.IdempotencyConflictError:
        # The event for this resume is already on record. Its content is
        # derived - the experience figure changes when the formula does
        # (9f6b890) - so a rebuild or a replay of the same file reached
        # here with a different payload, and the conflict turned every
        # such run into a permanent "partial" that re-uploading the same
        # resume could never clear. The facts above were replaced by
        # source and are current; the first event stands.
        logger.info(
            "resume_uploaded event already recorded person_id=%s", person_id
        )


async def _record_memory_sync_status(source_id: str, status: str) -> None:
    await run_write_batch([(
        """
        MATCH (source:ResumeSource {id: $source_id})
        SET source.memory_sync_status = $status,
            source.memory_sync_attempted_at = datetime(),
            source.memory_synced_at = CASE
              WHEN $status = 'synced' THEN datetime() ELSE source.memory_synced_at END,
            source.updated_at = datetime()
        """,
        {"source_id": source_id, "status": status},
    )])


async def _commit_resume_snapshot(
    *,
    person_id: str,
    source_id: str,
    extraction: dict[str, Any],
    graph_statements: list[tuple[str, dict[str, Any] | None]],
    resume_text: str | None = None,
    resume_fingerprint: str | None = None,
    upload_order: int | None = None,
    rebuild_graph: bool = False,
    expected_identity_epoch: int | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Commit graph and memory work while deletion is serialized for this person."""

    commit_guard = (
        semantic_memory.person_ingestion_guard(person_id)
        if expected_identity_epoch is None
        else semantic_memory.person_ingestion_guard(
            person_id,
            expected_identity_epoch=expected_identity_epoch,
        )
    )
    async with commit_guard:
        if await _graph_person_is_tombstoned(person_id):
            raise semantic_memory.PersonErasedError(
                "person has a graph erasure tombstone"
            )

        upload_state = await _current_resume_upload_state(person_id)
        conflict_reason = _resume_upload_conflict_reason(
            upload_order=upload_order,
            resume_fingerprint=resume_fingerprint or "",
            state=upload_state,
            identity_epoch=expected_identity_epoch,
        )
        if conflict_reason is not None:
            raise ResumeUploadSuperseded(
                reason=conflict_reason,
                current_upload_order=upload_state.get(
                    "current_resume_upload_order"
                ),
                current_resume_fingerprint=upload_state.get(
                    "current_resume_fingerprint"
                ),
            )

        if (
            resume_text is not None
            and resume_fingerprint is not None
            and not rebuild_graph
        ):
            existing_snapshot = await _load_resume_snapshot(
                person_id,
                resume_fingerprint,
            )
            if existing_snapshot is not None:
                reused = await _reuse_resume_snapshot(
                    person_id=person_id,
                    resume_text=resume_text,
                    resume_fingerprint=resume_fingerprint,
                    snapshot=existing_snapshot,
                    upload_order=upload_order,
                )
                return reused["status"], reused["memory_sync"], reused

        phase_started = time.perf_counter()
        await run_write_batch(graph_statements)
        _log_phase("graph_commit", phase_started, statements=len(graph_statements))

        status = "ok"
        try:
            await _sync_resume_memory(
                person_id,
                extraction,
                resume_event_id=resume_fingerprint or source_id,
            )
            memory_sync: dict[str, Any] = {"status": "synced"}
        except semantic_memory.PersonErasedError:
            raise
        except Exception as mem_exc:
            logger.warning(
                "Resume memory synchronization failed; error_type=%s",
                type(mem_exc).__name__,
            )
            status = "partial"
            memory_sync = {
                "status": "failed",
                "graph_status": "committed",
                "retryable": True,
                "message": (
                    "Career graph snapshot committed, but semantic memory synchronization "
                    "did not complete. Re-upload the same resume to retry without another "
                    "AI extraction."
                ),
            }

        try:
            await _record_memory_sync_status(source_id, memory_sync["status"])
        except Exception as marker_exc:
            logger.warning(
                "Resume memory synchronization status could not be recorded; error_type=%s",
                type(marker_exc).__name__,
            )
            status = "partial"
            memory_sync["tracking_status"] = "unconfirmed"

        return status, memory_sync, None


async def _graph_person_is_tombstoned(person_id: str) -> bool:
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})
        WHERE p.deleted_at IS NOT NULL
        RETURN true AS erased
        LIMIT 1
        """,
        {"person_id": person_id},
    )
    return any(row.get("erased") is True for row in rows)


def _erased_resume_response(
    *,
    person_id: str,
    resume_fingerprint: str,
    reused_snapshot: bool,
    extraction_usage: dict[str, Any] | None = None,
    canonicalization_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if extraction_usage is None:
        return {
            "status": "error",
            "reason": "person_erased",
            "message": "Resume ingestion is disabled because this identity was erased.",
            "person_id": person_id,
            "resume_fingerprint": resume_fingerprint,
            "graph_status": "not_written",
            "reused_snapshot": reused_snapshot,
            "retryable": False,
            "tokens_used": 0,
            "estimated_cost_usd": 0.0,
            "ai_usage": _reused_snapshot_ai_usage(),
        }

    canonicalization = canonicalization_usage or _empty_canonicalization_usage()
    return {
        "status": "error",
        "reason": "person_erased",
        "message": "Resume ingestion is disabled because this identity was erased.",
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "graph_status": "not_written",
        "reused_snapshot": reused_snapshot,
        "retryable": False,
        "tokens_used": (
            int(extraction_usage["total_tokens"])
            + int(canonicalization["total_tokens"])
        ),
        "estimated_cost_usd": round(
            float(extraction_usage["estimated_cost_usd"])
            + float(canonicalization["estimated_cost_usd"]),
            10,
        ),
        "ai_usage": _resume_ai_usage(extraction_usage, canonicalization),
    }


def _superseded_resume_response(
    *,
    person_id: str,
    resume_fingerprint: str,
    upload_order: int | None,
    current_upload_order: int | None,
    current_resume_fingerprint: str | None,
    reason: str,
    extraction_usage: dict[str, Any] | None = None,
    canonicalization_usage: dict[str, Any] | None = None,
    validation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonicalization = canonicalization_usage or _empty_canonicalization_usage(
        reason="resume upload was superseded"
    )
    if extraction_usage is None:
        ai_usage = _reused_snapshot_ai_usage()
        ai_usage["extraction"]["usage_source"] = "not_attempted_superseded"
        ai_usage["canonicalization"]["reason"] = "resume upload was superseded"
        tokens_used = 0
        estimated_cost = 0.0
    else:
        ai_usage = _resume_ai_usage(extraction_usage, canonicalization)
        tokens_used = int(extraction_usage["total_tokens"]) + int(
            canonicalization["total_tokens"]
        )
        estimated_cost = round(
            float(extraction_usage["estimated_cost_usd"])
            + float(canonicalization["estimated_cost_usd"]),
            10,
        )

    response = {
        "status": "superseded",
        "reason": reason,
        "message": (
            "A newer resume upload was kept; this older selection was not written."
            if reason == "newer_resume_upload_committed"
            else "This resume upload order is no longer eligible to replace the current snapshot."
        ),
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "upload_order": upload_order,
        "current_upload_order": current_upload_order,
        "current_resume_fingerprint": current_resume_fingerprint,
        "graph_status": "unchanged",
        "reused_snapshot": False,
        "nodes_created": 0,
        "edges_created": 0,
        "retryable": False,
        "tokens_used": tokens_used,
        "estimated_cost_usd": estimated_cost,
        "ai_usage": ai_usage,
    }
    if validation is not None:
        response["validation"] = validation
    return response


def _reused_snapshot_ai_usage() -> dict[str, Any]:
    return {
        "extraction": {
            "provider": None,
            "model": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "usage_source": "snapshot_reuse",
            "usage_estimated": False,
        },
        "canonicalization": _empty_canonicalization_usage(
            reason="stored snapshot reused"
        ),
        "total": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        },
    }


def _response_usage(response: Any) -> dict[str, Any]:
    metadata = response.metadata or {}
    return {
        "provider": response.provider,
        "model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "total_tokens": response.total_tokens,
        "estimated_cost_usd": float(metadata.get("estimated_cost_usd") or 0.0),
        "usage_source": metadata.get("usage_source", "provider"),
        "usage_estimated": bool(metadata.get("usage_estimated", False)),
    }


def _resume_ai_usage(
    extraction_usage: dict[str, Any],
    canonicalization_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonicalization = canonicalization_usage or _empty_canonicalization_usage()
    return {
        "extraction": extraction_usage,
        "canonicalization": canonicalization,
        "total": {
            "input_tokens": (
                int(extraction_usage["input_tokens"])
                + int(canonicalization["input_tokens"])
            ),
            "output_tokens": (
                int(extraction_usage["output_tokens"])
                + int(canonicalization["output_tokens"])
            ),
            "total_tokens": (
                int(extraction_usage["total_tokens"])
                + int(canonicalization["total_tokens"])
            ),
            "estimated_cost_usd": round(
                float(extraction_usage["estimated_cost_usd"])
                + float(canonicalization["estimated_cost_usd"]),
                10,
            ),
        },
    }


def _runtime_validation(
    contract: dict[str, Any],
    correlation: dict[str, Any],
) -> dict[str, Any]:
    passed = bool(contract.get("passed")) and bool(correlation.get("passed"))
    correlation_status = correlation.get("status")
    if not passed:
        status = "failed"
        disposition = "reject"
    elif correlation_status == "legacy_unverified":
        status = "passed_legacy_unverified"
        disposition = "accept_legacy"
    else:
        status = "passed"
        disposition = "accept"
    return {
        "gate": "resume_runtime_quality",
        "version": 1,
        "status": status,
        "passed": passed,
        "disposition": disposition,
        "contract": contract,
        "correlation": correlation,
    }


def _quality_failure_response(
    *,
    reason: str,
    message: str,
    person_id: str,
    resume_text: str,
    resume_fingerprint: str,
    raw_extraction: str,
    extraction: Any,
    extraction_usage: dict[str, Any],
    validation: dict[str, Any],
    reused_snapshot: bool = False,
) -> dict[str, Any]:
    """Return a billed, serializable rejection without mutating the career graph."""

    # An async upload that fails leaves no trace of what the model actually
    # returned: the diagnostics below travel in the HTTP response, and the
    # polling state deliberately drops them rather than cache resume content.
    # Counts carry no resume text, so they can be logged, and they are what
    # separates "the model returned nothing" from "the gate rejected it all".
    logger.warning(
        "resume_quality_failure reason=%s records=%s raw_chars=%d",
        reason,
        _section_record_counts(extraction),
        len(raw_extraction),
    )
    return {
        "status": "error",
        "reason": reason,
        "message": message,
        "person_id": person_id,
        "resume_fingerprint": resume_fingerprint,
        "graph_status": "not_written",
        # A gate failure is one model draw: the history shows the same file
        # passing on the next attempt (8c38410, 2454273). Without this the
        # job cache replayed the failure to every "Retry upload" for an hour
        # and the person was told to pick another resume.
        "retryable": True,
        "reused_snapshot": reused_snapshot,
        "validation": validation,
        "diagnostics": {
            "retained_in_response": True,
            "resume_text": resume_text,
            "raw_extraction": raw_extraction,
            "parsed_extraction": _json_safe(extraction),
        },
        "raw": raw_extraction[:300],
        "tokens_used": int(extraction_usage["total_tokens"]),
        "estimated_cost_usd": float(extraction_usage["estimated_cost_usd"]),
        "ai_usage": _resume_ai_usage(extraction_usage),
    }


def _section_record_counts(extraction: Any) -> str:
    """How many records each section holds, with none of what they say."""
    if not isinstance(extraction, dict):
        return "unparsed"
    return ",".join(
        f"{section}={len(extraction.get(section) or [])}"
        for section in SECTION_ALLOWED_KEYS
    )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return {"nonfinite_number": "NaN"}
        return {"nonfinite_number": "Infinity" if value > 0 else "-Infinity"}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return {"unsupported_type": type(value).__name__, "representation": str(value)}


def _canonicalization_usage(results: Any) -> dict[str, Any]:
    usage = getattr(results, "ai_usage", None)
    if isinstance(usage, dict):
        return usage
    return _empty_canonicalization_usage(
        reason="canonicalize_batch did not expose provider usage metadata"
    )


def _empty_canonicalization_usage(*, reason: str = "no provider calls") -> dict[str, Any]:
    return {
        "included": False,
        "reason": reason,
        "calls": 0,
        "providers": [],
        "models": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "usage_estimated": False,
        "outcomes": {},
        "responses": [],
    }

def _canonical_id(prefix: str, name: str) -> str:
    normalized = str(name).strip().casefold().replace(" ", "-").replace(",", "").replace(".", "")
    if len(normalized) <= 60:
        return f"{prefix}:{normalized}"
    digest = hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{normalized[:47]}-{digest}"


def _stable_id(prefix: str, *parts: Any) -> str:
    payload = json.dumps(parts, default=str, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _normalize_skill_name(skill_name: str) -> str:
    """Fold a written skill to the form that decides node identity.

    Deliberately conservative: case and whitespace only. Stripping qualifiers
    such as "(basic)" or "(BDD)" would merge terms the candidate chose to
    distinguish, and the cost of two near-identical nodes is far lower than the
    cost of silently collapsing two different skills - the mistake that put
    MySQL and MS SQL Server inside SQL and lost both.
    """
    return " ".join(str(skill_name or "").split()).casefold()


def _skill_node_id(skill_name: str) -> str:
    """The graph identity of a skill: what it is called, not where it maps.

    Two people who write "Selenium WebDriver" share one node, so the corpus can
    later show which terms are common enough to promote into the taxonomy. A
    skill the taxonomy has never heard of still gets an identity here.
    """
    return _stable_id("skill", _normalize_skill_name(skill_name))


# The label that tells a position from the projects delivered inside it, and
# its default. Defined once, in the module every reader of work history
# shares, so the graph write and the readers cannot disagree about it.
_work_entry_kind = work_history.entry_kind


def _log_phase(phase: str, started: float, **detail: Any) -> None:
    """One line per phase. There was no way to tell, from the log of a four-
    minute ingest, which of its five stages the minutes went to."""
    extra = " ".join(f"{key}={value}" for key, value in detail.items())
    logger.info(
        "resume_ingest_phase phase=%s ms=%d %s",
        phase, int((time.perf_counter() - started) * 1000), extra,
    )


def _resume_identity_name(extraction: Any) -> str | None:
    """The full name the resume gives for its own subject, if it gave one."""
    records = extraction.get("identity") if isinstance(extraction, dict) else None
    if not isinstance(records, list):
        return None
    for record in records:
        if isinstance(record, dict):
            name = _meaningful_text(record.get("name_raw"))
            if name:
                # Headers are often set in capitals; the profile card is not.
                return (name.title() if name.isupper() else name)[:200]
    return None


def _meaningful_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"unknown", "n/a", "na", "none", "not specified"}:
        return None
    return text


def _source_entity_id(prefix: str, *, raw: Any) -> str | None:
    """Build identity from the source-backed raw name, never AI canonical metadata."""

    raw_name = _meaningful_text(raw)
    if raw_name:
        return _canonical_id(prefix, raw_name)
    return None


_CONTRACT_SECTION_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    # Who the resume is about. Without it every surface fell back to the
    # account name - the login - and greeted a person by someone else's name.
    "identity": {
        "name_raw": {"kind": "string"},
        "source_evidence": {"kind": "source_evidence"},
    },
    "work_history": {
        "title_raw": {"kind": "string"},
        "title_canonical": {"kind": "string"},
        "title_confidence": {"kind": "confidence"},
        "employer_raw": {"kind": "string"},
        "employer_canonical": {"kind": "string"},
        "employer_confidence": {"kind": "confidence"},
        "start_date": {"kind": "date"},
        "end_date": {"kind": "date", "allow_present": True},
        "is_current": {"kind": "boolean"},
        "employment_type": {
            "kind": "enum",
            "values": {"full_time", "part_time", "contract", "freelance"},
        },
        "entry_kind": {"kind": "enum", "values": WORK_ENTRY_KINDS},
        "location_raw": {"kind": "string"},
        "description": {"kind": "string"},
        "source_evidence": {"kind": "source_evidence"},
    },
    "education": {
        "institution_raw": {"kind": "string"},
        "institution_canonical": {"kind": "string"},
        "degree_type": {
            "kind": "enum",
            "values": {"bachelor", "master", "phd", "diploma", "certificate", "other"},
        },
        "field": {"kind": "string"},
        "start_year": {"kind": "integer", "nullable": True},
        "end_year": {"kind": "integer", "nullable": True},
        "gpa": {"kind": "number", "nullable": True},
        "honors": {"kind": "string", "nullable": True},
        "source_evidence": {"kind": "source_evidence"},
    },
    "skills": {
        "skill_raw": {"kind": "string"},
        "canonical_confidence": {"kind": "confidence"},
        "proficiency_inferred": {"kind": "confidence"},
        "proficiency_confidence": {"kind": "confidence"},
        "years_mentioned": {"kind": "non_negative_number", "nullable": True},
        "context_snippets": {"kind": "string_list"},
        "source_evidence": {"kind": "source_evidence"},
    },
    "achievements": {
        "description": {"kind": "string"},
        "metric_type": {
            "kind": "enum",
            "values": {"percentage", "absolute", "ratio", "time", "qualitative"},
        },
        "metric_value": {"kind": "number", "nullable": True},
        "metric_unit": {"kind": "string", "nullable": True},
        "context": {"kind": "string"},
        "in_role_sequence": {"kind": "positive_integer"},
        "source_evidence": {"kind": "source_evidence"},
    },
    "certifications": {
        "name": {"kind": "string"},
        "issuer": {"kind": "string"},
        "year": {"kind": "integer", "nullable": True},
        "source_evidence": {"kind": "source_evidence"},
    },
    "additional_evidence": {
        "category": {
            "kind": "enum",
            "values": {
                "project", "publication", "award", "volunteering", "language",
                "interest", "portfolio", "contact", "summary", "methodology",
                "other",
            },
        },
        "text": {"kind": "string"},
        "details": {"kind": "object"},
        "source_evidence": {"kind": "source_evidence"},
    },
}

# Sections a v2 answer may leave out entirely. A resume with no header names
# nobody; an answer written before the section existed is still a valid read.
_OPTIONAL_SECTIONS = frozenset({"identity"})

_REQUIRED_V2_FIELDS = {
    "identity": {"name_raw", "source_evidence"},
    "work_history": {"title_raw", "source_evidence"},
    "education": {"institution_raw", "source_evidence"},
    "skills": {"skill_raw", "source_evidence"},
    "achievements": {"description", "source_evidence"},
    "certifications": {"name", "source_evidence"},
    "additional_evidence": {"category", "text", "details", "source_evidence"},
}


# A distinct sentinel: None is a value worth preserving in its own right, so it
# cannot double as "remove this".
_DROP = object()


def _strip_ungrounded_details(details: Any, resume_text: str) -> Any:
    """Remove gloss values from additional_evidence.details.

    The model annotates preserved facts with explanations the resume never
    contains - "STLC" gains {"full_name": "Software Testing Life Cycle"}, a
    phone number gains {"type": "phone"}. Rejecting the whole resume over an
    unsolicited annotation is wrong, and so is storing an ungrounded value.
    Dropping it satisfies both: the fact, its text and its verified evidence all
    survive, and nothing enters the graph that the resume does not support.
    """
    if isinstance(details, dict):
        kept = {}
        for key, value in details.items():
            cleaned = _strip_ungrounded_details(value, resume_text)
            if cleaned is not _DROP:
                kept[key] = cleaned
        return kept
    if isinstance(details, list):
        return [
            item
            for item in (
                _strip_ungrounded_details(entry, resume_text) for entry in details
            )
            if item is not _DROP
        ]
    # An absent or explicitly empty value asserts nothing, so there is nothing
    # to ground and nothing to fabricate. The pipeline deliberately preserves
    # these rather than silently dropping them, so only a non-empty value is
    # ever a candidate for removal.
    if details is None or isinstance(details, bool) or str(details).strip() == "":
        return details
    return details if value_grounded_in_source(details, resume_text) else _DROP


def _drop_unverifiable_evidence(item: dict[str, Any], resume_text: str) -> bool:
    """Remove source_evidence quotes the resume does not actually contain.

    The model occasionally alters a quote while copying it - the resume says
    "maintaining a defect resolution SLA above 90%", the quote says
    "maintained". Nothing in that record can then be verified, and the whole
    resume was rejected over one mis-transcribed line. Dropping the bad quote,
    and the record only if no quote survives, is strictly conservative: nothing
    unverified is stored, and the completeness gate still rejects the upload if
    too much of the resume goes missing this way.

    Returns True when the record still has verifiable evidence.
    """
    quotes = item.get("source_evidence")
    if not isinstance(quotes, list):
        return True
    verified = [
        quote
        for quote in quotes
        if isinstance(quote, str) and quote_found_in_source(resume_text, quote)
    ]
    if not verified:
        return False
    item["source_evidence"] = verified
    return True


_ADDITIONAL_EVIDENCE_CATEGORY_ALIASES = {
    "career_interest": "interest",
    "career_interests": "interest",
    "executive_summary": "summary",
    "professional_summary": "summary",
}

_NAMED_RESUME_SECTION_CATEGORIES = {
    "career interests": "interest",
    "career interest": "interest",
    "executive summary": "summary",
    "interests": "interest",
    "professional profile": "summary",
    "professional summary": "summary",
    "profile": "summary",
    "summary": "summary",
}

# These are boundaries, not extraction targets. A recovered summary must stop
# before EXPERIENCE, and recovered interests must stop before EDUCATION, even
# when the model failed to represent either heading as a record. Exact heading
# matches keep ordinary prose from being mistaken for document structure.
_RESUME_SECTION_BOUNDARIES = RESUME_STRUCTURAL_HEADINGS


def _resume_section_heading(value: Any) -> str:
    """Normalize one whole line for exact section-heading comparison."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.strip().removesuffix(":").split()).casefold()


def _named_resume_section_blocks(
    resume_text: str,
) -> tuple[list[tuple[str, str]], set[str]]:
    """Return source-verbatim blocks for summary and interest headings.

    This is deliberately a tiny line parser rather than a fuzzy classifier.
    Only an entire line matching a known heading opens or closes a section, so
    a sentence containing the word "summary" cannot manufacture a field.
    """
    blocks: list[tuple[str, str]] = []
    seen_headings: set[str] = set()
    active_category = ""
    active_lines: list[str] = []

    def finish_active() -> None:
        nonlocal active_category, active_lines
        text = "\n".join(active_lines).strip()
        if active_category and text:
            blocks.append((active_category, text))
        active_category = ""
        active_lines = []

    for raw_line in str(resume_text or "").splitlines():
        heading = _resume_section_heading(raw_line)
        if heading in _RESUME_SECTION_BOUNDARIES:
            finish_active()
            seen_headings.add(heading)
            active_category = _NAMED_RESUME_SECTION_CATEGORIES.get(
                heading,
                "",
            )
            continue
        if active_category and raw_line.strip():
            active_lines.append(raw_line.strip())
    finish_active()
    return blocks, seen_headings


def _recover_named_resume_sections(
    extraction: dict[str, Any],
    resume_text: str,
) -> dict[str, Any]:
    """Recover explicit summary/interests blocks the model left unstructured.

    The provenance gate measures whether claims are grounded, but a paragraph
    can appear "covered" because its words recur in roles and skills. That let
    a model omit the actual SUMMARY field while still passing the upload. When
    the source has an unambiguous standalone heading, copy its block verbatim
    into the contract's designated catch-all category.
    """
    if not isinstance(extraction, dict) or not resume_text:
        return extraction
    blocks, source_headings = _named_resume_section_blocks(resume_text)
    if not blocks and not source_headings:
        return extraction

    records = extraction.get("additional_evidence")
    evidence = list(records) if isinstance(records, list) else []
    repaired: list[Any] = []
    for record in evidence:
        if not isinstance(record, dict):
            repaired.append(record)
            continue
        heading = _resume_section_heading(record.get("text"))
        category = str(record.get("category") or "other").strip().casefold()
        # A bare source heading is navigation, not candidate evidence. Keep the
        # substantive block below and stop showing headings such as "Skills"
        # in Additional Resume Details as though they were facts.
        if category == "other" and heading in source_headings:
            continue
        repaired.append(record)

    for category, text in blocks:
        normalized_text = " ".join(text.split()).casefold()
        without_partial_category: list[Any] = []
        for record in repaired:
            if not isinstance(record, dict):
                without_partial_category.append(record)
                continue
            record_category = str(
                record.get("category") or ""
            ).strip().casefold()
            existing_text = " ".join(
                str(record.get("text") or "").split()
            ).casefold()
            # A summary is a single document field, so replace a partial model
            # copy with the complete source block. Interests may legitimately
            # appear as several independent records; keep those and add the
            # explicit CAREER INTERESTS block without losing information.
            if record_category == category and category == "summary":
                continue
            if existing_text == normalized_text:
                continue
            without_partial_category.append(record)
        repaired = without_partial_category
        repaired.append({
            "category": category,
            "text": text,
            # The deterministic record asserts only what was copied from the
            # block. Model details from a partial record can contain unrelated
            # claims and must not inherit the new block's evidence.
            "details": {},
            "source_evidence": [text],
        })

    return {**extraction, "additional_evidence": repaired}


def _normalize_extraction(extraction: Any, resume_text: str = "") -> Any:
    """Make a well-meant extraction contract-clean without discarding substance.

    Two classes of rejection said nothing about the resume and everything about
    a mismatch between the prompt and the schema:

    * `additional_evidence` is the designated catch-all, and the prompt tells
      the model to preserve things the enum never listed — portfolio links are
      named explicitly in it. Rejecting a whole resume because the catch-all
      bucket used an unanticipated label defeats the bucket's purpose. The
      field is provenance-exempt (`_DERIVED_FIELDS`), so an unrecognised label
      becomes `other`; text, details and source_evidence are untouched.
    * An optional field set to an explicit `null` failed a type check, while
      omitting the very same field passed. `"issuer": null` and no issuer key
      mean the same thing, so null on an optional field is dropped.

    Required fields and source_evidence are never touched: a resume missing
    real provenance must still be rejected.
    """
    if not isinstance(extraction, dict):
        return extraction

    normalized = dict(extraction)
    category_values = _CONTRACT_SECTION_FIELDS["additional_evidence"]["category"]["values"]
    dropped_roles: set[int] = set()

    for section, field_schema in _CONTRACT_SECTION_FIELDS.items():
        items = normalized.get(section)
        if not isinstance(items, list):
            continue
        required = _REQUIRED_V2_FIELDS.get(section, set())
        rebuilt = []
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                rebuilt.append(item)
                continue
            clean = dict(item)
            if section == "additional_evidence":
                if isinstance(clean.get("category"), str):
                    category = clean["category"].strip().casefold()
                    category_key = category.replace("-", "_").replace(" ", "_")
                    clean["category"] = _ADDITIONAL_EVIDENCE_CATEGORY_ALIASES.get(
                        category_key,
                        category,
                    )
                    if clean["category"] not in category_values:
                        clean["category"] = "other"
                if resume_text and isinstance(clean.get("details"), dict):
                    stripped = _strip_ungrounded_details(
                        clean["details"], resume_text
                    )
                    clean["details"] = {} if stripped is _DROP else stripped
            # "Not specified" is the model saying a field is absent, not a
            # fact about the candidate. It reads as a claim to the provenance
            # gate, which then cannot find that string anywhere in the resume
            # and rejects the whole record - so an unnamed employer sank eight
            # roles that were otherwise verified perfectly well. _meaningful_text
            # already encodes this judgement elsewhere in the pipeline; the
            # extraction is where it has to be applied.
            for key, value in list(clean.items()):
                if key in required or key == "source_evidence":
                    continue
                if isinstance(value, str) and _meaningful_text(value) is None:
                    if value.strip():
                        del clean[key]
            for key, value in list(clean.items()):
                if value is not None or key in required:
                    continue
                spec = field_schema.get(key)
                if spec is not None and not spec.get("nullable", False):
                    del clean[key]
            if resume_text and not _drop_unverifiable_evidence(clean, resume_text):
                if section == "work_history":
                    dropped_roles.add(position)
                continue
            rebuilt.append(clean)
        normalized[section] = rebuilt

    if dropped_roles:
        normalized["achievements"] = _repoint_achievements(
            normalized.get("achievements"),
            _surviving_sequences(len(extraction["work_history"]), dropped_roles),
        )
    return normalized


def validate_extraction_contract(
    extraction: Any,
    *,
    allow_legacy_import: bool = False,
) -> dict[str, Any]:
    """Validate nested extraction values, requiring v2 unless legacy is explicit."""

    errors: list[dict[str, Any]] = []
    unknown_fields: list[dict[str, str]] = []
    if not isinstance(extraction, dict):
        _contract_error(
            errors,
            path="$",
            code="invalid_type",
            expected="object",
            value=extraction,
        )
        return _contract_validation_result(errors, unknown_fields, "unknown")

    contract_version = extraction.get("contract_version")
    if contract_version is None:
        if not allow_legacy_import:
            _contract_error(
                errors,
                path="$.contract_version",
                code="missing_field",
                expected=RUNTIME_EXTRACTION_CONTRACT,
                value=None,
            )
    else:
        if not isinstance(contract_version, str):
            _contract_error(
                errors,
                path="$.contract_version",
                code="invalid_type",
                expected="string",
                value=contract_version,
            )
        elif contract_version != RUNTIME_EXTRACTION_CONTRACT:
            _contract_error(
                errors,
                path="$.contract_version",
                code="unsupported_value",
                expected=RUNTIME_EXTRACTION_CONTRACT,
                value=contract_version,
            )

    known_root_fields = {"contract_version", *_CONTRACT_SECTION_FIELDS}
    for key in extraction:
        if key not in known_root_fields:
            unknown_fields.append({
                "path": f"$.{key}",
                "field": str(key),
                "value_type": _value_type(extraction[key]),
            })

    is_current_contract = contract_version == RUNTIME_EXTRACTION_CONTRACT
    for section, field_schema in _CONTRACT_SECTION_FIELDS.items():
        if section not in extraction:
            if is_current_contract and section not in _OPTIONAL_SECTIONS:
                _contract_error(
                    errors,
                    path=f"$.{section}",
                    code="missing_field",
                    expected="array",
                    value=None,
                )
            continue

        items = extraction[section]
        if not isinstance(items, list):
            _contract_error(
                errors,
                path=f"$.{section}",
                code="invalid_type",
                expected="array",
                value=items,
            )
            continue

        for index, item in enumerate(items):
            item_path = f"$.{section}[{index}]"
            if not isinstance(item, dict):
                _contract_error(
                    errors,
                    path=item_path,
                    code="invalid_type",
                    expected="object",
                    value=item,
                )
                continue
            if is_current_contract:
                required_fields = _REQUIRED_V2_FIELDS[section]
                for missing_field in sorted(required_fields - set(item)):
                    expected = (
                        "non-empty array of strings"
                        if missing_field == "source_evidence"
                        else field_schema[missing_field]["kind"]
                    )
                    _contract_error(
                        errors,
                        path=f"{item_path}.{missing_field}",
                        code="missing_field",
                        expected=expected,
                        value=None,
                    )
            for field, value in item.items():
                field_path = f"{item_path}.{field}"
                spec = field_schema.get(field)
                if spec is None:
                    unknown_fields.append({
                        "path": field_path,
                        "field": str(field),
                        "value_type": _value_type(value),
                    })
                    continue
                _validate_contract_value(errors, field_path, value, spec)

    _validate_json_values(extraction, "$", errors)
    return _contract_validation_result(
        errors,
        unknown_fields,
        (
            contract_version
            if isinstance(contract_version, str)
            else ("legacy" if allow_legacy_import else "missing")
        ),
    )


def _validate_contract_value(
    errors: list[dict[str, Any]],
    path: str,
    value: Any,
    spec: dict[str, Any],
) -> None:
    if value is None and spec.get("nullable"):
        return

    kind = spec["kind"]
    if kind == "string":
        valid = isinstance(value, str)
        expected = "string"
    elif kind == "boolean":
        valid = type(value) is bool
        expected = "boolean"
    elif kind == "integer":
        valid = type(value) is int
        expected = "integer"
    elif kind == "positive_integer":
        valid = type(value) is int and value >= 1
        expected = "integer >= 1"
    elif kind in {"number", "non_negative_number", "confidence"}:
        valid = _is_finite_number(value)
        expected = "finite number"
        if valid and kind == "non_negative_number":
            valid = value >= 0
            expected = "finite number >= 0"
        elif valid and kind == "confidence":
            valid = 0 <= value <= 1
            expected = "finite number from 0 to 1"
    elif kind == "enum":
        valid = isinstance(value, str) and value in spec["values"]
        expected = "one of: " + ", ".join(sorted(spec["values"]))
    elif kind == "object":
        valid = isinstance(value, dict)
        expected = "object"
    elif kind in {"string_list", "source_evidence"}:
        valid = (
            isinstance(value, list)
            and all(isinstance(item, str) for item in value)
            and (kind != "source_evidence" or bool(value))
            and (kind != "source_evidence" or all(item.strip() for item in value))
        )
        expected = (
            "array of strings"
            if kind == "string_list"
            else "non-empty array of non-empty strings"
        )
    elif kind == "date":
        valid = _is_contract_date(value, allow_present=bool(spec.get("allow_present")))
        expected = "YYYY, YYYY-MM, or present"
    else:
        valid = False
        expected = str(kind)

    if not valid:
        _contract_error(
            errors,
            path=path,
            code=(
                "invalid_value"
                if _contract_base_type_valid(kind, value)
                else "invalid_type"
            ),
            expected=expected,
            value=value,
        )


def _contract_base_type_valid(kind: str, value: Any) -> bool:
    if kind in {"string", "enum", "date"}:
        return isinstance(value, str)
    if kind == "boolean":
        return type(value) is bool
    if kind in {"integer", "positive_integer"}:
        return type(value) is int
    if kind in {"number", "non_negative_number", "confidence"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "object":
        return isinstance(value, dict)
    if kind in {"string_list", "source_evidence"}:
        return isinstance(value, list)
    return False


def _is_contract_date(value: Any, *, allow_present: bool) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if allow_present and text.casefold() in {"present", "current", "now"}:
        return True
    if len(text) == 4 and text.isdigit():
        return True
    if len(text) == 7 and text[4] == "-" and text[:4].isdigit() and text[5:].isdigit():
        return 1 <= int(text[5:]) <= 12
    return False


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_json_values(
    value: Any,
    path: str,
    errors: list[dict[str, Any]],
) -> None:
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _contract_error(
                errors,
                path=path,
                code="nonfinite_number",
                expected="finite JSON number",
                value=value,
            )
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json_values(item, f"{path}[{index}]", errors)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _contract_error(
                    errors,
                    path=path,
                    code="invalid_object_key",
                    expected="string key",
                    value=key,
                )
            _validate_json_values(item, f"{path}.{key}", errors)
        return
    _contract_error(
        errors,
        path=path,
        code="invalid_json_type",
        expected="JSON-compatible value",
        value=value,
    )


def _contract_error(
    errors: list[dict[str, Any]],
    *,
    path: str,
    code: str,
    expected: str,
    value: Any,
) -> None:
    error = {
        "path": path,
        "code": code,
        "expected": expected,
        "actual_type": _value_type(value),
    }
    if error not in errors:
        errors.append(error)


def _contract_validation_result(
    errors: list[dict[str, Any]],
    unknown_fields: list[dict[str, str]],
    contract_version: str,
) -> dict[str, Any]:
    return {
        "gate": "resume_extraction_contract",
        "version": 1,
        "contract_version": contract_version,
        "mode": "legacy_import" if contract_version == "legacy" else "enforced",
        "supported_contract": RUNTIME_EXTRACTION_CONTRACT,
        "status": "passed" if not errors else "failed",
        "passed": not errors,
        "error_count": len(errors),
        "errors": errors,
        "unknown_field_count": len(unknown_fields),
        "unknown_fields": unknown_fields,
    }


def _value_type(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


# ── Contract repair ──────────────────────────────────────────────────────────
#
# The contract refused the whole resume for any value in the wrong shape: an
# "internship" employment_type, an empty end_date, "2023-06-01", "Jun 2023",
# an "associate" degree, a GPA written "3.8/4.0", 2017.0 for a year, a missing
# certifications list. Every one of those is an optional field or a single
# record, and a probe of twenty such answers saw nineteen rejected uploads
# whose every other record was sound. The person was told the upload failed.
#
# Repair works at the level the error is at. A value with one unambiguous
# reading is rewritten into the contract's form, which the provenance gate
# then checks like any other; any other bad optional value is dropped; a
# record without a required field is dropped; a section that is not a list
# becomes one. The document is still refused for what only it can answer for:
# its root and its contract_version. The original errors are kept beside the
# repairs, so the diagnostics still show what the model returned.

_CONTRACT_REPAIR_PASSES = 2

_PRESENT_MARKERS = frozenset({
    "present", "current", "currently", "now", "ongoing", "today",
    "till date", "to date", "till now", "until now", "to present",
    "till present", "current role",
})

_MONTH_NUMBERS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"), ("feb", "february"), ("mar", "march"),
            ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
            ("aug", "august"), ("sep", "sept", "september"),
            ("oct", "october"), ("nov", "november"), ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}

# Enum spellings a model writes for a value the contract names differently.
# A value with no meaning in the enum ("internship" as an employment type) is
# dropped, never mapped onto a meaning it does not have; degree_type alone has
# a catch-all, "other", as additional_evidence.category does.
_CONTRACT_ENUM_SYNONYMS: dict[tuple[str, str], dict[str, str]] = {
    ("work_history", "employment_type"): {
        "fulltime": "full_time", "permanent": "full_time", "regular": "full_time",
        "parttime": "part_time",
        "contractor": "contract", "contractual": "contract", "consultant": "contract",
        "consulting": "contract", "contract_to_hire": "contract",
        "freelancer": "freelance", "self_employed": "freelance",
        "selfemployed": "freelance", "independent": "freelance",
        "independent_contractor": "freelance",
    },
    ("work_history", "entry_kind"): {
        "job": "employment", "position": "employment", "role": "employment",
        "work": "employment", "work_experience": "employment",
        "experience": "employment", "full_time": "employment",
        "client": "engagement", "client_engagement": "engagement",
        "consulting": "engagement", "assignment": "engagement",
        "personal_project": "project", "side_project": "project",
        "academic_project": "project", "projects": "project",
    },
    ("education", "degree_type"): {
        **dict.fromkeys(
            ("bachelors", "undergraduate", "btech", "be", "beng", "bsc", "bs", "ba",
             "bcom", "bba", "bca", "barch", "bpharm", "llb", "mbbs", "ab"),
            "bachelor",
        ),
        **dict.fromkeys(
            ("masters", "postgraduate", "mtech", "me", "meng", "msc", "ms", "ma",
             "mcom", "mba", "mca", "mphil", "llm"),
            "master",
        ),
        **dict.fromkeys(
            ("doctorate", "doctoral", "dphil", "ph_d", "doctor_of_philosophy"),
            "phd",
        ),
        **dict.fromkeys(
            ("pgdm", "pg_diploma", "postgraduate_diploma", "post_graduate_diploma",
             "advanced_diploma", "polytechnic"),
            "diploma",
        ),
        "certification": "certificate",
        "cert": "certificate",
    },
    ("achievements", "metric_type"): {
        **dict.fromkeys(("percent", "pct", "percentage_points"), "percentage"),
        **dict.fromkeys(
            ("currency", "money", "monetary", "revenue", "cost", "savings", "count",
             "number", "numeric", "amount", "quantity", "absolute_value", "value",
             "volume"),
            "absolute",
        ),
        **dict.fromkeys(
            ("duration", "days", "hours", "weeks", "months", "years", "minutes",
             "seconds", "time_saved", "time_reduction"),
            "time",
        ),
        **dict.fromkeys(("multiplier", "multiple", "times", "fold", "x"), "ratio"),
    },
}
_CONTRACT_ENUM_FALLBACKS = {("education", "degree_type"): "other"}
# Prose fields, where a list of strings is the same text written as bullets.
_FREE_TEXT_FIELDS = frozenset({"context", "description", "text"})


def _repair_extraction_contract(
    extraction: dict[str, Any],
    validation: dict[str, Any],
    resume_text: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The extraction repaired to pass the contract, or both returned unchanged."""
    repaired: dict[str, Any] = extraction
    current = validation
    repairs: list[dict[str, str]] = []
    for _ in range(_CONTRACT_REPAIR_PASSES):
        attempt = _repair_contract_errors(repaired, current.get("errors") or [], resume_text)
        if attempt is None:
            return extraction, validation
        repaired, made = attempt
        repairs.extend(made)
        current = validate_extraction_contract(repaired, allow_legacy_import=False)
        if current["passed"]:
            actions: dict[str, int] = {}
            for repair in repairs:
                actions[repair["action"]] = actions.get(repair["action"], 0) + 1
            logger.warning(
                "resume_contract_repaired actions=%s paths=%s",
                ",".join(f"{action}:{count}" for action, count in sorted(actions.items())),
                ",".join(repair["path"] for repair in repairs[:12]),
            )
            return repaired, {
                **current,
                "repairs": repairs,
                "repaired_errors": validation.get("errors") or [],
            }
    return extraction, validation


def _contract_error_location(path: str) -> tuple[str, int | None, str | None] | None:
    """("work_history", 2, "start_date") from "$.work_history[2].start_date".

    None for a path outside the sections (the root, contract_version): those
    are the document's, not a record's, to answer for.
    """
    if not path.startswith("$."):
        return None
    section, bracket, rest = path[2:].partition("[")
    if section not in _CONTRACT_SECTION_FIELDS:
        return None
    if not bracket:
        return section, None, None
    index, closed, tail = rest.partition("]")
    if not closed or not index.isdigit():
        return None
    if not tail:
        return section, int(index), None
    if not tail.startswith("."):
        return None
    field = tail[1:].partition(".")[0].partition("[")[0]
    return (section, int(index), field) if field else None


def _repair_contract_errors(
    extraction: dict[str, Any],
    errors: list[dict[str, Any]],
    resume_text: str,
) -> tuple[dict[str, Any], list[dict[str, str]]] | None:
    sections_to_reset: set[str] = set()
    records_to_drop: dict[str, set[int]] = {}
    fields_to_fix: dict[tuple[str, int], set[str]] = {}
    for error in errors:
        location = _contract_error_location(str(error.get("path", "")))
        if location is None:
            return None
        section, index, field = location
        if index is None:
            sections_to_reset.add(section)
        elif field is None:
            records_to_drop.setdefault(section, set()).add(index)
        else:
            fields_to_fix.setdefault((section, index), set()).add(field)

    repaired = dict(extraction)
    repairs: list[dict[str, str]] = []
    for section in sorted(sections_to_reset):
        value = repaired.get(section)
        repaired[section] = [value] if isinstance(value, dict) else []
        repairs.append({
            "path": f"$.{section}",
            "action": "wrapped_record" if isinstance(value, dict) else "emptied_section",
        })

    copies: dict[str, list[Any]] = {}
    for (section, index), fields in sorted(fields_to_fix.items()):
        items = repaired.get(section)
        if section in sections_to_reset or not isinstance(items, list) or index >= len(items):
            continue
        if not isinstance(items[index], dict):
            records_to_drop.setdefault(section, set()).add(index)
            continue
        record = dict(items[index])
        for field in sorted(fields):
            action = _repair_contract_field(section, record, field, resume_text)
            repairs.append({"path": f"$.{section}[{index}].{field}", "action": action})
            if action == "dropped_record":
                records_to_drop.setdefault(section, set()).add(index)
                break
        else:
            copies.setdefault(section, list(items))[index] = record
    repaired.update(copies)

    for section, positions in sorted(records_to_drop.items()):
        if section in sections_to_reset:
            continue
        for index in sorted(positions):
            path = f"$.{section}[{index}]"
            if not any(repair["path"].startswith(path + ".") for repair in repairs):
                repairs.append({"path": path, "action": "dropped_record"})
        repaired = _without_records(repaired, section, positions)
    return repaired, repairs


def _repair_contract_field(
    section: str,
    record: dict[str, Any],
    field: str,
    resume_text: str,
) -> str:
    """Rewrite, drop, or give up on one field; return what was done."""
    spec = _CONTRACT_SECTION_FIELDS[section].get(field)
    if spec is None:
        # Not a contract field, so its only possible error is a non-finite
        # number somewhere inside it. It is preserved as evidence either way.
        record[field] = _finite_only(record.get(field))
        return "coerced"
    coerced = _coerce_contract_value(section, field, record.get(field), spec)
    if field == "source_evidence" and coerced is not _DROP:
        coerced = [quote for quote in coerced if quote_found_in_source(resume_text, quote)]
        coerced = coerced or _DROP
    if coerced is not _DROP and _contract_value_valid(coerced, spec):
        record[field] = coerced
        return "coerced"
    if field in _REQUIRED_V2_FIELDS[section]:
        fallback = _required_field_fallback(section, field, record)
        if fallback is _DROP:
            return "dropped_record"
        record[field] = fallback
        return "coerced"
    record.pop(field, None)
    return "dropped_field"


def _required_field_fallback(section: str, field: str, record: dict[str, Any]) -> Any:
    """A required additional_evidence field that can be stated without inventing."""
    if section != "additional_evidence":
        return _DROP
    if field == "details":
        return {}
    if field == "category":
        return "other"
    if field == "text":
        quotes = record.get("source_evidence")
        if isinstance(quotes, list) and quotes and isinstance(quotes[0], str):
            return quotes[0]
    return _DROP


def _contract_value_valid(value: Any, spec: dict[str, Any]) -> bool:
    errors: list[dict[str, Any]] = []
    _validate_contract_value(errors, "$", value, spec)
    _validate_json_values(value, "$", errors)
    return not errors


def _finite_only(value: Any) -> Any:
    """The value with every non-finite number replaced by null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite_only(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_only(item) for item in value]
    return value


def _coerce_contract_value(section: str, field: str, value: Any, spec: dict[str, Any]) -> Any:
    """The contract's form of a value, when the value has exactly one reading."""
    if value is None:
        return None if spec.get("nullable") else _DROP
    kind = spec["kind"]
    if kind == "date":
        return _coerce_contract_date(value, allow_present=bool(spec.get("allow_present")))
    if kind in {"integer", "positive_integer"}:
        return _coerce_contract_integer(value)
    if kind in {"number", "non_negative_number"}:
        return _coerce_contract_number(value)
    if kind == "confidence":
        number = _coerce_contract_number(value)
        # A confidence written as a whole percentage: 85 means 0.85. Anything
        # else above 1 has no single reading and is left to fail validation.
        if number is not _DROP and 1 < number <= 100 and float(number).is_integer():
            return number / 100
        return number
    if kind == "boolean":
        return _coerce_contract_boolean(value)
    if kind == "enum":
        return _coerce_contract_enum(section, field, value, spec["values"])
    if kind == "string":
        if isinstance(value, str):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            parts = [item.strip() for item in value if item.strip()]
            if len(parts) == 1:
                return parts[0]
            if parts and field in _FREE_TEXT_FIELDS:
                return "\n".join(parts)  # a description written as its bullets
        return _DROP
    if kind in {"string_list", "source_evidence"}:
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list):
            return _DROP
        items = [item for item in items if isinstance(item, str) and item.strip()]
        return items if items or kind == "string_list" else _DROP
    if kind == "object":
        return _finite_only(value) if isinstance(value, dict) else _DROP
    return _DROP


def _words(text: str) -> list[str]:
    """Lower-case alphanumeric words, split on everything else."""
    return "".join(ch if ch.isalnum() else " " for ch in text.casefold()).split()


def _mentions_present(words: list[str]) -> bool:
    """Does this date say the role is ongoing ("Present", "Till Date")?"""
    phrases = set(words) | {" ".join(pair) for pair in zip(words, words[1:])}
    return bool(phrases & _PRESENT_MARKERS)


def _calendar_year(word: str) -> int | None:
    if len(word) == 4 and word.isdigit() and 1900 <= int(word) <= 2100:
        return int(word)
    return None


def _coerce_contract_date(value: Any, *, allow_present: bool) -> Any:
    if isinstance(value, bool):
        return _DROP
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        year = _calendar_year(str(int(value)))
        return str(year) if year else _DROP
    if not isinstance(value, str):
        return _DROP
    words = _words(value)
    if _mentions_present(words):
        # "present", or a range ending in it: an end date is ongoing, and a
        # start date keeps the year it gives below.
        if allow_present:
            return "present"
        if " ".join(words) in _PRESENT_MARKERS:
            return _DROP
    years = [year for year in map(_calendar_year, words) if year]
    if len(years) != 1:
        return _DROP
    year = years[0]
    named = [_MONTH_NUMBERS[word] for word in words if word in _MONTH_NUMBERS]
    numeric = [
        int(word) for word in words
        if word.isdigit() and len(word) <= 2 and 1 <= int(word) <= 12
    ]
    if len(named) == 1:
        return f"{year}-{named[0]:02d}"
    if not named and len(numeric) == 1 and len(words) == 2:
        return f"{year}-{numeric[0]:02d}"  # 2023/06, 06-2023
    if not named and len(words) == 3 and _calendar_year(words[0]):
        # 2023-06-01: year first is unambiguous. 01/06/2023 is not (day or
        # month first?), and keeps only its year below.
        month = words[1]
        if month.isdigit() and 1 <= int(month) <= 12:
            return f"{year}-{int(month):02d}"
    return str(year)


def _coerce_contract_integer(value: Any) -> Any:
    if isinstance(value, bool):
        return _DROP
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else _DROP
    if not isinstance(value, str):
        return _DROP
    text = value.strip()
    if text.isdigit():
        return int(text)
    years = [year for year in map(_calendar_year, _words(text)) if year]
    return years[0] if len(years) == 1 else _DROP


def _plain_number(text: str) -> float | None:
    """A decimal written plainly: digits, one point, an optional minus sign."""
    body = text[1:] if text.startswith("-") else text
    if not body or body.count(".") > 1 or not all(ch.isdigit() or ch == "." for ch in body):
        return None
    if not any(ch.isdigit() for ch in body):
        return None
    return float(text)


def _coerce_contract_number(value: Any) -> Any:
    if isinstance(value, bool):
        return _DROP
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else _DROP
    if not isinstance(value, str):
        return _DROP
    text = value.strip().replace(",", "").removesuffix("%").removesuffix("+").strip()
    # "3.8/4.0": the figure, out of its scale.
    figure, slash, scale = text.partition("/")
    if slash and _plain_number(scale.strip()) is None:
        return _DROP
    number = _plain_number(figure.strip())
    return _DROP if number is None else number


def _coerce_contract_boolean(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        folded = value.strip().casefold()
        if folded in {"true", "yes", "y"}:
            return True
        if folded in {"false", "no", "n"}:
            return False
    return _DROP


def _coerce_contract_enum(section: str, field: str, value: Any, values: frozenset | set) -> Any:
    if not isinstance(value, str):
        return _DROP
    if value.strip() == "%":
        key = "percent"
    else:
        key = "_".join(_words(value.replace("'", "").replace(".", "")))
    if key in values:
        return key
    synonyms = _CONTRACT_ENUM_SYNONYMS.get((section, field), {})
    mapped = synonyms.get(key) or synonyms.get(key.replace("_", ""))
    if mapped:
        return mapped
    return _CONTRACT_ENUM_FALLBACKS.get((section, field), _DROP)


def _sanitized_reading(parsed: Any, resume_text: str) -> dict[str, Any]:
    """A re-reading's records, held to the same per-record contract as the first.

    The first reading's contract check already established the document's
    shape. A re-reading is asked for one section or a few lines, so the
    version tag and the sections it was not asked for are not its to supply;
    its records get the same normalisation and repair as the first reading's.
    A reading that still cannot pass contributes nothing.
    """
    if not isinstance(parsed, dict):
        return {}
    reading: dict[str, Any] = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        **{section: [] for section in _CONTRACT_SECTION_FIELDS},
        **{key: value for key, value in parsed.items() if key in _CONTRACT_SECTION_FIELDS},
    }
    reading = _normalize_extraction(reading, resume_text)
    validation = validate_extraction_contract(reading, allow_legacy_import=False)
    if not validation["passed"]:
        reading, validation = _repair_extraction_contract(reading, validation, resume_text)
    return reading if validation["passed"] else {}


def _collect_unmapped_extraction_fields(extraction: dict[str, Any]) -> list[dict[str, Any]]:
    known_keys = {
        "contract_version",
        "work_history",
        "education",
        "skills",
        "achievements",
        "certifications",
        "additional_evidence",
    }
    additional: list[dict[str, Any]] = []
    for item in extraction.get("additional_evidence", []):
        if not isinstance(item, dict):
            _add_additional_evidence(
                additional,
                category="other",
                reason="model_identified_miscellaneous_evidence",
                data=item,
                text=_evidence_text(item),
            )
            continue
        details = item.get("details")
        data = dict(details) if isinstance(details, dict) else {}
        if "details" in item:
            data["details"] = details
        additional_fields = {
            key: value
            for key, value in item.items()
            if key not in {"category", "text", "details"}
        }
        if additional_fields:
            data["additional_fields"] = additional_fields
        _add_additional_evidence(
            additional,
            category=str(item.get("category") or "other"),
            reason="model_identified_miscellaneous_evidence",
            data=data,
            text=str(item.get("text") or _evidence_text(item)),
        )
    for key, value in extraction.items():
        if key in known_keys:
            continue
        _add_additional_evidence(
            additional,
            category="unmapped_extraction",
            reason=f"field_not_in_canonical_model:{key}",
            data={key: value},
            text=_evidence_text(value),
        )
    additional.extend(_collect_nested_unmapped_extraction_fields(extraction))
    return additional


SECTION_ALLOWED_KEYS = {
    "identity": {"name_raw", "source_evidence"},
    "work_history": {
        "title_raw", "title_canonical", "title_confidence", "employer_raw",
        "employer_canonical", "employer_confidence", "start_date", "end_date",
        "is_current", "employment_type", "entry_kind", "location_raw",
        "description", "source_evidence",
    },
    "education": {
        "institution_raw", "institution_canonical", "degree_type", "field",
        "start_year", "end_year", "gpa", "honors", "source_evidence",
    },
    "skills": {
        "skill_raw", "canonical_confidence", "proficiency_inferred",
        "proficiency_confidence", "years_mentioned", "context_snippets",
        "source_evidence",
    },
    "achievements": {
        "description", "metric_type", "metric_value", "metric_unit",
        "context", "in_role_sequence", "source_evidence",
    },
    "certifications": {"name", "issuer", "year", "source_evidence"},
}


def _collect_nested_unmapped_extraction_fields(extraction: dict[str, Any]) -> list[dict[str, Any]]:
    additional: list[dict[str, Any]] = []
    for section, allowed_keys in SECTION_ALLOWED_KEYS.items():
        items = extraction.get(section, [])
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            for key, value in item.items():
                if key in allowed_keys:
                    continue
                _add_additional_evidence(
                    additional,
                    category=f"{section}_extra",
                    reason=f"field_not_in_canonical_model:{section}.{key}",
                    data={"index": index, key: value},
                    text=_evidence_text(value),
                )
    return additional


def _add_additional_evidence(
    additional: list[dict[str, Any]],
    *,
    category: str,
    reason: str,
    data: Any,
    text: str,
) -> None:
    additional.append({
        "category": category,
        "reason": reason,
        "data": data,
        "text": text if text else "",
    })


def _preserve_unlinked_achievements(
    additional: list[dict[str, Any]],
    achievements: list[dict[str, Any]],
    written_indexes: set[int],
) -> None:
    for index, achievement in enumerate(achievements, start=1):
        if index in written_indexes:
            continue
        _add_additional_evidence(
            additional,
            category="achievement",
            reason="achievement_without_written_role",
            data={"index": index, **achievement},
            text=achievement.get("description") or achievement.get("context") or "",
        )


def _evidence_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "; ".join(_evidence_text(v) for v in value)
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            if item in (None, "", [], {}):
                continue
            parts.append(f"{key}: {_evidence_text(item)}")
        return "; ".join(parts)
    return str(value)


def _evidence_hash(category: str, reason: str, text: str, data_json: str) -> str:
    raw = json.dumps(
        [category, reason, text, data_json],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_optional_date(raw: Any, *, present_as_none: bool = False) -> str | None:
    text = _meaningful_text(raw)
    if text is None:
        return None
    if text.casefold() in {"present", "current", "now"}:
        return None if present_as_none else None
    if len(text) == 4 and text.isdigit():
        return f"{text}-01-01"
    if len(text) == 7 and text[4] == "-" and text[:4].isdigit() and text[5:].isdigit():
        month = int(text[5:])
        return f"{text}-01" if 1 <= month <= 12 else None
    if (
        len(text) == 10
        and text[4] == "-"
        and text[7] == "-"
        and text[:4].isdigit()
        and text[5:7].isdigit()
        and text[8:].isdigit()
    ):
        month = int(text[5:7])
        day = int(text[8:])
        return text if 1 <= month <= 12 and 1 <= day <= 31 else None
    return None


def _infer_seniority(title: str) -> str:
    t = str(title or "").lower()
    if any(x in t for x in ("vp ", "vice president", "director", "head of", "chief", "cto", "ceo", "coo", "cpo")):
        return "exec"
    if any(x in t for x in ("principal", "staff", "distinguished", "fellow")):
        return "principal"
    if any(x in t for x in ("lead", "manager", "senior", "sr.", "sr ")):
        return "senior"
    if any(x in t for x in ("associate", "junior", "jr.", "jr ", "entry")):
        return "junior"
    return "mid"


def _infer_function(title: str) -> str:
    t = str(title or "").lower()
    if any(x in t for x in ("engineer", "developer", "sde", "backend", "frontend", "fullstack", "devops", "sre", "platform")):
        return "engineering"
    if any(x in t for x in ("product manager", " pm ", "product owner", "product lead", "product director")):
        return "product"
    if any(x in t for x in ("marketing", "growth", "demand gen", "gtm", "brand", "content", "seo")):
        return "marketing"
    if any(x in t for x in ("design", "ux", "ui ", "user experience", "user interface")):
        return "design"
    if any(x in t for x in ("data", "analytics", "analyst", "ml ", "ai ", "machine learning", "scientist")):
        return "data"
    if any(x in t for x in ("sales", "account", "business development", "revenue")):
        return "sales"
    if any(x in t for x in ("operations", "ops", "supply chain", "program manager")):
        return "operations"
    return "general"
