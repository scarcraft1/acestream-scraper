"""Set-aside sources («fuentes apartadas»).

A source the relay set aside goes behind the others for a while, for every
device. It is never left out: with nothing else to try, it is still tried.
How long depends on why (``SET_ASIDE_SECONDS``):

- ``NO_DATA``: no byte in its whole start time. At once, for 10 minutes: a
  channel opened again soon after spent its start time on the sources that
  had sent nothing before reaching any it had not tried (16-11).
- ``LOOPING``: it jumped back in time (the viewer saw the same play again),
  or its clock kept changing base (``clock_flapping``, 10-12).
  At once, for 30 minutes: on 24-11 a source that had looped for 8 minutes
  was chosen again 5 minutes later.
- ``FAILURE``: a cut after it played, an engine refusal or stream error, an
  empty session, or leaving it for stutter. An engine that is down
  (engine_unavailable) says nothing about the source and is not noted. All weigh the same, and one is not
  enough: FAILURES_TO_SET_ASIDE of them within FAILURE_WINDOW_SECONDS set it
  aside for 30 minutes. The data so far (475 attempts) is too thin to weigh
  each kind on its own.

A shorter set-aside never cuts a longer one still running. The memory is
process-wide and bounded; at startup it is seeded from the ``stream_attempts``
table (``seed``), so a restart of the app does not forget it. Source ids are
kept lowercased, as that table stores them. Healthy-for-days
verdicts (``source_health``) are a different thing and live elsewhere.

The clock is injectable: monotonic seconds.
"""
from __future__ import annotations

import bisect
import logging
import threading
import time
from collections import OrderedDict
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
                                        'upstream_error', 'stutter')},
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
        # Failure times of each source, sorted: seeding may add older ones
        # after live ones.
        self._failures: OrderedDict[str, list[float]] = OrderedDict()

    def _three_within_the_window(self, times: list[float], at: float) -> float | None:
        """The time of the last of FAILURES_TO_SET_ASIDE failures around ``at``
        that fit in FAILURE_WINDOW_SECONDS, removing them; None if none do."""
        i = bisect.bisect_left(times, at)
        n = FAILURES_TO_SET_ASIDE
        for start in range(max(0, i - n + 1), min(i, len(times) - n) + 1):
            if times[start + n - 1] - times[start] <= FAILURE_WINDOW_SECONDS:
                last = times[start + n - 1]
                del times[start:start + n]
                return last
        return None

    def record(self, source_id: str, reason: str, *, ago: float = 0.0) -> bool:
        """Note that ``source_id`` failed for ``reason`` (``ago`` seconds
        before now) and say whether THIS failure set it aside (a source that
        already was aside and failed once more says False)."""
        source_id = source_id.lower()
        with self._lock:
            now = self._clock()
            at = now - ago
            since = None
            duration = SET_ASIDE_SECONDS[reason]
            if reason == FAILURE:
                times = self._failures.setdefault(source_id, [])
                bisect.insort(times, at)
                since = self._three_within_the_window(times, at)
                # Older ones can no longer make a set-aside that lasts until now.
                del times[:bisect.bisect_left(times, now - duration - FAILURE_WINDOW_SECONDS)]
                self._failures.move_to_end(source_id)
            else:
                since = at
            set_now = since is not None and since + duration > now
            if set_now:
                self._until[source_id] = max(since + duration, self._until.get(source_id, float('-inf')))
                self._until.move_to_end(source_id)
            for memory in (self._until, self._failures):
                while len(memory) > MAX_SOURCES:
                    memory.popitem(last=False)
            return set_now

    def is_set_aside(self, source_id: str) -> bool:
        with self._lock:
            return self._until.get(source_id.lower(), float('-inf')) > self._clock()

    def order(self, source_ids: Iterable[str]) -> list[str]:
        """``source_ids`` with the set-aside ones behind the others, those
        back sooner first; the others keep their order."""
        with self._lock:
            now = self._clock()
            for cid in [cid for cid, until in self._until.items() if until <= now]:
                del self._until[cid]
            until = dict(self._until)
        ids = list(source_ids)
        return sorted(ids, key=lambda cid: (cid.lower() in until, until.get(cid.lower(), 0.0)))

    def seed(self, attempts: Iterable[tuple[str, str, float, datetime]], now: datetime) -> int:
        """Replay recent attempts (content id, outcome, seconds played, when
        it was recorded in UTC: ``stream_attempts.created_at``, see
        ``stream_history.attempt_ended_at``). A row recorded after ``now`` was
        written by a clock that ran ahead and is ignored. Returns how many
        counted."""
        from app.services.stream_history import attempt_ended_at
        counted = 0
        rows = []
        for content_id, outcome, seconds, created_at in attempts:
            reason = reason_for_outcome(outcome)
            if reason is None or created_at is None:
                continue
            recorded = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            if recorded > now:
                continue
            rows.append((min(attempt_ended_at(recorded, seconds), now), content_id, reason))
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
    """Seed ``sources`` from the attempts recorded in the last SEED_WINDOW
    (a long viewing recorded earlier ended as a good one or a cut that the
    window's others cannot make three of)."""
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
