from __future__ import annotations

import contextvars
import functools
import hashlib
import json
import math
import re
from collections import Counter
from contextlib import contextmanager
from typing import Any


RUNTIME_EXTRACTION_CONTRACT = "resume_extraction.v2"
_MATERIAL_SECTIONS = (
    "identity",
    "work_history",
    "education",
    "skills",
    "achievements",
    "certifications",
    "additional_evidence",
)

_DERIVED_FIELDS = {
    "work_history": {
        # A bounded enum the model classifies rather than quotes: no resume
        # writes "full_time" literally, so requiring source provenance for it
        # rejected every resume. The contract already restricts the value set,
        # so nothing arbitrary can enter through it.
        "employment_type",
        # Same shape: whether an entry is a position, a client engagement or a
        # project is a label the model assigns over a bounded enum. Left off
        # this list it would be an unsupported claim on every work_history
        # record, and the whole record would be quarantined for it.
        "entry_kind",
        "title_canonical",
        "title_confidence",
        "employer_canonical",
        "employer_confidence",
    },
    "education": {"institution_canonical"},
    "skills": {
        "canonical_confidence",
        "proficiency_inferred",
        "proficiency_confidence",
    },
    "achievements": {
        "context",
        "metric_unit",
        "metric_type","in_role_sequence"},
    "certifications": set(),
    "additional_evidence": {"category"},
}

_FIELD_KINDS = {
    ("work_history", "start_date"): "date",
    ("work_history", "end_date"): "date",
    ("work_history", "is_current"): "current_status",
    ("work_history", "employment_type"): "canonical_phrase",
    ("education", "start_year"): "number",
    ("education", "end_year"): "number",
    ("education", "gpa"): "number",
    ("education", "degree_type"): "degree_type",
    ("skills", "years_mentioned"): "number",
    ("achievements", "metric_type"): "metric_type",
    ("achievements", "metric_value"): "number",
    ("achievements", "metric_unit"): "metric_unit",
    ("certifications", "year"): "number",
}

_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_NUMBER_RE = re.compile(
    r"(?<![\w.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?!\w|[.,]\d)"
)

# A resume writes "$600K" and "30M+"; an extraction writes 600000 and 30000000.
# Both name the same quantity, so a gate that reads only the bare digits sees
# 600 against 600000 and calls a faithfully copied figure unsupported. Longest
# suffixes first, so "Mn" is not read as "M" with a stray "n" after it.
_MAGNITUDE_SCALES: dict[str, float] = {
    "k": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "lakh": 1e5,
    "lakhs": 1e5,
    "lac": 1e5,
    "cr": 1e7,
    "crore": 1e7,
    "crores": 1e7,
}

# Longest suffixes first: "Mn" must not be read as "M" with a stray "n" left
# over, and the trailing guard keeps "Mar" and "billion" from being magnitudes.
# A space is allowed only before a suffix that cannot be an ordinary word's
# first letter: "2 lakh" and "3 cr" are money, while "Apr 2014 Bachelor" must
# never read its "B" as billions. Single letters therefore have to touch the
# digits.
_SUFFIXED_NUMBER_RE = re.compile(
    r"(?<![\w.])(?P<value>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:(?P<tight>crores|crore|lakhs|lakh|lac|mn|bn|cr|k|m|b)"
    r"|[ \u00a0](?P<spaced>crores|crore|lakhs|lakh|lac|mn|bn|cr))"
    r"(?![A-Za-z])",
    flags=re.IGNORECASE,
)


def _suffixed_numeric_readings(text: str) -> list[float]:
    """Values written with a magnitude suffix, read at their true size.

    `_NUMBER_RE` deliberately refuses a number glued to a letter, so "B2B" and
    "n8n" are not mistaken for quantities. That same rule hides "$600K" from the
    gate entirely, and the extraction writes it as 600000 - so a faithfully
    copied figure looked unsupported. Matched separately here, where the letters
    are known magnitudes rather than arbitrary text.
    """
    readings: list[float] = []
    for match in _SUFFIXED_NUMBER_RE.finditer(text):
        try:
            number = float(match.group("value").replace(",", ""))
        except (ValueError, IndexError):
            continue
        suffix = match.group("tight") or match.group("spaced") or ""
        scale = _MAGNITUDE_SCALES.get(suffix.casefold())
        if scale is None or not math.isfinite(number):
            continue
        readings.append(number * scale)
    return readings


def _numeric_readings(text: str) -> list[float]:
    """Every value a piece of text names, suffixed figures read at full size."""
    readings: list[float] = []
    for match in _NUMBER_RE.finditer(text):
        try:
            number = float(match.group(0).replace(",", ""))
        except ValueError:
            continue
        if math.isfinite(number):
            readings.append(number)
    readings.extend(_suffixed_numeric_readings(text))
    return readings

_CANONICAL_IDENTITY_FIELDS = {
    "work_history": (
        ("title_raw", "title_canonical", "title"),
        ("employer_raw", "employer_canonical", "organization"),
    ),
    "education": (
        ("institution_raw", "institution_canonical", "institution"),
    ),
}

# Activity words that name what a skill does rather than which skill it is.
# They are dropped when grounding a skill label, because a resume describes the
# activity in prose ("Wrote detailed test cases") while the skill is labelled
# with a noun ("Test Case Writing"). Nothing here can identify a skill on its
# own, so dropping them cannot let a fabricated skill through.
_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")

# Function words carry no claim. A paraphrase joins verified clauses with
# connectives the resume never needed ("... by 30% through integration of ..."),
# and a preposition must not be what rejects a resume.
_FUNCTION_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "as", "at",
    "by", "for", "from", "in", "into", "of", "off", "on", "onto", "out",
    "over", "per", "to", "up", "via", "with", "within", "without", "through",
    "throughout", "across", "about", "above", "after", "before", "during",
    "under", "between", "among", "while", "when", "where", "which", "that",
    "this", "these", "those", "it", "its", "their", "his", "her", "our",
    "your", "is", "are", "was", "were", "be", "been", "being", "has", "have",
    "had", "do", "does", "did", "will", "would", "can", "could", "should",
    "may", "might", "must", "not", "no", "all", "any", "each", "every",
    "some", "more", "most", "other", "such", "own", "same", "so", "very",
    "also", "using", "used", "use", "including", "include", "roughly",
    "approximately", "around", "nearly", "about",
})

_GENERIC_SKILL_TOKENS = frozenset({
    "testing", "test", "writing", "management", "managing", "design",
    "designing", "development", "developing", "integration", "integrating",
    "planning", "engineering", "analysis", "automation", "framework",
    "frameworks", "tools", "tooling", "practices", "skills", "based",
})

_IDENTITY_TOKEN_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "title": {
        "sr": ("senior",),
        "jr": ("junior",),
        "swe": ("software", "engineer"),
        "sde": ("software", "development", "engineer"),
        "eng": ("engineer",),
        "engr": ("engineer",),
        "dev": ("developer",),
        "mgr": ("manager",),
        "mgmt": ("management",),
        "vp": ("vice", "president"),
        "svp": ("senior", "vice", "president"),
        "evp": ("executive", "vice", "president"),
        "cto": ("chief", "technology", "officer"),
        "cio": ("chief", "information", "officer"),
        "cpo": ("chief", "product", "officer"),
        "ceo": ("chief", "executive", "officer"),
        "qa": ("quality", "assurance"),
        "ux": ("user", "experience"),
        "ui": ("user", "interface"),
        "ii": ("2",),
        "iii": ("3",),
        "iv": ("4",),
    },
    "organization": {
        "corp": ("corporation",),
        "co": ("company",),
        "inc": ("incorporated",),
        "ltd": ("limited",),
        "pvt": ("private",),
        "intl": ("international",),
        "tech": ("technology",),
    },
    "institution": {
        "univ": ("university",),
        "inst": ("institute",),
        "tech": ("technology",),
        "intl": ("international",),
    },
}

_TITLE_IGNORED_TOKENS = {"a", "an", "and", "of", "the"}
_ORGANIZATION_SUFFIX_TOKENS = {
    "company",
    "corporation",
    "incorporated",
    "limited",
    "llc",
    "llp",
    "plc",
    "private",
}
_TITLE_MODIFIER_TOKENS = {"independent"}

_SOURCE_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_MIN_SOURCE_TOKEN_COVERAGE = 0.60
_MIN_SOURCE_UNIT_COVERAGE = 0.80

# Standalone section labels describe the document, not the candidate. Counting
# them as source facts made the coverage fallback preserve rows such as
# "SUMMARY" and "SKILLS" as Additional Resume Details. Keep this deliberately
# exact and line-oriented: prose containing one of these words is still data.
RESUME_STRUCTURAL_HEADINGS = frozenset({
    "academic background",
    "achievements",
    "awards",
    "career interest",
    "career interests",
    "certificates",
    "certifications",
    "contact",
    "contact information",
    "core competencies",
    "core skills",
    "education",
    "employment",
    "employment history",
    "executive summary",
    "experience",
    "interests",
    "languages",
    "licenses and certifications",
    "portfolio",
    "portfolio and community evidence",
    "professional experience",
    "professional profile",
    "professional summary",
    "profile",
    "projects",
    "publications",
    "qualifications",
    "references",
    "selected projects",
    "skills",
    "summary",
    "technical skills",
    "tools and skills",
    "volunteer experience",
    "volunteering",
    "work experience",
    "work history",
})


# A gate pass searches the same resume for every claim it checks - thousands
# of searches - and each search folded the whole document's typography again.
# That was four fifths of the gate's CPU. Inside one pass each searched text is
# folded once. The memo lives only as long as the pass that made it, so no
# resume text outlives the work it was folded for.
_PASS_FOLDS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "cv_correlation_pass_folds", default=None,
)


@contextmanager
def one_gate_pass():
    """Fold each searched text once for the rest of this block."""
    if _PASS_FOLDS.get() is not None:
        yield
        return
    token = _PASS_FOLDS.set({})
    try:
        yield
    finally:
        _PASS_FOLDS.reset(token)


def _in_one_gate_pass(function):
    @functools.wraps(function)
    def within_pass(*args, **kwargs):
        with one_gate_pass():
            return function(*args, **kwargs)
    return within_pass


@_in_one_gate_pass
def correlate_extraction_to_cv(
    resume_text: str,
    extraction: dict[str, Any],
    *,
    allow_legacy_import: bool = False,
) -> dict[str, Any]:
    """Verify extraction provenance against the exact CV source at runtime.

    The gate does not infer support from keyword overlap. It verifies provider-declared
    source excerpts as spans of the submitted CV, then verifies every material field
    against those excerpts. Versionless payloads are accepted only when a caller marks
    the payload as an intentional legacy import.
    """

    contract_version = extraction.get("contract_version")
    enforced = contract_version == RUNTIME_EXTRACTION_CONTRACT
    legacy_import = contract_version is None and allow_legacy_import
    source_sha256 = hashlib.sha256(resume_text.encode("utf-8")).hexdigest()
    supported: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    derived_claims: list[dict[str, Any]] = []
    claims_total = 0

    if not enforced and not legacy_import:
        claims_total += 1
        unsupported.append({
            "path": "$.contract_version",
            "type": "contract_version",
            "label": str(contract_version or "missing contract_version"),
            "reason": (
                "missing_contract_version"
                if contract_version is None
                else "unsupported_contract_version"
            ),
            "evidence": [],
        })

    for section, path, item in _material_claim_records(extraction):
        claims_total += 1
        claim = {
            "path": path,
            "type": section,
            "label": _material_claim_label(
                section,
                item if isinstance(item, dict) else {},
                path,
            ),
        }
        if not isinstance(item, dict):
            target = unverified if legacy_import else unsupported
            target.append({
                **claim,
                "reason": (
                    "legacy_payload_without_source_evidence"
                    if legacy_import
                    else "invalid_material_claim"
                ),
                "evidence": [],
            })
            continue

        canonical_records, canonical_failures = _canonical_identity_provenance(
            section,
            path,
            item,
        )
        derived_claims.extend(canonical_records)
        if canonical_failures:
            unsupported.append({
                **claim,
                "reason": "invalid_canonical_identity",
                "evidence": [],
                "evidence_failures": canonical_failures,
            })
            continue

        source_evidence = item.get("source_evidence")
        if not isinstance(source_evidence, list) or not source_evidence:
            if legacy_import:
                unverified.append({
                    **claim,
                    "reason": "legacy_payload_without_source_evidence",
                })
            else:
                unsupported.append({
                    **claim,
                    "reason": "missing_source_evidence",
                    "evidence": [],
                })
            continue

        evidence_records: list[dict[str, Any]] = []
        matched_quotes: list[str] = []
        missing_records: list[dict[str, Any]] = []
        for evidence_index, quote in enumerate(source_evidence):
            if not isinstance(quote, str) or not quote.strip():
                missing_records.append({
                    "index": evidence_index,
                    "reason": "invalid_source_evidence",
                })
                continue
            match = _find_source_excerpt(resume_text, quote)
            quote_sha256 = hashlib.sha256(quote.encode("utf-8")).hexdigest()
            if match is None:
                missing_records.append({
                    "index": evidence_index,
                    "reason": "source_excerpt_not_found",
                    "quote_sha256": quote_sha256,
                })
                continue
            start, end = match
            matched_quotes.append(quote)
            evidence_records.append({
                "index": evidence_index,
                "source": "resume_text",
                "source_sha256": source_sha256,
                "quote_sha256": quote_sha256,
                "start": start,
                "end": end,
            })

        # Dates and current-status are association-sensitive, so they are not
        # grounded against the whole document. They are grounded against the
        # neighbourhood of this record's own verified quotes: a resume writes
        # "Jun 2022 - Present" on the line above the title, and whether the
        # model chose to quote that line varies run to run. Locality keeps the
        # association - one role cannot borrow another role's dates - without
        # depending on the model's choice of excerpt.
        neighbourhood = _evidence_neighbourhood(resume_text, evidence_records)
        local_quotes = matched_quotes + ([neighbourhood] if neighbourhood else [])

        claim_values = (
            _material_claim_values(section, item)
            if enforced or not legacy_import
            else _legacy_claim_values(section, item)
        )
        for field, value, kind in claim_values:
            if _material_value_supported(
                value,
                kind=kind,
                quotes=(
                    local_quotes
                    if kind in _LOCALITY_GROUNDED_KINDS
                    else matched_quotes
                ),
                item=item,
                source_text=resume_text,
                # These three carry model-worded prose or labels assembled
                # from resume vocabulary rather than quotations. They are
                # grounded on their distinctive parts; everything else still
                # requires a verbatim match.
                # A skill label is assembled from resume vocabulary rather
                # than quoted ("Testing Types: Functional, ..." -> "Functional
                # Testing"), so it is grounded on its distinctive parts. Every
                # other field still requires a verbatim match; a record that
                # cannot meet that is quarantined, not accommodated.
                allow_token_subset=(section == "skills" and field == "skill_raw"),
            ):
                continue
            missing_records.append({
                "field": field,
                "reason": "claim_anchor_not_in_source_evidence",
                "value_sha256": _value_sha256(value),
            })

        if missing_records:
            unsupported.append({
                **claim,
                "reason": "unverified_source_evidence",
                "evidence": evidence_records,
                "evidence_failures": missing_records,
            })
        else:
            supported.append({**claim, "evidence": evidence_records})

    completeness = _assess_extraction_completeness(resume_text, extraction)

    if unsupported or not completeness["passed"]:
        status = "failed"
        disposition = "reject"
    elif legacy_import:
        status = "legacy_unverified"
        disposition = "accept_legacy"
    else:
        status = "passed"
        disposition = "accept"

    return {
        "gate": "cv_source_provenance",
        "version": 3,
        "contract_version": (
            contract_version
            if contract_version is not None
            else ("legacy" if legacy_import else "missing")
        ),
        "mode": (
            "enforced"
            if enforced
            else ("legacy_import" if legacy_import else "strict")
        ),
        "enforced": enforced,
        "status": status,
        "passed": not unsupported and completeness["passed"],
        "disposition": disposition,
        "source": {
            "type": "resume_text",
            "sha256": source_sha256,
            "characters": len(resume_text),
            "bytes": len(resume_text.encode("utf-8")),
        },
        "claims_total": claims_total,
        "claims_supported": len(supported),
        "claims_unsupported": len(unsupported),
        "claims_unverified": len(unverified),
        "derived_claims_total": len(derived_claims),
        "supported_claims": supported,
        "unsupported_claims": unsupported,
        "unverified_claims": unverified,
        "derived_claims": derived_claims,
        "completeness": completeness,
    }


def correlate_cv_to_career_dna(
    resume_text: str,
    profile: dict[str, Any],
    expected_facts: dict[str, Any],
    report_text: str = "",
) -> dict[str, Any]:
    """
    Validate that a Career DNA profile/report preserves golden-fixture CV facts.

    This compatibility helper keeps deterministic regression fixtures stable. Runtime
    ingestion uses :func:`correlate_extraction_to_cv`, whose decisions are based on
    verified source provenance rather than term coverage.
    """

    checks = _build_checks(expected_facts)
    matched: list[dict[str, str]] = []
    missing: list[dict[str, Any]] = []
    profile_matched: list[dict[str, str]] = []
    profile_missing: list[dict[str, str]] = []
    report_matched: list[dict[str, str]] = []
    report_missing: list[dict[str, str]] = []
    source_missing: list[dict[str, str]] = []

    profile_text = _normalize_text(_profile_search_text(profile))
    report_norm = _normalize_text(report_text)
    resume_norm = _normalize_text(resume_text)

    for check in checks:
        source_ok = _contains_all(resume_norm, check["resume_terms"])
        profile_ok = _profile_contains_check(profile, check)
        report_ok = _contains_all(report_norm, check["output_terms"])
        item = {
            "type": check["type"],
            "label": check["label"],
            "criticality": check["criticality"],
        }
        if profile_ok:
            profile_matched.append(item)
        else:
            profile_missing.append(item)
        if report_ok:
            report_matched.append(item)
        else:
            report_missing.append(item)

        if profile_ok and report_ok:
            matched.append(item)
        else:
            missing.append({
                **item,
                "missing_from": [
                    output
                    for output, is_present in (
                        ("profile", profile_ok),
                        ("report", report_ok),
                    )
                    if not is_present
                ],
            })
        if not source_ok:
            source_missing.append(item)

    unsupported_profile_claims = _find_unsupported_claims(expected_facts, profile_text)
    unsupported_report_claims = _find_unsupported_claims(expected_facts, report_norm)
    unsupported_claims = list(dict.fromkeys(
        unsupported_profile_claims + unsupported_report_claims
    ))
    metric_checks = [check for check in checks if check["type"] == "achievement_metric"]
    profile_metric_missing = _items_of_type(profile_missing, "achievement_metric")
    report_metric_missing = _items_of_type(report_missing, "achievement_metric")

    profile_coverage = _coverage(profile_matched, checks)
    report_coverage = _coverage(report_matched, checks)
    coverage = _coverage(matched, checks)
    critical_missing = [
        item for item in missing
        if item["criticality"] == "critical"
    ]

    return {
        "coverage": coverage,
        "profile_coverage": profile_coverage,
        "report_coverage": report_coverage,
        "checks_total": len(checks),
        "matched": matched,
        "profile_matched": profile_matched,
        "report_matched": report_matched,
        "missing_critical_facts": critical_missing,
        "missing_facts": missing,
        "missing_profile_facts": profile_missing,
        "missing_report_facts": report_missing,
        "source_missing": source_missing,
        "unsupported_claims": unsupported_claims,
        "unsupported_profile_claims": unsupported_profile_claims,
        "unsupported_report_claims": unsupported_report_claims,
        "profile_metric_preservation": (
            "passed" if not profile_metric_missing else "failed"
        ),
        "report_metric_preservation": (
            "passed" if not report_metric_missing else "failed"
        ),
        "metric_preservation": (
            "passed"
            if not profile_metric_missing and not report_metric_missing
            else "failed"
        ),
        "metrics_checked": len(metric_checks),
        "passed": (
            profile_coverage == 100
            and report_coverage == 100
            and not unsupported_claims
            and not source_missing
        ),
    }


def _coverage(matched: list[dict[str, Any]], checks: list[dict[str, Any]]) -> int:
    return round((len(matched) / len(checks)) * 100) if checks else 100


def _items_of_type(items: list[dict[str, Any]], fact_type: str) -> list[dict[str, Any]]:
    return [item for item in items if item["type"] == fact_type]


def _material_claim_records(
    extraction: dict[str, Any],
) -> list[tuple[str, str, Any]]:
    records: list[tuple[str, str, Any]] = []
    for section in _MATERIAL_SECTIONS:
        items = extraction.get(section, [])
        if not isinstance(items, list):
            continue
        records.extend(
            (section, f"$.{section}[{index}]", item)
            for index, item in enumerate(items)
        )

    known_root_fields = {"contract_version", *_MATERIAL_SECTIONS}
    for field, value in extraction.items():
        if field in known_root_fields:
            continue
        if isinstance(value, list):
            records.extend(
                ("unmapped_extraction", f"$.{field}[{index}]", item)
                for index, item in enumerate(value)
                if _has_material_value(item)
            )
        elif _has_material_value(value):
            records.append(("unmapped_extraction", f"$.{field}", value))
    return records


def _has_material_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_has_material_value(item) for item in value)
    if isinstance(value, dict):
        return any(
            key != "source_evidence" and _has_material_value(item)
            for key, item in value.items()
        )
    return True


def _material_claim_values(
    section: str,
    item: dict[str, Any],
) -> list[tuple[str, Any, str]]:
    values: list[tuple[str, Any, str]] = []
    derived_fields = _DERIVED_FIELDS.get(section, set())
    for field, value in item.items():
        if field == "source_evidence" or field in derived_fields:
            continue
        kind = _FIELD_KINDS.get((section, field), "literal")
        values.extend(_material_value_leaves(field, value, kind=kind))
    if (
        section == "achievements"
        and item.get("metric_value") is not None
        and isinstance(item.get("metric_unit"), str)
        and item["metric_unit"].strip()
    ):
        values.append((
            "metric",
            (item["metric_value"], item["metric_unit"]),
            "metric_pair",
        ))
    return values


# Kinds grounded against the neighbourhood of a record's evidence rather than
# the quotes alone. Everything else stays bound to the quotes themselves.
_LOCALITY_GROUNDED_KINDS = frozenset({"date", "current_status"})
_EVIDENCE_NEIGHBOURHOOD_CHARS = 240


def _evidence_neighbourhood(
    resume_text: str,
    evidence_records: list[dict[str, Any]],
) -> str:
    """The slices of resume around each verified quote for this record."""
    spans: list[tuple[int, int]] = []
    for record in evidence_records:
        start, end = record.get("start"), record.get("end")
        if not isinstance(start, int) or not isinstance(end, int):
            continue
        spans.append((
            max(0, start - _EVIDENCE_NEIGHBOURHOOD_CHARS),
            min(len(resume_text), end + _EVIDENCE_NEIGHBOURHOOD_CHARS),
        ))
    if not spans:
        return ""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return "\n".join(resume_text[start:end] for start, end in merged)


def _canonical_identity_provenance(
    section: str,
    path: str,
    item: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate canonical metadata against its source-backed raw identity.

    Canonical values are useful normalization metadata, but they are not quotations from
    the resume. They are accepted only when a deterministic identity-preserving
    transformation relates them to the raw value.
    """

    records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for raw_field, canonical_field, identity_kind in _CANONICAL_IDENTITY_FIELDS.get(
        section,
        (),
    ):
        canonical = item.get(canonical_field)
        if not isinstance(canonical, str) or not canonical.strip():
            continue
        raw = item.get(raw_field)
        if not isinstance(raw, str) or not raw.strip():
            failures.append({
                "field": canonical_field,
                "reason": "canonical_identity_missing_source_identity",
                "value_sha256": _value_sha256(canonical),
                "source_field": raw_field,
            })
            continue

        relation = _canonical_identity_relation(raw, canonical, identity_kind)
        if relation is None:
            failures.append({
                "field": canonical_field,
                "reason": "canonical_identity_not_derived_from_source",
                "value_sha256": _value_sha256(canonical),
                "source_field": raw_field,
                "source_value_sha256": _value_sha256(raw),
            })
            continue

        records.append({
            "path": f"{path}.{canonical_field}",
            "field": canonical_field,
            "source_field": raw_field,
            "provenance": "ai_derived_normalization",
            "source_fact": False,
            "identity_preserved": True,
            "normalization": relation,
            "value_sha256": _value_sha256(canonical),
            "source_value_sha256": _value_sha256(raw),
        })
    return records, failures


def _canonical_identity_relation(
    raw: str,
    canonical: str,
    identity_kind: str,
) -> str | None:
    raw_compact = " ".join(_SOURCE_TOKEN_RE.findall(raw.casefold()))
    canonical_compact = " ".join(_SOURCE_TOKEN_RE.findall(canonical.casefold()))
    if raw_compact and raw_compact == canonical_compact:
        return "case_or_punctuation_normalization"

    raw_tokens = _normalized_identity_tokens(raw, identity_kind)
    canonical_tokens = _normalized_identity_tokens(canonical, identity_kind)
    if not raw_tokens or not canonical_tokens:
        return None
    if raw_tokens == canonical_tokens:
        return "abbreviation_expansion"

    if identity_kind == "organization":
        raw_core = tuple(
            token for token in raw_tokens if token not in _ORGANIZATION_SUFFIX_TOKENS
        )
        canonical_core = tuple(
            token
            for token in canonical_tokens
            if token not in _ORGANIZATION_SUFFIX_TOKENS
        )
        if raw_core and raw_core == canonical_core:
            return "legal_suffix_normalization"

    if identity_kind == "title":
        raw_core = tuple(
            token for token in raw_tokens if token not in _TITLE_MODIFIER_TOKENS
        )
        canonical_core = tuple(
            token for token in canonical_tokens if token not in _TITLE_MODIFIER_TOKENS
        )
        if raw_core and raw_core == canonical_core:
            return "non_identity_modifier_normalization"

    if Counter(raw_tokens) == Counter(canonical_tokens):
        return "token_order_normalization"

    # "Associate QA Engineer / Software Tester" states two titles for one role.
    # A canonical that resolves to either of them is still that role's identity,
    # so compare against each alternate rather than the concatenation.
    if "/" in raw:
        for alternate in raw.split("/"):
            alternate = alternate.strip()
            if not alternate:
                continue
            alternate_tokens = _normalized_identity_tokens(alternate, identity_kind)
            if alternate_tokens and alternate_tokens == canonical_tokens:
                return "alternate_title_selection"
    return None


def _normalized_identity_tokens(value: str, identity_kind: str) -> tuple[str, ...]:
    aliases = _IDENTITY_TOKEN_ALIASES.get(identity_kind, {})
    tokens = _SOURCE_TOKEN_RE.findall(value.casefold())
    normalized: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if len(token) == 1 and token.isalpha():
            letters = []
            while (
                index < len(tokens)
                and len(tokens[index]) == 1
                and tokens[index].isalpha()
            ):
                letters.append(tokens[index])
                index += 1
            token = "".join(letters)
        else:
            index += 1
        if identity_kind == "title" and token in _TITLE_IGNORED_TOKENS:
            continue
        normalized.extend(aliases.get(token, (token,)))
    return tuple(normalized)


def _assess_extraction_completeness(
    resume_text: str,
    extraction: dict[str, Any],
) -> dict[str, Any]:
    """Measure reverse coverage from the submitted source into extracted source facts.

    This deliberately uses the resume's own lexical, structural, and numeric anchors.
    Provider evidence quotes do not count as extracted facts for token or unit
    coverage: those are the anti-summarisation measures, and evidence is verbatim
    resume text, so counting it would let a model claim completeness by attaching
    the whole document to one sparse record.

    Numeric anchors are the one exception, and only because the alternative was
    worse. Every number in the resume had to appear in a claim value - so a digit
    inside a product name ("Skyword 360") sank a whole resume whenever the model
    shortened the title, while the same resume passed on a run where it did not.
    Acceptance became a coin flip. A quote is verified against the resume before it
    counts, so this credits only numbers the model demonstrably copied out of the
    document, never one it invented.
    """

    source_text = _resume_content_text(resume_text)
    source_tokens = Counter(_coverage_tokens(source_text))
    substantive = sum(len(token) for token in source_tokens.elements()) >= 3
    source_units = _source_units(source_text) if substantive else []
    material_records = _material_claim_records(extraction)
    fact_values = _source_fact_values(material_records)
    extracted_text = "\n".join(_coverage_value_text(value) for value in fact_values)
    extracted_tokens = Counter(_coverage_tokens(extracted_text))

    source_token_count = sum(source_tokens.values())
    matched_token_count = sum(
        min(count, extracted_tokens.get(token, 0))
        for token, count in source_tokens.items()
    )
    token_coverage = (
        matched_token_count / source_token_count if source_token_count else 1.0
    )

    covered_units = 0
    uncovered_units: list[str] = []
    for unit in source_units:
        unit_tokens = Counter(_coverage_tokens(unit))
        unit_count = sum(unit_tokens.values())
        matched = sum(
            min(count, extracted_tokens.get(token, 0))
            for token, count in unit_tokens.items()
        )
        if unit_count and matched / unit_count >= 0.50:
            covered_units += 1
        elif unit_count:
            uncovered_units.append(unit)
    unit_coverage = covered_units / len(source_units) if source_units else 1.0

    source_numbers = Counter(_number_anchors(source_text))
    # Claim values first, then numbers carried by verified evidence quotes.
    # Deliberately not folded into extracted_text: that feeds token and unit
    # coverage, and evidence is verbatim resume text, so including it there
    # would push those to ~100% for free and gut the gate.
    numeric_text = "\n".join(
        [extracted_text, _verified_evidence_text(material_records, resume_text)]
    )
    extracted_numbers = Counter(_number_anchors(numeric_text))
    source_number_count = sum(source_numbers.values())
    matched_number_count = sum(
        min(count, extracted_numbers.get(number, 0))
        for number, count in source_numbers.items()
    )
    number_coverage = (
        matched_number_count / source_number_count if source_number_count else 1.0
    )
    unaccounted_numbers = sorted(
        (source_numbers - extracted_numbers).elements()
    )
    catch_all_source_fact = (
        substantive
        and len(source_units) >= 2
        and len(material_records) == 1
        and any(
            _value_source_token_coverage(value, source_tokens) >= 0.90
            for value in fact_values
        )
    )

    failure_reasons: list[str] = []
    if substantive and not material_records:
        failure_reasons.append("no_material_records")
    if substantive and not fact_values:
        failure_reasons.append("no_source_facts")
    if substantive and token_coverage < _MIN_SOURCE_TOKEN_COVERAGE:
        failure_reasons.append("insufficient_source_token_coverage")
    if substantive and unit_coverage < _MIN_SOURCE_UNIT_COVERAGE:
        failure_reasons.append("insufficient_source_unit_coverage")
    if substantive and number_coverage < 1.0:
        failure_reasons.append("unpreserved_numeric_source_anchors")
    if catch_all_source_fact:
        failure_reasons.append("overbroad_catch_all_source_fact")

    return {
        "gate": "resume_source_completeness",
        "version": 1,
        "status": "failed" if failure_reasons else "passed",
        "passed": not failure_reasons,
        "substantive_source": substantive,
        "method": "dynamic_reverse_source_coverage",
        "material_records": len(material_records),
        "source_facts": len(fact_values),
        "source_tokens": source_token_count,
        "source_tokens_accounted": matched_token_count,
        "source_token_coverage": round(token_coverage, 4),
        "source_units": len(source_units),
        "source_units_accounted": covered_units,
        "source_unit_coverage": round(unit_coverage, 4),
        "numeric_anchors": source_number_count,
        "numeric_anchors_accounted": matched_number_count,
        "numeric_anchor_coverage": round(number_coverage, 4),
        "catch_all_source_fact": catch_all_source_fact,
        "failure_reasons": failure_reasons,
        # What specifically went unaccounted, so a shortfall can be answered by
        # preserving the lines behind it rather than by refusing the document.
        "uncovered_units": uncovered_units,
        "unaccounted_numeric_anchors": unaccounted_numbers,
    }


def _verified_evidence_text(
    records: list[tuple[str, str, Any]],
    resume_text: str,
) -> str:
    """Evidence quotes that are genuinely present in the submitted resume.

    Verified before use, so a fabricated quote cannot satisfy an anchor. This
    feeds the numeric check only - see _source_completeness for why it must not
    reach token or unit coverage.
    """
    quotes: list[str] = []
    for _section, _path, item in records:
        if not isinstance(item, dict):
            continue
        evidence = item.get("source_evidence")
        if not isinstance(evidence, list):
            continue
        for quote in evidence:
            if isinstance(quote, str) and quote_found_in_source(resume_text, quote):
                quotes.append(quote)
    return "\n".join(quotes)


def _source_fact_values(
    records: list[tuple[str, str, Any]],
) -> list[Any]:
    values: list[Any] = []
    for section, _path, item in records:
        if not isinstance(item, dict):
            continue
        values.extend(
            value for _field, value, _kind in _material_claim_values(section, item)
        )
    return values


def quote_found_in_source(source_text: str, quote: str) -> bool:
    """Is this evidence quote present verbatim in the submitted resume?

    The same excerpt matcher the provenance gate uses, so normalisation and
    verification can never disagree about whether a quote is real.
    """
    if not isinstance(quote, str) or not quote.strip() or not source_text:
        return False
    return _find_source_excerpt(source_text, quote) is not None


def value_grounded_in_source(value: Any, source_text: str) -> bool:
    """Public grounding check for a single scalar against the submitted resume.

    Verbatim first, then the same distinctive-token rule used for skill labels,
    so a normalised phrase assembled from words the resume does contain counts,
    while a phrase it never mentions does not.
    """
    text = str(value).strip()
    if not text or not source_text:
        return False
    if _find_source_excerpt(source_text, text) is not None:
        return True
    return _skill_tokens_grounded(text, source_text)


def _fold_inflection(token: str) -> str:
    """Fold a word to a crude stem so "maintained" matches "maintaining".

    Deliberately blunt and suffix-only: it can merge two related words, never
    two unrelated ones, so a term absent from the resume still cannot match.
    """
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def _singularize(token: str) -> str:
    """Crudest possible plural fold: a resume writes "test cases", a skill says
    "Test Case". Only a trailing "s" on a word long enough to survive it."""
    return token[:-1] if len(token) > 3 and token.endswith("s") else token


def _skill_tokens_grounded(value: str, source_text: str) -> bool:
    """Is every distinctive part of this skill label present in the resume?

    A parenthetical gloss is dropped first: "UAT (User Acceptance Testing)" is
    anchored by the acronym the resume actually contains, not by the expansion
    the model helpfully supplied.
    """
    source = {_fold_inflection(_singularize(t)) for t in _coverage_tokens(source_text)}
    candidates = [value]
    outside_parens = _PARENTHETICAL_RE.sub(" ", value).strip()
    if outside_parens and outside_parens != value:
        candidates.append(outside_parens)
    for candidate in candidates:
        tokens = {
            _fold_inflection(_singularize(t))
            for t in _coverage_tokens(candidate)
            if t not in _GENERIC_SKILL_TOKENS and t not in _FUNCTION_WORDS
        }
        if tokens and tokens <= source:
            return True
    return False


def _coverage_value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return " ".join(_coverage_value_text(item) for item in value)
    if isinstance(value, dict):
        return " ".join(_coverage_value_text(item) for item in value.values())
    return str(value)


def _coverage_tokens(value: str) -> list[str]:
    return [token.casefold() for token in _SOURCE_TOKEN_RE.findall(value)]


def _structural_heading(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.strip().removesuffix(":").split()).casefold()


def _resume_content_text(resume_text: str) -> str:
    """Return source text with exact standalone navigation headings removed."""
    return "\n".join(
        line
        for line in str(resume_text or "").splitlines()
        if _structural_heading(line) not in RESUME_STRUCTURAL_HEADINGS
    )


def _value_source_token_coverage(value: Any, source_tokens: Counter[str]) -> float:
    value_tokens = Counter(_coverage_tokens(_coverage_value_text(value)))
    source_count = sum(source_tokens.values())
    if not source_count:
        return 0.0
    matched = sum(
        min(count, value_tokens.get(token, 0))
        for token, count in source_tokens.items()
    )
    return matched / source_count


def _source_units(resume_text: str) -> list[str]:
    units: list[str] = []
    for line in re.split(r"[\r\n]+", resume_text):
        for unit in re.split(r"(?<=[.!?])\s+(?=[^\s])", line):
            if _coverage_tokens(unit):
                units.append(unit.strip())
    return units


def number_anchors(value: str) -> list[str]:
    """The numeric anchors this gate reads out of a piece of text."""
    return _number_anchors(value)


def _number_anchors(value: str) -> list[str]:
    return [format(number, ".15g") for number in _numeric_readings(value)]


def _material_value_leaves(
    path: str,
    value: Any,
    *,
    kind: str,
) -> list[tuple[str, Any, str]]:
    if value is None:
        return []
    if isinstance(value, str) and not value.strip():
        return []
    if isinstance(value, list):
        values: list[tuple[str, Any, str]] = []
        for index, item in enumerate(value):
            values.extend(
                _material_value_leaves(f"{path}[{index}]", item, kind=kind)
            )
        return values
    if isinstance(value, dict):
        values = []
        for key, item in value.items():
            values.extend(
                _material_value_leaves(f"{path}.{key}", item, kind="literal")
            )
        return values
    return [(path, value, kind)]


def _legacy_claim_values(
    section: str,
    item: dict[str, Any],
) -> list[tuple[str, Any, str]]:
    return [
        (field, value, "literal")
        for field, value in _material_claim_anchors(section, item)
    ]


def _material_value_supported(
    value: Any,
    *,
    kind: str,
    quotes: list[str],
    item: dict[str, Any],
    source_text: str = "",
    allow_token_subset: bool = False,
) -> bool:
    """Is this claimed value grounded in the submitted resume?

    `quotes` are the record's own source_evidence, already verified to occur in
    the resume. A literal string may also be grounded against the resume text
    itself: requiring the model to have quoted an employer name inside that
    exact record's evidence array rejected real resumes whose employer sits on
    its own line above the role. The anti-fabrication guarantee is unchanged —
    the phrase must still occur verbatim in what the candidate submitted.

    The fallback is deliberately confined to literal strings. For dates,
    numbers, metrics and current-status it is the *association* with this record
    that matters, not mere presence somewhere in the document, so those stay
    bound to the record's own evidence.
    """
    if not quotes:
        return False
    if kind == "date":
        return _date_value_supported(str(value), quotes)
    if kind == "number" or (
        isinstance(value, (int, float)) and not isinstance(value, bool)
    ):
        return _number_value_supported(value, quotes)
    if kind == "canonical_phrase":
        return _canonical_phrase_supported(str(value), quotes)
    if kind == "degree_type":
        return _degree_type_supported(str(value), quotes)
    if kind == "metric_type":
        return _metric_type_supported(str(value), quotes, item)
    if kind == "metric_unit":
        return _metric_unit_supported(str(value), quotes)
    if kind == "metric_pair":
        metric_value, metric_unit = value
        return _metric_pair_supported(metric_value, metric_unit, quotes)
    if kind == "current_status":
        return _current_status_supported(value, quotes, item)
    if isinstance(value, bool):
        terms = ("true", "yes") if value else ("false", "no")
        return any(
            _find_source_excerpt(quote, term) is not None
            for quote in quotes
            for term in terms
        )
    if any(
        _find_source_excerpt(quote, str(value)) is not None
        for quote in quotes
    ):
        return True
    if not source_text:
        return False
    if _find_source_excerpt(source_text, str(value)) is not None:
        return True
    if not allow_token_subset:
        return False
    # A skill's proper name is seldom contiguous in a resume: they are listed as
    # "Testing Types: Functional, Regression, Smoke" and the skill is "Functional
    # Testing". Ground it on its parts instead. Generic activity words carry no
    # identity - "Test Case Writing" is anchored by "test" and "case", not by
    # "writing", which the resume spells "Wrote". Every distinctive token must
    # still occur in the submitted resume, so a skill the document never
    # mentions cannot pass.
    return _skill_tokens_grounded(str(value), source_text)


# How a resume says a role has not ended. "Till Date" and "To Date" are how
# most Indian resumes write it; reading only "Present" refused the current
# role's end date and its is_current on exactly those resumes, so the profile
# showed the person's present job as one they had left.
_ONGOING_MARKERS = (
    "present", "current", "currently", "now", "ongoing", "today",
    "till date", "to date", "till now", "until now",
)


def _says_ongoing(quotes: list[str]) -> bool:
    return any(
        _find_source_excerpt(quote, marker) is not None
        for quote in quotes
        for marker in _ONGOING_MARKERS
    )


def _date_value_supported(value: str, quotes: list[str]) -> bool:
    text = value.strip()
    if any(_find_source_excerpt(quote, text) is not None for quote in quotes):
        return True
    if text.casefold() in {"present", "current", "now"}:
        return _says_ongoing(quotes)
    match = re.fullmatch(r"(\d{4})-(\d{2})", text)
    if match is None:
        return False
    year, month_text = match.groups()
    month = int(month_text)
    if not 1 <= month <= 12:
        return False
    month_name = _MONTH_NAMES[month - 1]
    candidates = (
        f"{year}/{month_text}",
        f"{month_text}/{year}",
        f"{month}/{year}",
        f"{month_name} {year}",
        f"{month_name[:3]} {year}",
        f"{year} {month_name}",
        f"{year} {month_name[:3]}",
    )
    return any(
        _find_source_excerpt(quote, candidate) is not None
        for quote in quotes
        for candidate in candidates
    )


def _number_value_supported(value: Any, quotes: list[str]) -> bool:
    try:
        expected = float(value)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(expected):
        return False
    for quote in quotes:
        for candidate in _numeric_readings(quote):
            if math.isclose(candidate, expected, rel_tol=0.0, abs_tol=1e-12):
                return True
    return False


def _canonical_phrase_supported(value: str, quotes: list[str]) -> bool:
    words = [word for word in re.split(r"[_\s-]+", value.strip()) if word]
    if not words:
        return False
    phrase = r"[-_\s]+".join(re.escape(word) for word in words)
    pattern = _with_token_boundaries(phrase, words[0], words[-1])
    return any(re.search(pattern, quote, flags=re.IGNORECASE) for quote in quotes)


def _degree_type_supported(value: str, quotes: list[str]) -> bool:
    candidates = {
        "bachelor": (
            "bachelor",
            "bachelor's",
            "b.tech",
            "btech",
            "b.e.",
            "b.s.",
            "b.a.",
        ),
        "master": (
            "master",
            "master's",
            "m.tech",
            "mtech",
            "m.e.",
            "m.s.",
            "m.a.",
            "mba",
        ),
        "phd": ("phd", "ph.d.", "doctorate", "doctoral"),
        "diploma": ("diploma",),
        "certificate": ("certificate", "certification"),
    }.get(value.casefold())
    if candidates is None:
        return value.casefold() == "other"
    return any(
        _find_source_excerpt(quote, candidate) is not None
        for quote in quotes
        for candidate in candidates
    )


def _metric_type_supported(
    value: str,
    quotes: list[str],
    item: dict[str, Any],
) -> bool:
    metric_type = value.casefold()
    if metric_type == "qualitative":
        return item.get("metric_value") is None
    if metric_type == "percentage":
        return any(
            "%" in quote
            or _find_source_excerpt(quote, "percent") is not None
            or _find_source_excerpt(quote, "percentage") is not None
            for quote in quotes
        )
    if metric_type == "ratio":
        return any(
            ":" in quote
            or _find_source_excerpt(quote, "ratio") is not None
            or re.search(r"\b\d+(?:\.\d+)?\s*x\b", quote, flags=re.IGNORECASE)
            for quote in quotes
        )
    if metric_type == "time":
        unit = item.get("metric_unit")
        if isinstance(unit, str) and unit.strip():
            return any(
                _find_source_excerpt(quote, unit) is not None for quote in quotes
            )
        return any(
            _find_source_excerpt(quote, unit_name) is not None
            for quote in quotes
            for unit_name in (
                "second",
                "minute",
                "hour",
                "day",
                "week",
                "month",
                "year",
            )
        )
    if metric_type == "absolute":
        metric_value = item.get("metric_value")
        return metric_value is not None and _number_value_supported(
            metric_value,
            quotes,
        )
    return False


_PERCENT_UNITS = frozenset({"%", "percent", "percentage", "pct"})


def _percent_unit(value: str) -> bool:
    return value.strip().casefold() in _PERCENT_UNITS


def _metric_unit_supported(value: str, quotes: list[str]) -> bool:
    if _percent_unit(value):
        return any(
            "%" in quote
            or _find_source_excerpt(quote, "percent") is not None
            or _find_source_excerpt(quote, "percentage") is not None
            for quote in quotes
        )
    return any(
        _find_source_excerpt(quote, value) is not None for quote in quotes
    )


def _metric_pair_supported(
    metric_value: Any,
    metric_unit: str,
    quotes: list[str],
) -> bool:
    try:
        expected = float(metric_value)
    except (TypeError, ValueError):
        return False
    unit = metric_unit.strip()
    for quote in quotes:
        for match in _NUMBER_RE.finditer(quote):
            candidate = float(match.group(0).replace(",", ""))
            if not math.isclose(candidate, expected, rel_tol=0.0, abs_tol=1e-12):
                continue
            before = quote[:match.start()].rstrip()
            after = quote[match.end():].lstrip()
            if _percent_unit(unit):
                if after.startswith("%") or re.match(
                    r"percent(?:age)?\b",
                    after,
                    flags=re.IGNORECASE,
                ):
                    return True
                continue
            if _literal_starts_text(after, unit) or _literal_ends_text(before, unit):
                return True
            # Resumes put adjectives between the number and its unit -
            # "200,000+ active users", "2 junior testers". Requiring the unit to
            # touch the number rejected the measurement that is plainly there.
            # The window stays short so a number cannot borrow a unit from a
            # different clause.
            if _unit_within_window(after, unit) or _unit_within_window(
                before, unit, from_end=True
            ):
                return True
    return False


_UNIT_WINDOW_WORDS = 3


def _unit_within_window(text: str, unit: str, *, from_end: bool = False) -> bool:
    """Does the unit appear within a few words of the number, on this side?"""
    words = text.split()
    if not words:
        return False
    window = words[-_UNIT_WINDOW_WORDS:] if from_end else words[:_UNIT_WINDOW_WORDS]
    return _find_source_excerpt(" ".join(window), unit) is not None


def _literal_starts_text(text: str, value: str) -> bool:
    match = _find_source_excerpt(text, value)
    return match is not None and match[0] == 0


def _literal_ends_text(text: str, value: str) -> bool:
    match = _find_source_excerpt(text, value)
    return match is not None and match[1] == len(text)


def _current_status_supported(
    value: Any,
    quotes: list[str],
    item: dict[str, Any],
) -> bool:
    if type(value) is not bool:
        return False
    end_date = item.get("end_date")
    if value:
        if isinstance(end_date, str) and end_date.casefold() in {
            "present",
            "current",
            "now",
        }:
            return _date_value_supported(end_date, quotes)
        return _says_ongoing(quotes)
    if isinstance(end_date, str) and end_date.casefold() not in {
        "present",
        "current",
        "now",
    }:
        return _date_value_supported(end_date, quotes)
    return any(
        _find_source_excerpt(quote, marker) is not None
        for quote in quotes
        for marker in ("former", "previous", "ended")
    )


def _value_sha256(value: Any) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


# Typographic variants a document carries and a model does not reproduce.
#
# A resume read out of a PDF is full of en dashes, curly quotes and no-break
# spaces. Asked to copy an excerpt verbatim, a model routinely returns the
# ASCII forms instead - "Skyword 360 - Content Marketing Platform" for a line
# typeset with an en dash. Compared literally that is not a match, so the
# record was quarantined as ungrounded although every word of it was in the
# resume. Whole roles disappeared that way, and the achievements attached to
# them went too.
#
# Folding is strictly one character for one. Callers compare the offsets this
# returns against 0 and len(text) and store them as spans, so a mapping that
# changed length would silently corrupt every span it touched.
_TYPOGRAPHIC_FOLD = str.maketrans({
    "\u2010": "-",  # hyphen
    "\u2011": "-",  # non-breaking hyphen
    "\u2012": "-",  # figure dash
    "\u2013": "-",  # en dash
    "\u2014": "-",  # em dash
    "\u2015": "-",  # horizontal bar
    "\u2212": "-",  # minus sign
    "\u2018": "'",  # left single quote
    "\u2019": "'",  # right single quote / apostrophe
    "\u201a": "'",  # single low quote
    "\u201b": "'",  # single high-reversed quote
    "\u201c": '"',  # left double quote
    "\u201d": '"',  # right double quote
    "\u201e": '"',  # double low quote
    "\u201f": '"',  # double high-reversed quote
    "\u00a0": " ",  # no-break space
    "\u2007": " ",  # figure space
    "\u2009": " ",  # thin space
    "\u202f": " ",  # narrow no-break space
})


def _fold_typography(text: str) -> str:
    """ASCII-equivalent punctuation, without changing the length of the text."""
    return text.translate(_TYPOGRAPHIC_FOLD)


def _folded_haystack(text: str) -> str:
    folds = _PASS_FOLDS.get()
    if folds is None:
        return _fold_typography(text)
    folded = folds.get(text)
    if folded is None:
        folded = folds[text] = _fold_typography(text)
    return folded


def _find_source_excerpt(resume_text: str, quote: str) -> tuple[int, int] | None:
    """Locate an excerpt exactly, allowing only whitespace/case/typographic normalization."""

    stripped = _fold_typography(quote).strip()
    if not stripped:
        return None
    parts = re.split(r"\s+", stripped)
    pattern = r"\s+".join(re.escape(part) for part in parts)
    pattern = _with_token_boundaries(pattern, parts[0], parts[-1])
    match = re.search(pattern, _folded_haystack(resume_text), flags=re.IGNORECASE)
    if match is None:
        return None
    return match.start(), match.end()


def _with_token_boundaries(pattern: str, first: str, last: str) -> str:
    if first and first[0].isalnum():
        pattern = rf"(?<!\w){pattern}"
    if last and last[-1].isalnum():
        pattern = rf"{pattern}(?!\w)"
    return pattern


def _material_claim_label(
    section: str,
    item: dict[str, Any],
    fallback: str,
) -> str:
    label_fields = {
        "work_history": ("title_raw", "employer_raw"),
        "education": ("degree_type", "field", "institution_raw"),
        "skills": ("skill_raw",),
        "achievements": ("description",),
        "certifications": ("name", "issuer"),
        "additional_evidence": ("text", "category"),
    }.get(section, ())
    values = [str(item[field]).strip() for field in label_fields if item.get(field)]
    return " / ".join(values) if values else fallback


def _material_claim_anchors(
    section: str,
    item: dict[str, Any],
) -> list[tuple[str, str]]:
    anchor_fields = {
        "work_history": ("title_raw", "employer_raw"),
        "education": ("institution_raw",),
        "skills": ("skill_raw",),
        "certifications": ("name", "issuer"),
    }.get(section, ())
    return [
        (field, str(item[field]).strip())
        for field in anchor_fields
        if isinstance(item.get(field), str) and item[field].strip()
    ]


def _profile_contains_check(profile: dict[str, Any], check: dict[str, Any]) -> bool:
    collection_name = {
        "role": "roles",
        "skill": "skills",
        "achievement": "achievements",
        "achievement_metric": "achievements",
        "education": "education",
        "certification": "certifications",
        "additional_evidence": "additional_evidence",
    }.get(check["type"])
    if not collection_name:
        return _contains_all(
            _normalize_text(_profile_search_text(profile)),
            check["output_terms"],
        )

    collection = profile.get(collection_name, [])
    if not isinstance(collection, list):
        return False
    return any(
        _contains_all(_profile_item_text(item, check["type"]), check["output_terms"])
        for item in collection
    )


def _profile_item_text(item: Any, fact_type: str) -> str:
    text = _safe_json(item)
    if fact_type == "achievement_metric" and isinstance(item, dict):
        metric_value = item.get("metric_value")
        metric_unit = item.get("metric_unit")
        if metric_value not in (None, "") and metric_unit not in (None, ""):
            text = f"{text} {metric_value}{metric_unit}"
    return _normalize_text(text)


def _build_checks(expected_facts: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    for role in expected_facts.get("roles", []):
        terms = [role.get("title"), role.get("company")]
        checks.append(_check("role", terms, terms, _label(terms), role.get("criticality", "critical")))

    for skill in expected_facts.get("skills", []):
        checks.append(_check("skill", [skill], [skill], str(skill), "critical"))

    for achievement in expected_facts.get("achievements", []):
        description_terms = achievement.get("description_terms") or [achievement.get("description")]
        metric = achievement.get("metric")
        if description_terms:
            checks.append(_check(
                "achievement",
                description_terms,
                description_terms,
                _label(description_terms),
                achievement.get("criticality", "critical"),
            ))
        if metric:
            checks.append(_check(
                "achievement_metric",
                [metric],
                [metric],
                str(metric),
                achievement.get("criticality", "critical"),
            ))

    for education in expected_facts.get("education", []):
        terms = [education.get("institution"), education.get("degree"), education.get("field"), education.get("year")]
        checks.append(_check("education", terms, terms, _label(terms), education.get("criticality", "supporting")))

    for certification in expected_facts.get("certifications", []):
        terms = [certification.get("name"), certification.get("issuer"), certification.get("year")]
        checks.append(_check("certification", terms, terms, _label(terms), certification.get("criticality", "supporting")))

    for additional in expected_facts.get("additional_evidence", []):
        source_terms = [additional.get("text")]
        label_terms = [additional.get("reason"), additional.get("text")]
        checks.append(_check(
            "additional_evidence",
            source_terms,
            source_terms,
            _label(label_terms),
            additional.get("criticality", "supporting"),
        ))

    return [check for check in checks if check["resume_terms"] and check["output_terms"]]


def _check(
    fact_type: str,
    resume_terms: list[Any],
    output_terms: list[Any],
    label: str,
    criticality: str,
) -> dict[str, Any]:
    return {
        "type": fact_type,
        "resume_terms": [_normalize_term(term) for term in resume_terms if _normalize_term(term)],
        "output_terms": [_normalize_term(term) for term in output_terms if _normalize_term(term)],
        "label": label,
        "criticality": criticality,
    }


def _find_unsupported_claims(expected_facts: dict[str, Any], output_text: str) -> list[str]:
    unsupported = []
    for claim in expected_facts.get("unsupported_claims", []):
        normalized = _normalize_term(claim)
        if normalized and _contains_term(output_text, normalized):
            unsupported.append(str(claim))
    return unsupported


def _contains_all(haystack: str, terms: list[str]) -> bool:
    return all(_contains_term(haystack, term) for term in terms if term)


def _contains_term(haystack: str, term: str) -> bool:
    pattern = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
    return re.search(pattern, haystack) is not None


def _profile_search_text(profile: dict[str, Any]) -> str:
    return _safe_json(profile)


def _safe_json(value: Any) -> str:
    try:
        return json.dumps(value, default=str, sort_keys=True)
    except TypeError:
        return str(value)


def _normalize_text(value: Any) -> str:
    text = str(value or "").lower()
    text = text.replace(" %", "%")
    text = re.sub(r"[^a-z0-9%+.#-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_term(value: Any) -> str:
    return _normalize_text(value)


def _label(values: list[Any]) -> str:
    return " / ".join(str(v) for v in values if v not in (None, ""))
