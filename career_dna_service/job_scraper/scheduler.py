from __future__ import annotations

"""
APScheduler — runs the scraping pipeline every hour, same as the n8n Schedule Trigger.
"""

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ..ingestion.resume_jobs import cancel_recovery_tasks, run_scheduled_recovery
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


async def _resume_recovery_job():
    try:
        stats = await run_scheduled_recovery()
        if stats["started"] or stats["cleaned"] or stats["failed"]:
            logger.info("Resume ingest recovery: %s", stats)
    except Exception as exc:
        # The scheduler must survive a temporary graph/cache outage. Do not log
        # the exception message: a database driver can include query parameters,
        # and pending resume payloads are deliberately private.
        logger.warning(
            "Resume ingest recovery unavailable error_type=%s",
            type(exc).__name__,
        )


def start_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        return
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(_job, "interval", hours=1, id="job_scraper_hourly")
    _scheduler.add_job(
        _resume_recovery_job,
        "interval",
        seconds=30,
        id="resume_ingest_recovery",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    logger.info("Schedulers started (job scrape 1 hour, resume recovery 30 seconds)")


def stop_scheduler() -> None:
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    cancel_recovery_tasks()
