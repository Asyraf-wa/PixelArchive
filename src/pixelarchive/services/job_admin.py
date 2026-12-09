"""Inspecting and retrying jobs from the UI."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Job, JobStatus
from pixelarchive.services import audit
from pixelarchive.timeutil import utcnow


def recent_jobs(s: Session, *, problems_only: bool = False, limit: int = 50) -> list[Job]:
    q = select(Job)
    if problems_only:
        q = q.where(Job.status.in_([JobStatus.FAILED, JobStatus.DEAD]))
    return list(s.scalars(q.order_by(Job.id.desc()).limit(limit)))


def retry(s: Session, job_ids: list[uuid.UUID], *, actor: str) -> int:
    jobs = s.scalars(
        select(Job).where(Job.id.in_(job_ids), Job.status.in_([JobStatus.FAILED, JobStatus.DEAD]))
    ).all()
    for job in jobs:
        job.status, job.attempts, job.run_after, job.locked_by = JobStatus.QUEUED, 0, utcnow(), None
        audit.record(
            s,
            actor=actor,
            action="job.retry",
            entity="job",
            entity_id=job.id,
            after={"kind": job.kind},
        )
    return len(jobs)


def dead_job_ids(s: Session) -> list[uuid.UUID]:
    return list(s.scalars(select(Job.id).where(Job.status == JobStatus.DEAD)))
