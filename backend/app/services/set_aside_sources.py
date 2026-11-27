"""Set-aside sources («fuentes apartadas»).

A source the relay set aside goes behind the others for a while, for every
device. It is never left out: with nothing else to try, it is still tried.
How long depends on why (``SET_ASIDE_SECONDS``):

- ``NO_DATA``: no byte in its whole start time. At once, for 10 minutes: a
  channel opened again soon after spent its start time on the sources that
  had sent nothing before reaching any it had not tried (16-11).
- ``LOOPING``: it jumped back in time (the viewer saw the same play again).
  At once, for 30 minutes: on 24-11 a source that had looped for 8 minutes
  was chosen again 5 minutes later.
- ``FAILURE``: a cut after it played, an engine refusal or error, an empty
  session, or leaving it for stutter. All weigh the same, and one is not
  enough: FAILURES_TO_SET_ASIDE of them within FAILURE_WINDOW_SECONDS set it
  aside for 30 minutes. The data so far (475 attempts) is too thin to weigh
  each kind on its own.

A shorter set-aside never cuts a longer one still running. The memory is
process-wide and bounded; at startup it is seeded from the ``stream_attempts``
table (``seed``), so a restart of the app does not forget it. Healthy-for-days
verdicts (``source_health``) are a different thing and live elsewhere.

The clock is injectable: monotonic seconds.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

FAILURE = 'failure'
NO_DATA = 'no_data'
LOOPING = 'looping'

SET_ASIDE_SECONDS = {
    NO_DATA: 600.0,
    LOOPING: 1800.0,
    # Once FAILURES_TO_SET_ASIDE failures fall within FAILURE_WINDOW_SECONDS.
    FAILURE: 1800.0,
}
FAILURES_TO_SET_ASIDE = 3
FAILURE_WINDOW_SECONDS = 600.0
# After a failure the relay tries the same source once more after this pause
# (5-10 s decided; a cut is often a moment of the engine, not the source).
RETRY_PAUSE_SECONDS = 7.0
# Rows older than this cannot hold a source aside any more.
SEED_WINDOW = timedelta(seconds=max(SET_ASIDE_SECONDS.values()) + FAILURE_WINDOW_SECONDS)
MAX_SOURCES = 4096

# What each stream_attempts outcome weighs. Not listed: nothing.
_OUTCOME_REASONS = {
    'no_data': NO_DATA,
    'jumpy': LOOPING,
    **{outcome: FAILURE for outcome in ('stall', 'ended', 'early_death', 'empty_session', 'engine_refused',
                                        'engine_unavailable', 'upstream_error', 'stutter')},
}


def reason_for_outcome(outcome: str) -> Optional[str]:
    """What an attempt that ended with ``outcome`` weighs against its source."""
    return _OUTCOME_REASONS.get(outcome)


class SetAsideSources:
    """Which sources the relay keeps behind the others, and until when."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, retry_pause: float = RETRY_PAUSE_SECONDS):
        self._clock = clock
        #: The relay's pause before trying a failed source again.
        self.retry_pause = retry_pause
        self._lock = threading.Lock()
        self._until: OrderedDict[str, float] = OrderedDict()
        self._failures: OrderedDict[str, deque] = OrderedDict()

    def record(self, source_id: str, reason: str, *, ago: float = 0.0) -> bool:
        """Note that ``source_id`` failed for ``reason`` (``ago`` seconds
        before now) and say whether it is set aside now."""
        with self._lock:
            now = self._clock()
            at = now - ago
            duration = None
            if reason == FAILURE:
                times = self._failures.setdefault(source_id, deque())
                times.append(at)
                while times and times[0] < at - FAILURE_WINDOW_SECONDS:
                    times.popleft()
                self._failures.move_to_end(source_id)
                if len(times) >= FAILURES_TO_SET_ASIDE:
                    times.clear()
                    duration = SET_ASIDE_SECONDS[FAILURE]
            else:
                duration = SET_ASIDE_SECONDS[reason]
            if duration is not None:
                until = max(at + duration, self._until.get(source_id, float('-inf')))
                self._until[source_id] = until
                self._until.move_to_end(source_id)
            for memory in (self._until, self._failures):
                while len(memory) > MAX_SOURCES:
                    memory.popitem(last=False)
            return self._until.get(source_id, float('-inf')) > now

    def is_set_aside(self, source_id: str) -> bool:
        with self._lock:
            return self._until.get(source_id, float('-inf')) > self._clock()

    def order(self, source_ids: Iterable[str]) -> list[str]:
        """``source_ids`` with the set-aside ones behind the others, those
        back sooner first; the others keep their order."""
        with self._lock:
            now = self._clock()
            for cid in [cid for cid, until in self._until.items() if until <= now]:
                del self._until[cid]
            until = dict(self._until)
        ids = list(source_ids)
        return sorted(ids, key=lambda cid: (cid in until, until.get(cid, 0.0)))

    def seed(self, attempts: Iterable[tuple[str, str, float, datetime]], now: datetime) -> int:
        """Replay recent attempts (content id, outcome, seconds played, start
        time in UTC). A row whose start is ahead of ``now`` was written by a
        clock that ran ahead and is ignored. Returns how many counted."""
        counted = 0
        rows = []
        for content_id, outcome, seconds, created_at in attempts:
            reason = reason_for_outcome(outcome)
            if reason is None or created_at is None:
                continue
            start = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            if start > now:
                continue
            ended = start + timedelta(seconds=max(0.0, float(seconds or 0.0)))
            rows.append((min(ended, now), content_id, reason))
        for ended, content_id, reason in sorted(rows):
            self.record(content_id, reason, ago=(now - ended).total_seconds())
            counted += 1
        return counted

    def clear(self) -> None:
        with self._lock:
            self._until.clear()
            self._failures.clear()


#: The process-wide memory the relay and the candidate readers share.
set_aside_sources = SetAsideSources()


def seed_from_history(session_factory: Callable, sources: SetAsideSources = set_aside_sources,
                      now: Optional[datetime] = None) -> int:
    """Seed ``sources`` from the last SEED_WINDOW of ``stream_attempts``."""
    from app.models.stream_attempts import StreamAttempt
    now = now or datetime.now(timezone.utc)
    db = session_factory()
    try:
        rows = (db.query(StreamAttempt.content_id, StreamAttempt.outcome, StreamAttempt.seconds,
                         StreamAttempt.created_at)
                .filter(StreamAttempt.created_at >= now - SEED_WINDOW, StreamAttempt.created_at <= now).all())
    finally:
        db.close()
    counted = sources.seed(rows, now)
    logger.info('Set-aside sources seeded from %d recent attempts', counted)
    return counted
