from __future__ import annotations
from datetime import datetime
from typing import Optional
from pydantic import BaseModel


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
        return f"{self.company.lower().strip()}|{self.title.lower().strip()}|{self.location.lower().strip()}"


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
