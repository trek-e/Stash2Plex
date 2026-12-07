"""In-memory ring buffer tracking unmatched media ("gaps") during match requests."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone

from pydantic import BaseModel


class GapRecord(BaseModel):
    """A single recorded unmatched-media gap."""

    timestamp: str
    title: str = ""
    filename: str = ""
    guid: str = ""
    reason: str = ""


class GapTracker:
    """Bounded FIFO/ring-buffer tracker for unmatched media gaps."""

    def __init__(self, limit: int = 500) -> None:
        self._limit = limit
        self._gaps: deque[GapRecord] = deque(maxlen=limit)

    def record(
        self,
        title: str = "",
        filename: str = "",
        guid: str = "",
        reason: str = "",
    ) -> GapRecord:
        """Record a new gap entry and return it."""
        entry = GapRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            title=title,
            filename=filename,
            guid=guid,
            reason=reason,
        )
        self._gaps.append(entry)
        return entry

    def list_gaps(self, limit: int | None = None) -> list[GapRecord]:
        """Return recorded gaps (most recent first), optionally capped by limit."""
        items = list(reversed(self._gaps))
        if limit is not None:
            return items[: max(0, limit)]
        return items

    def count(self) -> int:
        """Return the number of currently stored gap records."""
        return len(self._gaps)

    def clear(self) -> int:
        """Clear all gap records and return how many were removed."""
        cleared = len(self._gaps)
        self._gaps.clear()
        return cleared
