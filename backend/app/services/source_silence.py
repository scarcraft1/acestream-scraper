"""A source's silence: how long the relay tolerates it, and what the engine says meanwhile.

"Is this source quiet, and what do I do?" was answered by four clocks spread
over four files. They are two different clocks, and they stay two:

- RAW silence: no bytes from the engine, null packets counted. The engine
  adapter applies it as httpx's read timeout, ``max(RAW_SILENCE_SECONDS,
  read_seconds)``: it ends as EngineStreamError (``upstream_error``). It is the
  official 30 s: asked again after it, the bytes came back 1-13 s later
  (09-12). It also bounds ``/tuner/stream``.
- MEDIA silence: no bytes once null packets are dropped (a source that sends
  only nulls is silent for the viewer). The relay applies it with
  ``fail_after(tolerated_silence(played))``: TimeoutError (``stall``). It
  covers HTTP sources too, which have no httpx. 25 s until the source has
  played ``PLAYED_SECONDS``, then ``MEDIA_SILENCE_PLAYED_SECONDS`` (60 s: 26-11
  the viewer asked to wait about a minute for a source he liked).

``SILENCE_SECONDS`` is above the longest gap of a healthy bursty source
(16.4 s measured: the engine hands over whole pieces).
``CARD_MIDSTREAM_SECONDS`` is when the waiting card cuts in on a source that
was already playing, so the screen does not stay frozen.

``SilenceWatch`` is the last piece: what the engine says while a source is
silent, so a match can show a stuck session apart from a bursty source. It
only writes it down, every INTERVAL seconds once a silence passes AFTER
seconds.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import AsyncIterator, Callable, Optional

import anyio
import httpx

from app.services.engine_client import EngineStats

logger = logging.getLogger(__name__)

RAW_SILENCE_SECONDS = 30.0
SILENCE_SECONDS = 25.0
PLAYED_SECONDS = 30.0
MEDIA_SILENCE_PLAYED_SECONDS = 60.0
CARD_MIDSTREAM_SECONDS = 25.0
# A loose source (route=individual) that has played and goes raw-silent is asked
# again, the same one, instead of ending the response (10-12: twice in a match
# the engine was back 25 s after Kodi was stopped). At most RETRY_MAX_ATTEMPTS
# asks or RETRY_WINDOW_SECONDS since the first cut; a retry that plays
# PLAYED_SECONDS starts the count again.
RETRY_MAX_ATTEMPTS = 3
RETRY_WINDOW_SECONDS = 120.0


def tolerated_silence(played: float) -> float:
    """How long (media silence) a source that has played ``played`` seconds may stay silent."""
    return MEDIA_SILENCE_PLAYED_SECONDS if played >= PLAYED_SECONDS else SILENCE_SECONDS


def has_played(played: float) -> bool:
    """Whether a source has played long enough to count as healthy."""
    return played >= PLAYED_SECONDS

AFTER = 5.0
INTERVAL = 2.0


class SilenceWatch:
    def __init__(self, stat: Callable[[], Optional[EngineStats]], content_id: str, *,
                 clock: Callable[[], float] = time.monotonic):
        self._stat = stat
        self._content_id = content_id
        self._clock = clock
        self._last_data = clock()
        self._last_asked: Optional[float] = None
        self._stopped = threading.Event()

    def data(self) -> None:
        """Bytes arrived: any silence is over."""
        self._last_data = self._clock()
        self._last_asked = None

    def poll(self) -> None:
        now = self._clock()
        silent = now - self._last_data
        if silent < AFTER or (self._last_asked is not None and now - self._last_asked < INTERVAL):
            return
        self._last_asked = now
        try:
            stats = self._stat()
        except Exception as exc:  # the engine may be the stuck part
            logger.info('TV relay silence content_id=%s silent=%.0f s engine stat failed: %s',
                        self._content_id, silent, exc)
            return
        if stats is None:
            return
        logger.info('TV relay silence content_id=%s silent=%.0f s engine status=%s peers=%d speed_down=%d downloaded=%s',
                    self._content_id, silent, stats.status, stats.peers, stats.speed_down, stats.downloaded)

    def start(self) -> None:
        threading.Thread(target=self._run, name=f'silence-{self._content_id[:8]}', daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(0.5):
            self.poll()


def is_raw_silence(error: BaseException) -> bool:
    """Whether an engine stream error is the raw silence cut (httpx's read timeout)."""
    return isinstance(error.__cause__, httpx.ReadTimeout)


async def retry_silent_source(open_attempt: Callable[[], AsyncIterator[bytes]], content_id: str, *,
                              route: str, errors: tuple, start_seconds: float = 0.0,
                              on_back: Optional[Callable[[float], None]] = None,
                              clock: Callable[[], float] = time.monotonic) -> AsyncIterator[bytes]:
    """The chunks of ``open_attempt()``, asking again for the same source when it
    goes raw-silent after it has played PLAYED_SECONDS.

    The first cut is retried only if the source had played PLAYED_SECONDS, first
    byte to last: a frozen source hands over its window (~10 MiB) at once and
    stops, and asking it again would only repeat that. No retry is opened with
    less than ``start_seconds`` (a start's wait) left of the window: it would
    start and stop an engine session for nothing. ``on_back(seconds)`` is told
    how long the source was silent when it comes back.

    ``open_attempt`` opens a fresh engine stream of that source; the previous one
    is closed first, so its engine session is stopped before the next is asked
    for. A source that never delivered a byte is not retried (the caller's start
    logic owns that phase). Gives up after RETRY_MAX_ATTEMPTS retries or
    RETRY_WINDOW_SECONDS since the first cut, re-raising the last error; a retry
    that plays PLAYED_SECONDS resets both. The consumer leaving closes the
    current attempt.
    """
    retries = 0
    first_cut: Optional[float] = None
    last_error: Optional[BaseException] = None
    last_data: Optional[float] = None
    while True:
        iterator = open_attempt()
        started: Optional[float] = None
        last_at: Optional[float] = None
        failure: Optional[BaseException] = None
        out_of_time = False
        try:
            while True:
                try:
                    if first_cut is not None and started is None:
                        # Retrying and nothing back yet: the window bounds the wait.
                        async with asyncio.timeout(max(0.0, first_cut + RETRY_WINDOW_SECONDS - clock())):
                            chunk = await anext(iterator)
                    else:
                        chunk = await anext(iterator)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    out_of_time = True
                    break
                except errors as exc:
                    failure = exc
                    break
                now = clock()
                if started is None:
                    started = now
                    if retries:
                        silent = now - (last_data if last_data is not None else now)
                        logger.info('TV relay silent source is back content_id=%s attempt=%d/%d silent=%.0f s route=%s',
                                    content_id, retries, RETRY_MAX_ATTEMPTS, silent, route)
                        if on_back is not None:
                            on_back(silent)
                elif retries and has_played(now - started):
                    retries, first_cut = 0, None
                last_at = last_data = now
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await iterator.aclose()
        if out_of_time:
            logger.info('TV relay silent source gave up content_id=%s attempts=%d route=%s (window %.0f s)',
                        content_id, retries, route, RETRY_WINDOW_SECONDS)
            raise last_error
        if retries == 0 and not (started is not None and has_played(last_at - started) and is_raw_silence(failure)):
            raise failure                      # never played 30 s, or ended some other way: not ours
        last_error = failure
        if first_cut is None:
            first_cut = clock()
        retries += 1
        if retries > RETRY_MAX_ATTEMPTS or first_cut + RETRY_WINDOW_SECONDS - clock() < start_seconds:
            logger.info('TV relay silent source gave up content_id=%s attempts=%d route=%s',
                        content_id, retries - 1, route)
            raise failure
        logger.info('TV relay retrying silent source content_id=%s attempt=%d/%d route=%s',
                    content_id, retries, RETRY_MAX_ATTEMPTS, route)
