from __future__ import annotations

"""
SERP-based job scraper — replaces Apify in the n8n workflow.

Search backends (in priority order):
  1. SerpAPI (if SERPAPI_KEY env var is set)
  2. DuckDuckGo HTML scraping (free, no key needed)

The search queries come from the database (search_configs table) — same
concept as the "Search Strings_General Websites" Google Sheet in n8n.
"""

import asyncio
import os
import re
from typing import Optional
from urllib.parse import quote_plus

import httpx

from .models import RawSearchResult

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
DDG_SEARCH_URL = "https://html.duckduckgo.com/html/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


async def search_jobs(
    query: str,
    source: str = "general",
    max_results: int = 100,
    client: Optional[httpx.AsyncClient] = None,
) -> list[RawSearchResult]:
    """Run a job search query and return raw results."""
    if SERPAPI_KEY:
        return await _serpapi_search(query, source, max_results, client)
    return await _ddg_search(query, source, max_results, client)


async def _serpapi_search(
    query: str,
    source: str,
    max_results: int,
    client: Optional[httpx.AsyncClient],
) -> list[RawSearchResult]:
    """Call SerpAPI Google Search."""
    params = {
        "q": query,
        "api_key": SERPAPI_KEY,
        "engine": "google",
        "num": min(max_results, 100),
        "hl": "en",
    }
    _client = client or httpx.AsyncClient(timeout=30)
    try:
        resp = await _client.get("https://serpapi.com/search", params=params)
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in data.get("organic_results", []):
            results.append(RawSearchResult(
                title=item.get("title", ""),
                url=item.get("link", ""),
                description=item.get("snippet", ""),
                position=item.get("position"),
                source=source,
            ))
        return results
    finally:
        if not client:
            await _client.aclose()


async def _ddg_search(
    query: str,
    source: str,
    max_results: int,
    client: Optional[httpx.AsyncClient],
) -> list[RawSearchResult]:
    """DuckDuckGo HTML search — no API key required."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []

    _client = client or httpx.AsyncClient(timeout=30, follow_redirects=True, headers=HEADERS)
    results = []
    try:
        resp = await _client.post(DDG_SEARCH_URL, data={"q": query, "b": ""})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        for i, result_div in enumerate(soup.select(".result")):
            if i >= max_results:
                break
            title_tag = result_div.select_one(".result__title a")
            snippet_tag = result_div.select_one(".result__snippet")
            if not title_tag:
                continue
            title = title_tag.get_text(strip=True)
            url = title_tag.get("href", "")
            description = snippet_tag.get_text(strip=True) if snippet_tag else ""
            if url:
                results.append(RawSearchResult(
                    title=title,
                    url=url,
                    description=description,
                    position=i + 1,
                    source=source,
                ))
    except Exception:
        pass
    finally:
        if not client:
            await _client.aclose()

    return results


# ── Default search configs (mirrors n8n Google Sheets search strings) ──────────

DEFAULT_SEARCH_CONFIGS = [
    # General web — top job boards
    {"query": 'site:linkedin.com/jobs "senior marketing manager" "B2B" remote', "source": "linkedin"},
    {"query": 'site:linkedin.com/jobs "growth marketing" "SaaS" India remote', "source": "linkedin"},
    {"query": 'site:linkedin.com/jobs "head of marketing" "startup" India', "source": "linkedin"},
    {"query": 'site:linkedin.com/jobs "product marketing manager" B2B remote', "source": "linkedin"},
    {"query": 'site:linkedin.com/jobs "GTM strategy" "demand generation"', "source": "linkedin"},
    {"query": 'site:naukri.com "marketing manager" "B2B" "remote" "SaaS"', "source": "naukri"},
    {"query": 'site:naukri.com "growth marketing" "startup" Bangalore Mumbai remote', "source": "naukri"},
    {"query": '"senior marketing manager" "remote" "B2B SaaS" India site:instahyre.com OR site:wellfound.com', "source": "general"},
    {"query": '"VP marketing" OR "head of marketing" "B2B" India remote site:greenhouse.io OR site:lever.co', "source": "general"},
]
