"""Who is watching what: the one place that answers it.

Until now "is anyone watching?" was decided in several places, each with its
own rules: the status pass looked at the relay, the web player and the
recordings; the probe queue added a grace period of its own; the in-use guard
of a single source had no grace at all. On 2026-12-09 Kodi reopened a failing
channel every 20-30 s, with gaps of up to 2.5 min, and the status checks slipped
into those gaps.

Here a flag is raised per profile and source. A route that *watches* holds a
source for a profile for as long as it lasts, and gives it back when it ends.
A flag stays up for ``VIEWING_GRACE_SECONDS`` (default 300) after its last
release, and holding it again before then renews it.

What raises a flag: the TV relay (``/tuner/channel`` and ``/tuner/stream``,
from the moment it is opened, even while it still looks for a source), the
web player's ``starting``/``ready`` sessions and a recording while it captures.

What does not: asking for the m3u playlist, the XMLTV guide or the EPG, the
lineup or discover documents, nor the source status checks. Nor anything that
goes straight to Acexy or to the engine without passing through the scraper;
that cannot be seen from here at all.

The profile of a relay is the ``list`` query parameter of its request (Kodi
cannot send headers, so it travels in the URL); without one it is
``NO_PROFILE``. The web player and the recordings use their own fixed names.

Thread safety: it is used from the event loop and from scheduler threads, so
every method takes ``_lock``.
"""
import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

NO_PROFILE = "sin perfil"
WEB_PLAYER = "reproductor web"
RECORDING = "grabación"

Flag = Tuple[str, str]  # (profile, source)


def _grace_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("VIEWING_GRACE_SECONDS", "300")))
    except ValueError:
        return 300.0


class Presence:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._holds: Dict[str, Flag] = {}
        self._released: Dict[Flag, float] = {}
        self._announced = False

    def reset(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Forget everything (tests)."""
        with self._lock:
            self._clock = clock
            self._holds.clear()
            self._released.clear()
            self._announced = False

    def hold(self, holder: str, profile: Optional[str], source: str) -> None:
        """``holder`` starts watching ``source`` for ``profile``. Holding again
        with the same id replaces what it held."""
        flag = (profile or NO_PROFILE, (source or "").lower())
        with self._lock:
            self._settle()
            previous = self._holds.get(holder)
            if previous is not None and previous != flag:
                self._released[previous] = self._clock()
            self._holds[holder] = flag
            self._released.pop(flag, None)
            if not self._announced:
                self._announced = True
                logger.info("Presence: watching (profile=%s, source=%s)", flag[0], flag[1] or "-")

    def move(self, holder: str, source: str) -> None:
        """The relay changed source: the old one starts its grace, the new one
        is held under the same profile. An unknown holder is ignored."""
        with self._lock:
            held = self._holds.get(holder)
            if held is None:
                return
            flag = (held[0], (source or "").lower())
            if flag == held:
                return
            self._released[held] = self._clock()
            self._holds[holder] = flag
            self._released.pop(flag, None)

    def release(self, holder: str) -> None:
        """``holder`` stopped watching; its flag starts its grace. Releasing
        twice, or an unknown holder, does nothing."""
        with self._lock:
            flag = self._holds.pop(holder, None)
            if flag is not None and flag not in self._holds.values():
                self._released[flag] = self._clock()

    def watching(self) -> Optional[str]:
        """The profile of a raised flag (held, or within its grace), or None
        when nobody is watching. Held flags come first."""
        with self._lock:
            self._settle()
            if self._holds:
                return next(iter(self._holds.values()))[0]
            if self._released:
                return max(self._released.items(), key=lambda item: item[1])[0][0]
            return None

    def in_use(self, *keys: str) -> bool:
        """Whether any of ``keys`` (source ids, lower case) has a raised flag."""
        wanted = {key.lower() for key in keys if key}
        if not wanted:
            return False
        with self._lock:
            self._settle()
            return any(source in wanted for _, source in self._holds.values()) or \
                any(source in wanted for _, source in self._released)

    def held(self, *keys: str) -> bool:
        """Whether any of ``keys`` is held right now, ignoring the grace. For
        stopping an engine session: one that nobody holds any more must still
        be given back, or it keeps downloading with no reader (the grace is
        for not *starting* work, never for leaving it running)."""
        wanted = {key.lower() for key in keys if key}
        with self._lock:
            return any(source in wanted for _, source in self._holds.values())

    def holds(self) -> List[Flag]:
        """The (profile, source) pairs held right now, not those in grace."""
        with self._lock:
            return list(self._holds.values())

    def _settle(self) -> None:
        """Drop the flags whose grace is over; say so when that leaves nobody.
        Called with ``_lock`` held."""
        grace = _grace_seconds()
        now = self._clock()
        for flag in [f for f, at in self._released.items() if now - at >= grace]:
            del self._released[flag]
        if self._announced and not self._holds and not self._released:
            self._announced = False
            logger.info("Presence: nobody watching")


presence = Presence()
