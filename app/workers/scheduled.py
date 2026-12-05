"""Scheduled maintenance, every minute, inside the always-on API process.

Delivers queued notifications, applies scheduled promotions/transfers, erases candidates past retention and sends
probation reminders. With several API containers, a PostgreSQL advisory lock makes one of them do each round.
Every job is idempotent, so a missed or repeated round is harmless.
"""
import asyncio
import logging

from sqlalchemy import text

LOCK_KEY = 72_610_001  # arbitrary, fixed: "hirava scheduled maintenance"
log = logging.getLogger(__name__)


def _jobs(app):
    from app.modules.candidate_privacy.service import apply_scheduled as apply_retention
    from app.modules.job_changes.service import apply_scheduled as apply_job_changes
    from app.modules.workforce.imported_probation import reminders_job
    from app.workers.outbox import process_batch
    settings, sessions = app.state.settings, app.state.sessions
    return [
        ("notifications", lambda: process_batch(sessions, settings.customer_id, limit=50)),
        ("job changes", lambda: apply_job_changes(sessions, settings.customer_id)),
        ("candidate retention", lambda: apply_retention(sessions, settings)),
        ("probation reminders", lambda: reminders_job(sessions, settings.customer_id)),
    ]


def run_once(app):
    """One round, if no other process holds the lock. Returns the names of jobs that ran."""
    ran = []
    with app.state.engine.connect() as lock:
        if not lock.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_KEY}).scalar():
            return ran
        try:
            for name, job in _jobs(app):
                try:
                    job()
                    ran.append(name)
                except Exception:
                    log.warning("Scheduled job failed: %s; retrying next round", name)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_KEY})
            lock.commit()
    return ran


async def run_scheduled(app, stop, interval=60):
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_once, app)
        except Exception:
            log.warning("Scheduled maintenance round failed; retrying next interval")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
