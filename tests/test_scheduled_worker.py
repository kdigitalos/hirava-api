"""Scheduled maintenance runs inside the API (no external cron) and only one process runs each round."""
from sqlalchemy import text

from app.workers import scheduled


def test_round_runs_every_job_and_isolates_failures(api, monkeypatch):
    client, app, users, headers = api
    calls = []

    def fake_jobs(_app):
        def boom():
            raise RuntimeError("synthetic failure")
        return [("first", lambda: calls.append("first")), ("broken", boom), ("last", lambda: calls.append("last"))]

    monkeypatch.setattr(scheduled, "_jobs", fake_jobs)
    # A failing job is logged and skipped; the others still run.
    assert scheduled.run_once(app) == ["first", "last"] and calls == ["first", "last"]


def test_round_is_skipped_while_another_process_holds_the_lock(api, monkeypatch):
    client, app, users, headers = api
    monkeypatch.setattr(scheduled, "_jobs", lambda _app: [("job", lambda: None)])
    with app.state.engine.connect() as other:
        assert other.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": scheduled.LOCK_KEY}).scalar()
        assert scheduled.run_once(app) == []
        other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": scheduled.LOCK_KEY})
        other.commit()
    assert scheduled.run_once(app) == ["job"]


def test_real_jobs_are_wired(api):
    client, app, users, headers = api
    assert [name for name, _ in scheduled._jobs(app)] == ["notifications", "job changes", "candidate retention", "probation reminders"]
