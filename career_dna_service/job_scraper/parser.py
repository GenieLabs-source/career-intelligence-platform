from __future__ import annotations

"""
Converts raw SERP results → normalized ParsedJob objects.
Mirrors the n8n "JSON Parser" and "Job Key" code nodes.
"""

import re
from .models import RawSearchResult, ParsedJob


def parse_result(raw: RawSearchResult) -> ParsedJob | None:
    """Parse a single SERP result into a structured job."""
    if not raw.url:
        return None

    title = raw.title.strip()
    description = raw.description

    # ── Company / Role extraction ──────────────────────────────────────────
    if raw.company:
        company = raw.company
        role = title
    else:
        company, role = _split_title(title)

    # ── Location ───────────────────────────────────────────────────────────
    location = raw.location or ""
    if not location and description:
        loc_match = re.search(
            r'\b(remote|bangalore|mumbai|delhi|hyderabad|pune|chennai|india|us|usa|uk|london|new york)\b',
            description,
            re.IGNORECASE,
        )
        if loc_match:
            location = loc_match.group(0).title()

    # ── Salary ─────────────────────────────────────────────────────────────
    salary = ""
    if description:
        sal = re.search(r'₹\s?\d+[,\d]*|\$\s?\d+[,\d]*|(\d+\s?(LPA|lakhs?|k|K))', description)
        if sal:
            salary = sal.group(0)

    # ── Experience ─────────────────────────────────────────────────────────
    experience_years = None
    if description:
        exp = re.search(r'(\d+)\s*\+?\s*(years?|yrs?)\s*(of)?\s*(experience|exp)?', description, re.IGNORECASE)
        if exp:
            experience_years = f"{exp.group(1)} years"

    job = ParsedJob(
        title=title,
        company=company,
        role=role,
        url=raw.url,
        description=description,
        location=location,
        salary=salary,
        date_posted=raw.date_posted or "",
        experience_years=experience_years,
        source=raw.source,
    )
    job.job_key = job.make_key()
    return job


def _split_title(title: str) -> tuple[str, str]:
    """Split 'Role - Company' or 'Company - Role' into (company, role)."""
    if "-" not in title:
        return "", title.strip()

    parts = [p.strip() for p in re.split(r"\s+-\s+", title) if p.strip()]
    if len(parts) < 2:
        return "", title.strip()

    # The shortest part is usually the company name
    shortest_idx = min(range(len(parts)), key=lambda i: len(parts[i].split()))
    company = parts[shortest_idx]
    role = " - ".join(p for i, p in enumerate(parts) if i != shortest_idx)
    return company, role
