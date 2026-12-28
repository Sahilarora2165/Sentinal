import fcntl
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

_PROVIDER_ZONE = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class QuotaLimits:
    requests_per_minute: int
    input_tokens_per_minute: int
    requests_per_day: int

    @property
    def configured(self) -> bool:
        return (
            min(
                self.requests_per_minute,
                self.input_tokens_per_minute,
                self.requests_per_day,
            )
            > 0
        )


class QuotaLedgerBusy(Exception):
    pass


def quota_day(now: float) -> tuple[float, float]:
    day = datetime.fromtimestamp(now, _PROVIDER_ZONE).date()
    start = datetime.combine(day, time.min, _PROVIDER_ZONE)
    reset = datetime.combine(day + timedelta(days=1), time.min, _PROVIDER_ZONE)
    return start.timestamp(), reset.timestamp()


class GeminiQuota:
    """Reserve quota durably before sending requests for one Gemini project."""

    def __init__(self, path: Path, limits: QuotaLimits):
        self.path = path
        self.limits = limits

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.with_suffix(self.path.suffix + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise QuotaLedgerBusy from None
            yield

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS reservation "
                "(reserved_at REAL NOT NULL, estimated_tokens INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS cooldown "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), retry_at REAL NOT NULL)"
            )
            yield db

    def reserve(self, now: float, estimated_tokens: int) -> float | None:
        """Return the next eligible epoch time when the request cannot be reserved."""
        day_start, day_reset = quota_day(now)
        minute_start = now - 60
        with self._transaction() as db:
            db.execute(
                "DELETE FROM reservation WHERE reserved_at < ?",
                (min(day_start, minute_start),),
            )
            today = db.execute(
                "SELECT COUNT(*) FROM reservation WHERE reserved_at >= ?", (day_start,)
            ).fetchone()[0]
            cooldown = db.execute(
                "SELECT retry_at FROM cooldown WHERE id = 1"
            ).fetchone()
            blocked_until = cooldown[0] if cooldown else now
            if today >= self.limits.requests_per_day:
                return max(day_reset, blocked_until)

            minute = db.execute(
                "SELECT reserved_at, estimated_tokens FROM reservation "
                "WHERE reserved_at > ? ORDER BY reserved_at",
                (minute_start,),
            ).fetchall()
            count = len(minute)
            tokens = sum(row[1] for row in minute) + estimated_tokens
            for reserved_at, estimated in minute:
                if (
                    count < self.limits.requests_per_minute
                    and tokens <= self.limits.input_tokens_per_minute
                ):
                    break
                blocked_until = max(blocked_until, reserved_at + 60)
                count -= 1
                tokens -= estimated
            if blocked_until > now:
                return blocked_until

            db.execute(
                "INSERT INTO reservation (reserved_at, estimated_tokens) VALUES (?, ?)",
                (now, estimated_tokens),
            )
            return None

    def defer_until(self, retry_at: float) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO cooldown (id, retry_at) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET retry_at = MAX(retry_at, excluded.retry_at)",
                (retry_at,),
            )
