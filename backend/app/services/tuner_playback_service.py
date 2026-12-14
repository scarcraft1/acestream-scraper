"""Bounded source selection with opt-in experimental transcoding recovery."""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import asyncio
import logging
import time
from typing import AsyncIterator, Awaitable, Callable, Collection

import anyio
import httpx

from app.services.engine_client import EngineClient, EngineRefusedError, EngineUnavailableError
from app.services.source_reader import Attempt, EngineReader, HttpReader, SourceReader, SourceReaders
from app.services.stream_relay import (EngineStreamError, RelayInfo, RelayRegistry, WarmSessionEmpty, relay_engine_stream,
                                       relay_registry)
from app.services.tuner_remux import remux_source, compatible_audio_source
from app.services.tuner_http_source import relay_http_stream
from app.services import source_silence
from app.services.attempt_end import AttemptFacts, end_of_attempt
from app.services.set_aside_sources import SetAsideSources, set_aside_sources
from app.services.viewing_record import CHECKPOINT_SECONDS, is_viewer_report, reported, stored_set_aside
from app.services.ts_clock import ClockWatch, SourceLooping, watch_clock
from app.services.ts_nulls import drop_null_packets

STARTUP_BUDGET_SECONDS = 45.0
ATTEMPT_SECONDS = 15.0
# Kodi opens a channel with two GETs and closes the first one; the engine
# session outlives a closed client this long, so the second GET finds the
# source still running instead of starting it cold (measured: 1.8 s more on
# an amd64 bench, 3.2 s on an ARM box). 10 s, not 5 (02-12): Kodi opened
# the channel again 7.1 s and 8.4 s after closing it.
STOP_LINGER_SECONDS = 10.0
# An engine session that ends with no byte at all this soon is retried once
# before the source counts as failed. Seen with Kodi (intermittent): its
# second GET joined a source whose first reader had just left, the engine
# answered 200 and closed at once, and with a single source the channel
# failed. Only when no other candidate is left: otherwise the next source
# goes first.
EMPTY_START_RETRY_SECONDS = 3.0
# A warm session that is empty again on that retry is asked once more with a
# new pid, after this pause (13-12, the box: three openings in one day where
# the parked session answered empty twice in a row to Kodi's third GET, the
# channel dropped the source, its other sources were dead, and the same
# source played when opened by hand a minute later). If that is empty too,
# the source is tried once more after the others instead of being dropped.
# 14-12, the box (Kodi's guide, 2 of 3 openings): the retry that came back
# empty had already taken a new pid, so this applies to the source the GET
# resumed from too, not only to a warm session.
EMPTY_COLD_RETRY_PAUSE = 3.0
# Sources tried only because the others ran out (a recent check marked them
# offline, or they were not reached) are most likely dead: a shorter wait each.
LAST_RESORT_SECONDS = 10.0
# And at most this many of them (Óscar, 02-11): on the box most channels have
# none or one left by then, but the football ones keep up to 38, which at
# 10 s each was minutes of waiting card.
LAST_RESORT_LIMIT = 3
logger = logging.getLogger(__name__)

# Which sources go behind the others, and for how long, is the set-aside
# memory's (set_aside_sources); how an attempt ended is attempt_end's.


# How each attempt at a source ended, for per-source statistics (outcomes:
# attempt_end); `seconds` is how long it played, `handover` a GET whose
# opening a newer one took over.
_outcome_recorder: Callable[..., None] | None = None


def set_outcome_recorder(recorder: Callable[..., None] | None) -> None:
    global _outcome_recorder
    _outcome_recorder = recorder


def record_outcome(content_id: str, tv_channel_id: int | None, outcome: str, *, seconds: float,
                   peers: int | None = None, speed_down: int | None = None, attempt: object = None,
                   final: bool = True, set_aside: str | None = None) -> None:
    """``attempt`` ties the checkpoints of one viewing (``final=False``) to its
    final outcome, so they rewrite one row instead of adding one each."""
    if _outcome_recorder is None:
        return
    extra = {} if attempt is None else {'attempt': attempt, 'final': final}
    if set_aside is not None:
        extra['set_aside'] = set_aside
    try:
        _outcome_recorder(content_id, tv_channel_id, outcome, seconds=seconds, peers=peers, speed_down=speed_down,
                          **extra)
    except Exception:  # noqa: BLE001 - statistics must never break playback
        logger.exception('TV relay outcome recorder failed')


class ViewingCheckpoint:
    """Writes one attempt's progress at most every CHECKPOINT_SECONDS."""

    def __init__(self, content_id: str, tv_channel_id: int | None):
        self.content_id = content_id
        self.tv_channel_id = tv_channel_id
        self.attempt = object()
        self.written_at = 0.0
        self.outcome: str | None = None

    def tick(self, played: float, outcome: str = 'ok') -> None:
        # A report is written at once: the viewer usually changes channel next.
        is_report = is_viewer_report(outcome) and outcome != self.outcome
        if is_report or (played >= CHECKPOINT_SECONDS and played - self.written_at >= CHECKPOINT_SECONDS):
            self.written_at, self.outcome = played, outcome
            record_outcome(self.content_id, self.tv_channel_id, outcome, seconds=played,
                           attempt=self.attempt, final=False)

    def finish(self, outcome: str | None, played: float, set_aside: str | None = None) -> None:
        """``set_aside``: ``viewing_record.stored_set_aside`` of what the relay decided."""
        if outcome is None:
            # Nothing the attempt says about the source (attempt_end: cut_short).
            return
        record_outcome(self.content_id, self.tv_channel_id, outcome, seconds=played, attempt=self.attempt,
                       set_aside=set_aside)


# Kodi opens a channel with two GETs and sends the second as soon as the first
# gets bytes. Each GET ran its own rotation from the first source, so a dead
# first source was tried again by the second GET once the first had found a
# working one. The GETs of one client and channel share an opening: a newer GET
# resumes where the older one is, and the older one starts no further source.
@dataclass
class ChannelOpening:
    current: str | None = None
    # When the source being tried runs out of time; None once it plays.
    current_deadline: float | None = None
    # Whether that source got its whole start time (attempt_end.AttemptFacts.full_time):
    # a newer GET that goes on with it keeps the answer instead of measuring what is left.
    current_full_time: bool = True
    failed: list[str] = field(default_factory=list)
    # In the last resort: a newer GET goes straight into it.
    last_resort: bool = False
    # The source the older GET was on when this one took the opening over.
    resumed_from: str | None = None
    superseded: bool = False
    done: bool = False
    ended_at: float | None = None


_openings: dict = {}
_openings_lock = threading.Lock()


def _record_ok(opening: ChannelOpening | None, content_id: str, tv_channel_id: int | None,
               seconds: float, outcome: str = 'ok', attempt: object = None,
               set_aside: str | None = None) -> None:
    """A source that played until its GET ended. Kodi closes its first GET as
    soon as it gets bytes and its second takes the opening over: that is a
    hand-over, not a viewing, and counting it as one put an `ok` of 0 s next
    to every real one (the bench, 02-11). Whether a newer GET takes over is
    known STOP_LINGER_SECONDS later."""
    if opening is None:
        record_outcome(content_id, tv_channel_id, outcome, seconds=seconds, attempt=attempt, set_aside=set_aside)
        return

    def settle() -> None:
        final = 'handover' if opening.superseded and not is_viewer_report(outcome) else outcome
        record_outcome(content_id, tv_channel_id, final, seconds=seconds, attempt=attempt, set_aside=set_aside)
    try:
        asyncio.get_running_loop().call_later(STOP_LINGER_SECONDS, settle)
    except RuntimeError:
        settle()


def take_over_opening(key) -> tuple[ChannelOpening, ChannelOpening | None]:
    """A new opening for ``key`` (client and channel) and the one in progress,
    which gives way to it, or the one that ended less than
    STOP_LINGER_SECONDS ago: Kodi closes its first GET as soon as it gets
    bytes, and the second came 30 ms later on the bench (02-11) and found
    nothing to go on from."""
    with _openings_lock:
        previous = _openings.get(key)
        if previous is not None and previous.done and time.monotonic() - previous.ended_at >= STOP_LINGER_SECONDS:
            previous = None
        if previous is not None:
            previous.superseded = True
        opening = ChannelOpening()
        _openings[key] = opening
        return opening, previous


def end_opening(key, opening: ChannelOpening) -> None:
    """Kept for STOP_LINGER_SECONDS, for a GET that comes right after."""
    with _openings_lock:
        opening.done, opening.ended_at = True, time.monotonic()
        now = time.monotonic()
        for other in [k for k, o in _openings.items() if o.done and now - o.ended_at >= STOP_LINGER_SECONDS]:
            del _openings[other]


def resume_order(content_ids: list[str], previous: ChannelOpening) -> tuple[list[str], float | None, set[str]]:
    """Where a newer GET goes on from: the sources in the order it tries them,
    the deadline of the first one, and those it skips. First the source the
    older GET is on (with the time it has left, or none if it plays), then
    those it has not tried; the ones it saw fail are skipped."""
    current = previous.current
    deadline = previous.current_deadline
    failed = set(previous.failed)
    if current is not None and deadline is not None and deadline <= time.monotonic():
        failed.add(current)
    first = [current] if current is not None and current not in failed else []
    rest = [cid for cid in content_ids if cid not in failed and cid not in first]
    return first + rest, deadline if first else None, failed


def source_readers(engine: EngineClient | None, client_label: str, *, registry: RelayRegistry = relay_registry,
                   client_factory: Callable[..., httpx.AsyncClient] | None = None) -> SourceReaders:
    """The real readers: the engine for AceStream IDs, FFmpeg for HTTP sources.
    They open sources through this module's ``relay_engine_stream`` and
    ``relay_http_stream``, looked up on each call."""
    return SourceReaders(
        EngineReader(engine, client_label, registry=registry, client_factory=client_factory,
                     open_stream=lambda *args, **kwargs: relay_engine_stream(*args, **kwargs)),
        HttpReader(open_stream=lambda *args, **kwargs: relay_http_stream(*args, **kwargs)))


async def relay_ranked_streams(
    engine: EngineClient | None, content_ids: list[str], client_label: str, claim: RelayInfo,
    *, client_factory: Callable[..., httpx.AsyncClient] | None = None,
    registry: RelayRegistry = relay_registry,
    candidate_provider: Callable[[], Awaitable[tuple[list[str], bool]]] | None = None,
    experimental_transcoding: bool = False,
    plex_compatible_audio: bool = False,
    on_source_failure: Callable[[str], Awaitable[None]] | None = None,
    attempt_seconds: float | None = None,
    startup_budget_seconds: float | None = None,
    switch_midstream: bool = False,
    opening: ChannelOpening | None = None,
    resume_deadline: float | None = None,
    resume_full_time: bool = True,
    skip: Collection[str] = (),
    last_resort_provider: Callable[[], Awaitable[list[str]]] | None = None,
    last_resort_now: bool = False,
    tv_channel_id: int | None = None,
    reader: SourceReader | None = None,
    set_aside: SetAsideSources | None = None,
) -> AsyncIterator[bytes]:
    """Retry startup failures; midstream transcoding recovery is explicit opt-in.

    One 45-second recovery window tries each candidate once. Only a source that
    delivers for 30 seconds resets the failure history, so flapping sources do
    not hold a slot forever. Cancellation never starts another source.

    With ``opening``, the relay notes the source it is on and those that fail,
    starts no further source once a newer GET of the channel takes the opening
    over, and ends one that plays. ``resume_full_time`` is whether that first
    source got its whole start time in the older GET. ``resume_deadline`` caps the first source's
    attempt (the time the older GET had left on it); ``skip`` are sources not
    to start. ``last_resort_provider`` gives every source of the channel,
    offline ones included: when the candidates run out, the ones not tried yet
    are tried within what is left of the budget, LAST_RESORT_SECONDS each.

    ``reader`` reads each source's bytes; without one, the engine (``engine``,
    ``client_factory``) and FFmpeg for HTTP sources. It is closed at the end.

    The sources are tried in the order given: putting set-aside ones behind
    and a choice by hand first is the caller's. ``set_aside`` (default: the
    process-wide memory) hears how each attempt ended (attempt_end). A source
    that failed in a way worth another try (a cut, an engine refusal or error,
    an empty session) is tried once more after ``set_aside.retry_pause``, if
    that fits in the budget and it was not set aside by this failure.
    """
    set_aside = set_aside_sources if set_aside is None else set_aside
    if reader is None:
        reader = source_readers(engine, client_label, registry=registry, client_factory=client_factory)
    # The tuner settings when the route passes them; the module defaults otherwise.
    attempt_seconds = ATTEMPT_SECONDS if attempt_seconds is None else attempt_seconds
    startup_budget_seconds = STARTUP_BUDGET_SECONDS if startup_budget_seconds is None else startup_budget_seconds
    started = time.monotonic()
    deadline = started + startup_budget_seconds
    attempted: set[str] = set(skip)
    # Sources already given their one more try in this response.
    retried: set[str] = set()
    retry_next: str | None = None
    # Sources given the new-pid try after an empty warm retry (EMPTY_COLD_RETRY_PAUSE).
    cold_retried: set[str] = set()
    # A source empty even with a new pid: tried again once the others ran out.
    empty_again: str | None = None
    empty_again_done: set[str] = set()
    candidates = list(content_ids)
    version = 0
    # The relay's own deadline (start or stall) of the read in progress.
    # When it fires, the engine reader is cancelled just like when the
    # client leaves; only this tells the two apart.
    timer: list = [None]

    def stop_linger() -> float:
        return 0 if timer[0] is not None and timer[0].cancel_called else STOP_LINGER_SECONDS

    last_resort: list[str] = []
    last_resort_taken = False
    # A source left because it looped while others were there to try: played
    # again if none of them plays, before the channel is given up.
    looping: str | None = None

    def other_source_left(content_id: str) -> bool:
        # Set-aside sources count: behind, never out.
        return any(cid != content_id and cid not in attempted for cid in candidates)

    async def take_last_resort() -> bool:
        nonlocal last_resort, last_resort_taken
        if last_resort_taken or last_resort_provider is None or (opening is not None and opening.superseded):
            return False
        last_resort_taken = True
        every = await last_resort_provider()
        last_resort = [cid for cid in dict.fromkeys(list(candidates) + every) if cid not in attempted]
        last_resort = last_resort[:LAST_RESORT_LIMIT]
        if last_resort:
            if opening is not None:
                opening.last_resort = True
            logger.info('TV relay last resort: trying %d sources not tried yet', len(last_resort))
        return bool(last_resort)

    async def pause(seconds: float) -> None:
        """Wait before trying a source again; a newer GET ends the wait."""
        until = time.monotonic() + seconds
        while time.monotonic() < until and not (opening is not None and opening.superseded):
            await asyncio.sleep(min(.25, max(0, until - time.monotonic())))
    try:
        if last_resort_now:
            # The older GET was already there: go on with it, not after a refresh.
            await take_last_resort()
        while True:
            while time.monotonic() < deadline:
                if opening is not None and opening.superseded:
                    # A newer GET of this channel goes on from here.
                    return
                candidates = list(dict.fromkeys(list(candidates) + last_resort))
                if retry_next is not None:
                    pending, retry_next = [retry_next], None
                else:
                    pending = [cid for cid in candidates if cid not in attempted]
                if not pending and looping in attempted:
                    attempted.discard(looping)
                    pending, looping = [looping], None
                if not pending and empty_again in attempted:
                    attempted.discard(empty_again)
                    empty_again_done.add(empty_again)
                    pending, empty_again = [empty_again], None
                if not pending:
                    if candidate_provider is None:
                        break
                    with anyio.move_on_after(max(0, deadline - time.monotonic())) as scope:
                        candidates, refreshing = await candidate_provider()
                    if scope.cancel_called:
                        break
                    pending = [cid for cid in candidates if cid not in attempted]
                    if not pending:
                        if not refreshing:
                            break
                        await asyncio.sleep(min(.25, max(0, deadline - time.monotonic())))
                        continue
                content_id = pending[0]
                attempted.add(content_id)
                registry.select_stream(claim.id, content_id)
                logger.info('TV relay trying content_id=%s', content_id)
                wait = min(attempt_seconds, LAST_RESORT_SECONDS) if content_id in last_resort else attempt_seconds
                attempt_deadline = min(deadline, time.monotonic() + wait)
                # Under attempt_seconds the source did not get its own start time.
                full_time = attempt_deadline - time.monotonic() >= attempt_seconds - .05
                if resume_deadline is not None:
                    # Going on with the older GET's source: its time started there.
                    attempt_deadline = min(attempt_deadline, resume_deadline)
                    full_time = resume_full_time
                    resume_deadline = None
                if opening is not None:
                    opening.current, opening.current_deadline = content_id, attempt_deadline
                    opening.current_full_time = full_time
                route = reader.route(content_id)
                is_http = route == 'http'
                attempt = Attempt(claim=claim, startup_deadline=attempt_deadline, read_seconds=wait,
                                  stop_linger=stop_linger,
                                  plex_compatible_audio=plex_compatible_audio and not experimental_transcoding)

                async def source():
                    upstream = reader.read(content_id, attempt)
                    try:
                        async for chunk in upstream:
                            yield chunk
                    finally:
                        with anyio.CancelScope(shield=True):
                            await upstream.aclose()

                raw = source()
                if not is_http:
                    # Padding is not media: a source sending only null packets must look silent.
                    raw = drop_null_packets(raw, content_id)
                # Log the source's own clock jumps (a viewer saw sources jump back
                # mid-match with no relay switch, and nothing showed it): read-only.
                clock_watch = ClockWatch(content_id, capture_label=f"canal{tv_channel_id}" if tv_channel_id is not None
                                         else None)
                # A looping source is left only when the next one can play in
                # this same response: otherwise leaving ends the response, and
                # Kodi goes back to its menu instead of reconnecting.
                raw = watch_clock(raw, content_id, clock_watch,
                                  give_up=(lambda cid=content_id: other_source_left(cid))
                                  if switch_midstream else None)
                checkpoint = ViewingCheckpoint(content_id, tv_channel_id)
                if experimental_transcoding:
                    iterator = remux_source(raw, version=version, offset=time.monotonic() - started,
                        plex_compatible_audio=plex_compatible_audio)
                elif plex_compatible_audio and not is_http:
                    iterator = compatible_audio_source(raw)
                else:
                    iterator = raw
                version += 1
                first_at = last_at = None
                failed = False
                retry = False
                healthy = False
                attempt_started = time.monotonic()

                def ended(error: BaseException | None):
                    played = (last_at - first_at) if first_at is not None else 0.0
                    return end_of_attempt(AttemptFacts(error=error, first_byte=first_at is not None, played=played,
                                                       looping=clock_watch.jumpy,
                                                       stuttering=clock_watch.stuttering,
                                                       flapping=clock_watch.flapping,
                                                       full_time=full_time)), played
                try:
                    with anyio.fail_after(max(0, attempt_deadline - time.monotonic())) as timer[0]:
                        first = await anext(iterator)
                    first_at = last_at = time.monotonic()
                    # Bytes of the source itself: from here on the source plays.
                    registry.source_playing(claim.id)
                    if opening is not None:
                        opening.current_deadline = None
                    yield first
                    while True:
                        with anyio.fail_after(source_silence.tolerated_silence(last_at - first_at)) as timer[0]:
                            chunk = await anext(iterator)
                        last_at = time.monotonic()
                        yield chunk
                        checkpoint.tick(last_at - first_at, reported(ended(None)[0].outcome, claim))
                        if opening is not None and opening.superseded:
                            # The newer GET plays this source too: Kodi left this one.
                            return
                except (EngineRefusedError, EngineUnavailableError, EngineStreamError, StopAsyncIteration, TimeoutError,
                        SourceLooping) as exc:
                    # An empty end of a session taken back warm: retried at
                    # once even with other candidates left, its pid kept by
                    # the engine reader (WarmSessionEmpty). Otherwise an
                    # empty session like any other.
                    warm_empty = isinstance(exc, WarmSessionEmpty)
                    warm_exc = exc if warm_empty else None
                    if warm_empty:
                        exc = StopAsyncIteration()
                    empty_start = (isinstance(exc, StopAsyncIteration) and first_at is None
                                   and content_id not in retried
                                   and time.monotonic() - attempt_started < EMPTY_START_RETRY_SECONDS
                                   and (warm_empty or not [cid for cid in candidates if cid not in attempted]))
                    if empty_start:
                        # Empty at once and nothing else left to try: the same
                        # source again at once, not as a failure.
                        retried.add(content_id)
                        attempted.discard(content_id)
                        if warm_empty:
                            retry_next = content_id
                        logger.info('TV relay source %s ended empty at start; retrying it once', content_id)
                        continue
                    if (first_at is None and isinstance(exc, StopAsyncIteration) and content_id in retried
                            and content_id not in cold_retried
                            and (warm_exc is not None
                                 or (opening is not None and opening.resumed_from == content_id))
                            and time.monotonic() + EMPTY_COLD_RETRY_PAUSE < deadline):
                        # Empty again right after Kodi's GETs: a new session, after a pause.
                        cold_retried.add(content_id)
                        attempted.discard(content_id)
                        if warm_exc is not None:
                            warm_exc.next_start_cold()
                        if opening is not None:
                            # A newer GET during the pause goes on with this source and its new start time.
                            opening.current = content_id
                            opening.current_deadline = min(
                                deadline, time.monotonic() + EMPTY_COLD_RETRY_PAUSE + attempt_seconds)
                            opening.current_full_time = (opening.current_deadline - time.monotonic()
                                                         >= EMPTY_COLD_RETRY_PAUSE + attempt_seconds - .05)
                        logger.info('TV relay source %s ended empty again; trying it with a new session in %.0f s',
                                    content_id, EMPTY_COLD_RETRY_PAUSE)
                        await pause(EMPTY_COLD_RETRY_PAUSE)
                        retry_next = content_id
                        continue
                    failed = True
                    end, played = ended(exc)
                    if isinstance(exc, SourceLooping):
                        looping = content_id
                    held_back = (first_at is None and content_id in cold_retried and isinstance(exc, StopAsyncIteration)
                                 and empty_again is None and content_id not in empty_again_done)
                    # Held back, it is not set aside yet: its last try decides.
                    aside_by_this = (set_aside.record(content_id, end.set_aside)
                                     if end.set_aside and not held_back else False)
                    checkpoint.finish(reported(end.outcome, claim), played, stored_set_aside(end.set_aside))
                    # Count delivery only through the last chunk, regardless of
                    # how the source ends. Silence before EOF/transport failure
                    # must not renew the budget any more than a stall wait does.
                    if first_at is not None:
                        healthy = source_silence.has_played(last_at - first_at)
                    if healthy:
                        # Played well since its last try: this cut is a new failure.
                        retried.discard(content_id)
                    # One more try of the same source: while starting, or in
                    # this same response once it played.
                    retry = (end.retry and not aside_by_this and content_id not in retried
                             and (first_at is None or switch_midstream or experimental_transcoding))
                    if held_back:
                        # Empty even with a new pid: after the others, not out.
                        empty_again = content_id
                    if opening is not None and not retry and not held_back:
                        opening.failed.append(content_id)
                    # Keep EOF distinct from our read deadline.
                    logger.info(
                        'TV relay source ended content_id=%s reason=%s phase=%s route=%s experimental_transcoding=%s',
                        content_id, end.reason, 'streaming' if first_at is not None else 'starting',
                        route, experimental_transcoding,
                    )
                finally:
                    if not failed and first_at is not None:
                        # The viewer left, or a newer GET took over.
                        end, played = ended(None)
                        if end.set_aside:
                            set_aside.record(content_id, end.set_aside)
                        _record_ok(opening, content_id, tv_channel_id, played,
                                   outcome=reported(end.outcome, claim), attempt=checkpoint.attempt,
                                   set_aside=stored_set_aside(end.set_aside))
                    with anyio.CancelScope(shield=True):
                        await iterator.aclose()
                if healthy:
                    attempted = {content_id}
                    deadline = time.monotonic() + startup_budget_seconds
                if on_source_failure is not None:
                    await on_source_failure(content_id)
                if first_at is not None and not experimental_transcoding and not switch_midstream:
                    # Headers and media have already been sent. End this response so
                    # the client reconnects to the same stable TV URL for a new source.
                    return
                if first_at is not None and switch_midstream:
                    # Carry on with the next source in the SAME response: Kodi does
                    # not reconnect, it goes back to its menu. Measured: Kodi
                    # follows a raw switch to another source (new PIDs, other
                    # resolution) as a stream change. It waits up to 60 s for data
                    # (curllowspeedtime), so a fresh startup budget fits.
                    deadline = time.monotonic() + startup_budget_seconds
                if retry:
                    if time.monotonic() + set_aside.retry_pause < deadline:
                        retried.add(content_id)
                        attempted.discard(content_id)
                        if warm_empty:
                            retry_next = content_id
                        if opening is not None:
                            opening.current = content_id
                            opening.current_deadline = min(
                                deadline, time.monotonic() + set_aside.retry_pause + attempt_seconds)
                            opening.current_full_time = (opening.current_deadline - time.monotonic()
                                                         >= set_aside.retry_pause + attempt_seconds - .05)
                        logger.info('TV relay trying content_id=%s again in %.0f s', content_id,
                                    set_aside.retry_pause)
                        await pause(set_aside.retry_pause)
                        retry_next = content_id
                        continue
                    if opening is not None:
                        opening.failed.append(content_id)
                # Always use current eligibility after a failure, not the startup snapshot.
                if candidate_provider is not None:
                    with anyio.move_on_after(max(0, deadline - time.monotonic())) as scope:
                        candidates, _ = await candidate_provider()
                    if scope.cancel_called:
                        break
            # Out of candidates: the channel's sources not tried yet, offline
            # ones too, within what is left of the budget.
            if looping in attempted and not (opening is not None and opening.superseded):
                # Nothing else played: the looping source rather than no picture.
                attempted.discard(looping)
                candidates = [looping] + [cid for cid in candidates if cid != looping]
                looping = None
                deadline = max(deadline, time.monotonic() + attempt_seconds)
                continue
            if empty_again in attempted and not (opening is not None and opening.superseded):
                # Nothing else played: the source that was only empty at start, once more.
                attempted.discard(empty_again)
                empty_again_done.add(empty_again)
                candidates = [empty_again] + [cid for cid in candidates if cid != empty_again]
                empty_again = None
                deadline = max(deadline, time.monotonic() + attempt_seconds)
                continue
            if time.monotonic() >= deadline or not await take_last_resort():
                break
        raise EngineStreamError('No source could sustain TV channel playback within the recovery budget')
    finally:
        registry.close(claim.id)
        reader.close()
