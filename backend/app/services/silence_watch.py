"""Fork (10-12): what the engine says while a TV relay source is silent.

On 09-12 a source went silent three times for 25 s; each time the relay gave
up its engine session and asked again, and the bytes came back 1-13 s later.
So the session was stuck, not the source. Asking again sooner would shorten
those cuts, but a healthy low-bitrate source can also be silent for 16 s
(the engine hands over whole pieces). Whether the engine is still
downloading should tell the two apart; this only writes it down, every
INTERVAL seconds once a silence passes AFTER seconds, so a match can show it.
Nothing about the relay changes.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from app.services.engine_client import EngineStats

logger = logging.getLogger(__name__)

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
