from __future__ import annotations

"""
Extracts contact information (email, recruiter name) from job descriptions.
Direct port of the n8n "Extract Contact Info" code node.
"""

import re
from .models import ParsedJob, ContactInfo

EMAIL_REGEX = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')

GENERIC_PATTERNS = [
    "noreply", "donotreply", "no-reply",
    "support@", "info@", "hello@", "contact@",
    "privacy@", "legal@", "security@",
    "careers@", "jobs@", "recruiting@", "hr@",
]

RECRUITER_KEYWORDS = [
    "recruiter", "hiring manager", "talent acquisition",
    "hr manager", "recruitment", "contact", "reach out to",
    "apply to", "send resume to", "email", "inquiries to",
]

INVALID_NAMES = [
    "Equal Opportunity", "Human Resources", "People Team", "Talent Team",
    "United States", "New York", "San Francisco", "Los Angeles",
    "Company Name", "Our Company", "The Team",
]


def extract_contact(job: ParsedJob) -> ContactInfo:
    description = job.description
    company = job.company

    # ── Emails ──────────────────────────────────────────────────────────────
    emails_found = EMAIL_REGEX.findall(description)
    primary_email, email_source, is_generic = _pick_primary_email(description, emails_found)

    # ── Recruiter name ──────────────────────────────────────────────────────
    recruiter_name, recruiter_title = _extract_recruiter_name(description, primary_email, is_generic, emails_found)

    # Filter invalid names
    if recruiter_name:
        if any(inv.lower() in recruiter_name.lower() for inv in (INVALID_NAMES + [company])):
            recruiter_name = None
        elif any(len(p) < 2 for p in recruiter_name.split()):
            recruiter_name = None

    needs_apollo = not primary_email or is_generic

    return ContactInfo(
        contact_email=primary_email,
        is_generic_email=is_generic,
        all_emails=", ".join(emails_found),
        email_source=email_source,
        recruiter_name=recruiter_name,
        recruiter_title=recruiter_title,
        needs_apollo=needs_apollo,
    )


def _pick_primary_email(description: str, emails: list[str]) -> tuple[str | None, str, bool]:
    primary, source = None, "none"

    for kw in RECRUITER_KEYWORDS:
        pattern = re.compile(
            rf'{re.escape(kw)}[^@]{{0,100}}({EMAIL_REGEX.pattern})',
            re.IGNORECASE,
        )
        m = pattern.search(description)
        if m:
            primary = m.group(1)
            source = f'found near "{kw}"'
            break

    if not primary and emails:
        priority = next((e for e in emails if re.search(r'hiring|talent|recruit', e, re.I)
                        and not re.search(r'careers|jobs', e, re.I)), None)
        if priority:
            primary = priority
            source = "hiring/talent email"
        else:
            primary = emails[0]
            source = "first email in description"

    is_generic = False
    if primary:
        is_generic = any(p in primary.lower() for p in GENERIC_PATTERNS)
        if is_generic:
            alt = next((e for e in emails if e != primary
                       and not any(p in e.lower() for p in GENERIC_PATTERNS)), None)
            if alt:
                primary, source, is_generic = alt, "alternate (excluded generic)", False
            else:
                source = "generic email (try Apollo)"

    return primary, source, is_generic


def _extract_recruiter_name(
    description: str,
    primary_email: str | None,
    is_generic: bool,
    emails: list[str],
) -> tuple[str | None, str | None]:
    NAME_PAT = r'[A-Z][a-z]+\s+[A-Z][a-z]+'

    patterns = [
        (re.compile(
            rf'(?:contact|reach out to|apply to|email)\s+({NAME_PAT})[\s,]+([\w\s]+?)(?:at|for|about|:|\.)',
            re.I), 1, 2),
        (re.compile(
            rf'(?:recruiter|hiring manager|talent acquisition|hr manager|contact person):\s*({NAME_PAT})',
            re.I), 1, None),
        (re.compile(
            rf'(?:questions|inquiries)\??\s+(?:contact|reach out to)\s+({NAME_PAT})',
            re.I), 1, None),
        (re.compile(
            rf'for more information,?\s+(?:contact|reach out to)\s+({NAME_PAT})',
            re.I), 1, None),
    ]

    for pat, name_group, title_group in patterns:
        m = pat.search(description)
        if m:
            name = m.group(name_group).strip()
            title = m.group(title_group).strip() if title_group else None
            return name, title

    # Extract from email like firstname.lastname@domain.com
    if primary_email and not is_generic:
        m = re.match(r'^([a-z]+)\.([a-z]+)@', primary_email, re.I)
        if m:
            name = f"{m.group(1).capitalize()} {m.group(2).capitalize()}"
            return name, None

    # Name before email
    for email in emails:
        escaped = re.escape(email)
        m = re.search(rf'({NAME_PAT})\s*[\s\(\-:]*{escaped}', description, re.I)
        if m:
            return m.group(1).strip(), None

    return None, None
