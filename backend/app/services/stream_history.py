"""Per-source playback history: what the tuner relay saw when clients played a
source, and the ranking the relay derives from it.

The relay reports how each attempt ended through
``tuner_playback_service.set_outcome_recorder``. Writes go through a single
background thread so a slow SQLite write never delays playback, and a failing
write only loses that row.

Ranking is rule based and deliberately small:

* each attempt counts with a weight that halves every ``HALF_LIFE_DAYS``;
* an attempt that played scores 1 (``ok``), less if the source ended or
  stalled after playing, 0 if it never played; engine outages say nothing
  about the source and are ignored;
* an attempt that played counts as more evidence the longer it played (one
  more attempt's worth per 30 minutes, up to three);
* the list a source came from is the prior: the share of that list's active
  sources the last check found online;
* a source is *demoted* (tried after every other candidate, never dropped)
  when no list has published it for ``STALE_DAYS``, when its own recent
  history is clearly bad, or when it has no history of its own and its list
  is almost entirely offline.

Hiding (``unusable_ids``) does not look at lists: a source is hidden when
``source_health.discarded`` says so or its own history is clearly bad.
"""
from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, Optional

from app.services.source_health import FUTURE_TOLERANCE, discarded, viewing_counts

logger = logging.getLogger(__name__)

HALF_LIFE_DAYS = 7.0
HISTORY_DAYS = 60
RETENTION_DAYS = 180
STALE_DAYS = 14
PRIOR_STRENGTH = 2.0
# A list with at least this many active sources and fewer than this share
# online is "mostly dead".
DEAD_LIST_MIN_SOURCES = 10
DEAD_LIST_SHARE = 0.2
# Own history: at least this much (decayed) evidence and a score below this.
BAD_EVIDENCE = 2.0
BAD_SCORE = 0.25
PRUNE_EVERY = 500
# One «bad audio» report only sends a source back; it hides it from this many on
# (04-11: «si la misma fuente se marca varias veces»).
BAD_AUDIO_REPORTS_TO_HIDE = 2
# A row written with a clock that ran ahead (a box switched on before its clock
# synchronised) is ignored instead of counting as the most recent attempt
# (``source_health.FUTURE_TOLERANCE``).
# An attempt that played counts as more evidence the longer it played: one more
# attempt's worth per PLAYED_SECONDS_PER_ATTEMPT, up to MAX_PLAYED_WEIGHT.
PLAYED_SECONDS_PER_ATTEMPT = 1800.0
MAX_PLAYED_WEIGHT = 3.0

OUTCOME_VALUE = {
    'ok': 1.0,
    'ended': 0.5,
    'stall': 0.3,
    # Played, but its clock kept going back: the viewer saw the same play
    # again and again. Low, and weighted by how long it was watched.
    'jumpy': 0.1,
    # Played, but kept stepping ahead: the picture stopped and jumped (25-11).
    'stutter': 0.1,
    # The viewer said the audio was wrong (03-11: radio commentary over the
    # match): it played, but not what they wanted. Weighted by how long it was
    # watched, like jumpy.
    'bad_audio': 0.0,
    'early_death': 0.0,
    'no_data': 0.0,
    'empty_session': 0.0,
    'engine_refused': 0.0,
    'upstream_error': 0.0,
    # Not about the source.
    'engine_unavailable': None,
    # A GET that handed its opening to a newer one (Kodi's second GET): the
    # viewing is recorded once, by the GET that took over.
    'handover': None,
}


@dataclass(frozen=True)
class SourceScore:
    score: float
    evidence: float
    demoted: bool


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def bad_history(score: float, evidence: float) -> bool:
    """Its own recent playback is clearly bad."""
    return evidence >= BAD_EVIDENCE and score < BAD_SCORE


def score_sources(streams: Iterable, attempts, list_health: Dict[str, tuple[int, int]],
                  now: datetime) -> Dict[str, SourceScore]:
    """Pure ranking: ``streams`` are rows with ``id``, ``source_url`` and
    ``last_seen``; ``attempts`` are (content_id, outcome, seconds, created_at)."""
    weighted: Dict[str, list[float]] = {}
    for content_id, outcome, seconds, created_at in attempts:
        value = OUTCOME_VALUE.get(outcome)
        if value is None or _aware(created_at) > now + FUTURE_TOLERANCE:
            continue
        age_days = max(0.0, (now - _aware(created_at)).total_seconds() / 86400)
        weight = 0.5 ** (age_days / HALF_LIFE_DAYS)
        if value > 0 or outcome == 'bad_audio':
            weight *= min(MAX_PLAYED_WEIGHT, 1.0 + max(0.0, seconds or 0.0) / PLAYED_SECONDS_PER_ATTEMPT)
        total = weighted.setdefault(content_id.lower(), [0.0, 0.0])
        total[0] += weight * value
        total[1] += weight
    scores: Dict[str, SourceScore] = {}
    for stream in streams:
        cid = stream.id.lower()
        size, online = list_health.get(getattr(stream, 'source_url', None) or '', (0, 0))
        prior = min(0.95, max(0.05, online / size)) if size else 0.5
        good, evidence = weighted.get(cid, (0.0, 0.0))
        score = (PRIOR_STRENGTH * prior + good) / (PRIOR_STRENGTH + evidence)
        last_seen = getattr(stream, 'last_seen', None)
        # A last_seen in the future is unknown, not fresh: it neither demotes nor
        # protects the source.
        stale = (last_seen is not None and _aware(last_seen) <= now + FUTURE_TOLERANCE
                 and now - _aware(last_seen) > timedelta(days=STALE_DAYS))
        bad = bad_history(score, evidence)
        dead_list = (evidence == 0.0 and size >= DEAD_LIST_MIN_SOURCES and online / size < DEAD_LIST_SHARE)
        scores[cid] = SourceScore(score=score, evidence=evidence, demoted=stale or bad or dead_list)
    return scores


def scores_for(db, streams, now: Optional[datetime] = None) -> Dict[str, SourceScore]:
    from app.repositories.stream_attempt_repository import StreamAttemptRepository
    now = now or datetime.now(timezone.utc)
    streams = list(streams)
    repo = StreamAttemptRepository(db)
    attempts = repo.attempts_since((s.id for s in streams), now - timedelta(days=HISTORY_DAYS))
    health = repo.list_health(getattr(s, 'source_url', None) for s in streams)
    return score_sources(streams, attempts, health, now)


def unusable_ids(db, streams, now: Optional[datetime] = None) -> set[str]:
    """Sources with no useful prospect: discarded (see ``discarded``), or their
    own recent playback history is clearly bad.

    Which lists still publish a source does not count: a list that goes away
    or drops a source changes nothing. Used by the playlist's and the tuner's
    ``hide_unusable`` option; a source becomes usable again as soon as a check
    finds media or the relay plays it."""
    from app.repositories.stream_attempt_repository import StreamAttemptRepository
    now = now or datetime.now(timezone.utc)
    streams = list(streams)
    repo = StreamAttemptRepository(db)
    attempts = repo.attempts_since((s.id for s in streams), now - timedelta(days=HISTORY_DAYS))
    reports: Dict[str, int] = {}
    for content_id, outcome, _seconds, _created in attempts:
        if outcome == 'bad_audio':
            reports[content_id.lower()] = reports.get(content_id.lower(), 0) + 1
    # Below the report threshold, a report does not count towards hiding.
    attempts = [a for a in attempts
                if a[1] != 'bad_audio' or reports.get(a[0].lower(), 0) >= BAD_AUDIO_REPORTS_TO_HIDE]
    health = repo.list_health(getattr(s, 'source_url', None) for s in streams)
    scores = score_sources(streams, attempts, health, now)
    unusable = set()
    for stream in streams:
        cid = stream.id.lower()
        past = scores.get(cid)
        bad = past is not None and bad_history(past.score, past.evidence)
        if bad or discarded(stream, now):
            unusable.add(cid)
    return unusable


class StreamHistoryRecorder:
    """Queues outcomes from the relay and writes them on one daemon thread."""

    def __init__(self, session_factory: Callable, clock: Callable[[], datetime] | None = None):
        self._session_factory = session_factory
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._queue: queue.Queue = queue.Queue(maxsize=10000)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._written = 0
        # Row written by an attempt's checkpoints, until its final outcome
        # (only touched by the writer thread).
        self._rows: dict = {}

    def record(self, content_id: str, tv_channel_id: int | None, outcome: str, *, seconds: float,
               peers: int | None = None, speed_down: int | None = None, attempt: object = None,
               final: bool = True) -> None:
        self._ensure_started()
        try:
            self._queue.put_nowait((content_id, tv_channel_id, outcome, seconds, peers, speed_down, self._clock(),
                                    attempt, final))
        except queue.Full:
            logger.warning('Stream history queue full; dropped outcome %s for %s', outcome, content_id)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until every queued outcome is written (tests and shutdown)."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        done.wait(timeout)

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name='stream-history', daemon=True)
                self._thread.start()

    def _run(self) -> None:
        from app.repositories.stream_attempt_repository import StreamAttemptRepository
        while True:
            item = self._queue.get()
            try:
                content_id, tv_channel_id, outcome, seconds, peers, speed_down, at, attempt, final = item
                db = self._session_factory()
                try:
                    repo = StreamAttemptRepository(db)
                    if viewing_counts(outcome, seconds):
                        # Sources are kept for working, not for being published.
                        from app.repositories.channel_repository import ChannelRepository
                        ChannelRepository(db).record_viewing(content_id, outcome, seconds, at, final=final)
                    row_id = self._rows.pop(attempt, None) if final else self._rows.get(attempt)
                    if row_id is not None and repo.update(row_id, outcome, seconds=seconds) is not None:
                        continue
                    row = repo.add(content_id, tv_channel_id, outcome, seconds=seconds, peers=peers,
                                   speed_down=speed_down, created_at=at)
                    if attempt is not None and not final:
                        self._rows[attempt] = row.id
                    self._written += 1
                    if self._written % PRUNE_EVERY == 0:
                        repo.prune(at - timedelta(days=RETENTION_DAYS))
                finally:
                    db.close()
            except Exception:  # noqa: BLE001 - history must never affect playback
                logger.exception('Stream history write failed')
            finally:
                self._queue.task_done()


_recorder: StreamHistoryRecorder | None = None


def install() -> StreamHistoryRecorder:
    """Connect the relay's outcome hook to the history store."""
    global _recorder
    from app.config.database import SessionLocal
    from app.services.tuner_playback_service import set_outcome_recorder
    if _recorder is None:
        _recorder = StreamHistoryRecorder(SessionLocal)
    set_outcome_recorder(_recorder.record)
    return _recorder


# When an attempt is recorded: the relay queues its outcome when it ends, or,
# once it has played CHECKPOINT_SECONDS (tuner_playback_service), at its first
# checkpoint, and rewrites that row later. So ``created_at`` is about the end
# of a short attempt and about CHECKPOINT_SECONDS after the start of a long one.
RECORDED_AT_CHECKPOINT_SECONDS = 30.0


def attempt_ended_at(created_at: datetime, seconds: float) -> datetime:
    """About when an attempt ended, from its row (see RECORDED_AT_CHECKPOINT_SECONDS)."""
    played = max(0.0, float(seconds or 0.0))
    if played >= RECORDED_AT_CHECKPOINT_SECONDS:
        played -= RECORDED_AT_CHECKPOINT_SECONDS
    else:
        played = 0.0
    return _aware(created_at) + timedelta(seconds=played)


# «Última fuente buena»: the next opening of a channel starts with the source
# last watched well on it (Óscar, 27-11).
LAST_GOOD_OUTCOMES = ('ok', 'handover')
LAST_GOOD_MIN_SECONDS = 120.0
LAST_GOOD_HOURS = 6.0
# A viewing that ended within LAST_GOOD_HOURS may have been recorded this long before.
_LONGEST_VIEWING = timedelta(hours=24)


def last_good_source(db, content_ids: Iterable[str], now: Optional[datetime] = None) -> Optional[str]:
    """Of ``content_ids`` (one channel's sources), the source of the most
    recent good viewing: an outcome in LAST_GOOD_OUTCOMES, at least
    LAST_GOOD_MIN_SECONDS, ended within LAST_GOOD_HOURS; unless that same
    source failed since (a cut, a stutter, a report, silence). A short look at
    it since keeps it, and other sources' attempts do not matter (Óscar,
    30-11). An engine that was down says nothing about the sources and is
    skipped.

    The channel is the caller's list of sources, not the row's
    ``tv_channel_id``: an attempt through ``/tuner/stream/<id>.ts`` is written
    with no channel and counts. A row recorded after ``now`` was written by a
    clock that ran ahead and is ignored."""
    from app.models.stream_attempts import StreamAttempt
    ids = sorted({cid.lower() for cid in content_ids})
    if not ids:
        return None
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=LAST_GOOD_HOURS)
    rows = (db.query(StreamAttempt.content_id, StreamAttempt.outcome, StreamAttempt.seconds,
                     StreamAttempt.created_at)
            .filter(StreamAttempt.content_id.in_(ids), StreamAttempt.outcome != 'engine_unavailable',
                    StreamAttempt.created_at >= since - _LONGEST_VIEWING,
                    StreamAttempt.created_at <= now).all())
    # Each source's attempts, newest first, and its newest good viewing.
    attempts: dict = {}
    for content_id, outcome, seconds, created_at in rows:
        if _aware(created_at) > now:
            continue
        ended = min(attempt_ended_at(created_at, seconds), now)
        attempts.setdefault(content_id.lower(), []).append((ended, outcome, float(seconds or 0.0)))
    best = None
    for content_id, history in attempts.items():
        history.sort(reverse=True)
        good = [ended for ended, outcome, seconds in history
                if outcome in LAST_GOOD_OUTCOMES and seconds >= LAST_GOOD_MIN_SECONDS and ended >= since]
        if not good:
            continue
        # Failed since its good viewing: a short look that did not fail keeps it.
        if any(ended > good[0] and outcome not in LAST_GOOD_OUTCOMES for ended, outcome, _ in history):
            continue
        if best is None or good[0] > best[0]:
            best = (good[0], content_id)
    return best[1] if best else None
