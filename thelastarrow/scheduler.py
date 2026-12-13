"""Nightly analytics scheduling with an owner kill-switch check."""

from __future__ import annotations

from collections.abc import Callable

from apscheduler.schedulers.background import BackgroundScheduler

from .orchestrator import KILL_SWITCH_ENV
import os


def create_scheduler(
    analytics_job: Callable[[], None],
    *,
    cron_hour: int = 2,
    cron_minute: int = 0,
) -> BackgroundScheduler:
    scheduler = BackgroundScheduler()

    def guarded_job():
        if os.getenv(KILL_SWITCH_ENV, "0").strip().lower() in {"1", "true", "yes", "on"}:
            return
        analytics_job()

    scheduler.add_job(
        guarded_job,
        "cron",
        hour=cron_hour,
        minute=cron_minute,
        id="nightly-youtube-analytics",
        replace_existing=True,
    )
    return scheduler
