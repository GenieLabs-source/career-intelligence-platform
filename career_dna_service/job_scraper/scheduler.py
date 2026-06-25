from __future__ import annotations

"""
APScheduler — runs the scraping pipeline every hour, same as the n8n Schedule Trigger.
"""

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .run_scrape import run_pipeline

logger = logging.getLogger("job_scraper.scheduler")
_scheduler: AsyncIOScheduler | None = None


async def _job():
    logger.info("Hourly scrape triggered")
    try:
        stats = await run_pipeline()
        logger.info("Scrape done: %s", stats)
    except Exception as exc:
        logger.error("Scrape failed: %s", exc)


def start_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        return
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(_job, "interval", hours=1, id="job_scraper_hourly")
    _scheduler.start()
    logger.info("Job scraper scheduler started (every 1 hour)")


def stop_scheduler() -> None:
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
