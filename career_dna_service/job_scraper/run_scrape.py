from __future__ import annotations

"""
Core scraping pipeline — runs one full cycle:
  1. Load search configs from DB
  2. For each query: search → parse → dedup → extract contact → score → store

Called by the scheduler and by the /jobs/scrape endpoint.
"""

import asyncio
import logging

import httpx

from .scraper import search_jobs
from .parser import parse_result
from .contact_extractor import extract_contact
from .scorer import score_job
from .storage import get_search_configs, get_existing_keys, upsert_job, init_tables

logger = logging.getLogger("job_scraper")


async def run_pipeline(
    source: str | None = None,
    career_dna: dict | None = None,
) -> dict:
    """Run a full scraping pipeline. Returns summary stats."""
    await init_tables()

    configs = await get_search_configs(source=source)
    if not configs:
        return {"searched": 0, "found": 0, "new": 0, "skipped": 0}

    existing_keys = await get_existing_keys()

    searched = 0
    found = 0
    new_count = 0
    skipped = 0

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for config in configs:
            query = config["query"]
            src = config["source"]
            logger.info("Searching: %s [%s]", query, src)

            try:
                raw_results = await search_jobs(query, src, max_results=100, client=client)
                searched += 1
                found += len(raw_results)

                for raw in raw_results:
                    job = parse_result(raw)
                    if not job:
                        continue

                    # Dedup
                    if job.job_key in existing_keys:
                        skipped += 1
                        continue

                    # Extract contact info from description
                    contact = extract_contact(job)

                    # Score against career DNA
                    scored = score_job(job, career_dna or {}, contact)

                    # Store
                    job_data = scored.model_dump()
                    if scored.contact:
                        job_data["contact_email"] = scored.contact.contact_email
                        job_data["recruiter_name"] = scored.contact.recruiter_name
                        job_data["recruiter_title"] = scored.contact.recruiter_title

                    inserted = await upsert_job(job_data)
                    if inserted:
                        new_count += 1
                        existing_keys.add(job.job_key)
                    else:
                        skipped += 1

                # Small delay between queries to be respectful
                await asyncio.sleep(2)

            except Exception as exc:
                logger.warning("Query failed [%s]: %s", query, exc)

    logger.info("Pipeline complete: searched=%d found=%d new=%d skipped=%d",
                searched, found, new_count, skipped)
    return {"searched": searched, "found": found, "new": new_count, "skipped": skipped}
