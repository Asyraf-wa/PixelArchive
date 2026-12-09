from datetime import UTC, datetime


def utcnow() -> datetime:
    """Timezone-aware current time in UTC. All stored times are UTC."""
    return datetime.now(UTC)
