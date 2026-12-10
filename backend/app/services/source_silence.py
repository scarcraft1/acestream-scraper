"""A source's silence: how long the relay tolerates it, and what the engine says meanwhile.

"Is this source quiet, and what do I do?" was answered by four clocks that
had to agree and did not: httpx's read timeout (30 s for the whole session),
the relay's own stall deadline (25 s, or 25 x 2.4 once the source had played),
the waiting card's threshold, and a watch that only logged. For a source that
had played 30 s the relay believed it waited 60 s while httpx cut it at 30 s.
That 30 s cut turned out to be useful (09-12: asked again, the bytes came back
1-13 s later), so the owner made it the rule. It lives here, written once:

- ``SILENCE_SECONDS``: silence tolerated from a source that has not played
  ``PLAYED_SECONDS`` yet. Above the longest gap of a healthy bursty source
  (16.4 s measured: the engine hands over whole pieces).
- ``SILENCE_PLAYED_SECONDS``: silence tolerated once it has played
  ``PLAYED_SECONDS``. ``tolerated_silence(played)`` picks one.
- ``CARD_MIDSTREAM_SECONDS``: when the waiting card cuts in on a source that
  was already playing.
- ``ENGINE_READ_SECONDS``: httpx's read timeout on the engine. Only a safety
  net inside the engine adapter, above every threshold here; it decides nothing.

``SilenceWatch`` is the last piece: what the engine says while a source is
silent, so a match can show a stuck session apart from a bursty source. It
only writes it down, every INTERVAL seconds once a silence passes AFTER
seconds.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from app.services.engine_client import EngineStats

logger = logging.getLogger(__name__)

SILENCE_SECONDS = 25.0
PLAYED_SECONDS = 30.0
SILENCE_PLAYED_SECONDS = 30.0
CARD_MIDSTREAM_SECONDS = 25.0
ENGINE_READ_SECONDS = 45.0


def tolerated_silence(played: float) -> float:
    """How long a source that has played ``played`` seconds may stay silent."""
    return SILENCE_PLAYED_SECONDS if played >= PLAYED_SECONDS else SILENCE_SECONDS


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
