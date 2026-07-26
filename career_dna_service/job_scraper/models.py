from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel


_TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "msclkid",
    "referrer",
    "source_tracking",
}


def _is_tracking_query_key(key: str) -> bool:
    normalized = key.casefold()
    return normalized.startswith("utm_") or normalized in _TRACKING_QUERY_KEYS


def is_placeholder_job_url(url: str) -> bool:
    """Identify the non-actionable URL historically emitted by AI fallback."""
    raw_url = url.strip()
    if not raw_url:
        return False
    parsed = urlsplit(raw_url)
    return parsed.path.rstrip("/").casefold().endswith(
        "/job-listings-placeholder"
    )


def build_job_key(
    *,
    url: str,
    source: str = "",
    company: str = "",
    title: str = "",
    location: str = "",
    description: str = "",
) -> str:
    """Build a stable identity without collapsing distinct requisition URLs."""
    raw_url = url.strip()
    if raw_url and not is_placeholder_job_url(raw_url):
        parsed = urlsplit(raw_url)
        if parsed.scheme and parsed.netloc:
            query = urlencode(sorted(
                (key, value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if not _is_tracking_query_key(key)
            ))
            path = parsed.path.rstrip("/") or "/"
            identity = urlunsplit((
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                path,
                query,
                "",
            ))
        else:
            identity = raw_url
        return f"url:{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"

    fallback = "|".join(
        value.strip().casefold()
        for value in (source, company, title, location)
    )
    return f"fallback:{hashlib.sha256(fallback.encode('utf-8')).hexdigest()}"


class SearchConfig(BaseModel):
    query: str
    source: str = "general"   # general | linkedin | naukri
    max_results: int = 100


class RawSearchResult(BaseModel):
    title: str
    url: str
    description: str
    position: Optional[int] = None
    date_posted: Optional[str] = None
    location: Optional[str] = None
    source: str = "general"
    company: Optional[str] = None   # pre-parsed company; skips title splitting in parser
    salary: Optional[str] = None
    via: Optional[str] = None       # platform: LinkedIn, Indeed, Naukri, etc.
    thumbnail: Optional[str] = None # company logo URL from SerpAPI
    job_type: Optional[str] = None  # Full-time, Part-time, Contract


class ParsedJob(BaseModel):
    title: str
    company: str
    role: str
    url: str
    description: str
    location: str = ""
    salary: str = ""
    date_posted: str = ""
    experience_years: Optional[str] = None
    source: str = "general"
    job_key: str = ""

    def make_key(self) -> str:
        return build_job_key(
            url=self.url,
            source=self.source,
            company=self.company,
            title=self.title,
            location=self.location,
            description=self.description,
        )


class ContactInfo(BaseModel):
    contact_email: Optional[str] = None
    is_generic_email: bool = False
    all_emails: str = ""
    email_source: str = "none"
    recruiter_name: Optional[str] = None
    recruiter_title: Optional[str] = None
    needs_apollo: bool = False


class ScoredJob(ParsedJob):
    match_score: int = 0
    match_quality: str = "Low"
    match_reasons: str = ""
    red_flags: str = "None"
    contact: Optional[ContactInfo] = None
    discovered_at: Optional[datetime] = None
