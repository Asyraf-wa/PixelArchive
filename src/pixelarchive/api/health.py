from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel
from sqlalchemy import func, select, text

from pixelarchive import __version__
from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Job, JobStatus

router = APIRouter(tags=["system"])


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    database: Literal["ok", "error"]
    database_backend: str
    storage_backend: str
    jobs_queued: int | None = None


@router.get("/health", response_model=Health)
def health(state: StateDep, session: SessionDep, response: Response) -> Health:
    queued: int | None = None
    try:
        session.execute(text("SELECT 1"))
        queued = session.scalar(
            select(func.count()).select_from(Job).where(Job.status == JobStatus.QUEUED)
        )
        db_ok = True
    except Exception:
        db_ok = False
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Health(
        status="ok" if db_ok else "degraded",
        version=__version__,
        database="ok" if db_ok else "error",
        database_backend=state.engine.dialect.name,
        storage_backend=state.settings.storage.backend,
        jobs_queued=queued,
    )
