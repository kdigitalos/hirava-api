"""Pipeline stage changes owned by the offer workflow."""
from datetime import datetime, timezone

from sqlalchemy import select

from app.agents.tracking import activity
from app.modules.recruiting.public_intake import pipeline_table


def candidate_row(db, candidate_id, lock=False):
    table = pipeline_table(db)
    query = select(table).where(table.c.id == candidate_id)
    return table, db.execute(query.with_for_update() if lock else query).mappings().first()


def mark_stage(db, actor_id, customer_id, candidate_id, stage):
    """Set Offered, Hired or back to Selected, recording the change like a recruiter's stage move."""
    table, row = candidate_row(db, candidate_id, lock=True)
    before = row["status"] or "Unassessed"
    if before == stage:
        return
    db.execute(table.update().where(table.c.id == candidate_id).values(
        status=stage, updated_by=actor_id, updated_at=datetime.now(timezone.utc)))
    activity(db, customer_id, actor_id, "stage_changed", candidate_id, row["job_opening_id"], before, stage)


def profile(row):
    fields = row["object"] if isinstance(row["object"], list) else []
    return {item.get("name"): item.get("value") for item in fields if isinstance(item, dict)}
