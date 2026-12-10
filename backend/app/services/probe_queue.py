"""One priority-ordered engine probe across HTTP and scheduler event loops."""
import asyncio
import os
import time
from enum import IntEnum
from itertools import count
from threading import Lock
from time import monotonic
from typing import Callable


class ProbePriority(IntEnum):
    PLAYBACK = 0
    MANUAL = 1
    BACKGROUND = 2


class ProbeQueue:
    """Probes in priority order, at most one per slot.

    Upstream has one slot. The fork may give the checking engines several
    (``engines`` x ``sessions_per_engine``): a lease is the engine URL of the
    slot it took, or None when ``engines`` is not given (one slot, the
    caller's own engine). ``background_limit`` caps how many slots
    background probes hold at once (one while someone watches), never the
    others.
    """

    def __init__(self, cooldown: float = 2.0, outage_backoff: float = 10.0, *,
                 engines: list[str] | None = None, sessions_per_engine: int = 1,
                 background_limit: Callable[[], int] | None = None):
        self.cooldown = cooldown
        self.outage_backoff = outage_backoff
        self._lock = Lock()
        self._sequence = count()
        self._waiting: dict[int, ProbePriority] = {}
        self._slots: list[str | None] = (
            [engine for _ in range(max(1, sessions_per_engine)) for engine in engines] if engines else [None]
        )
        self._active: dict[int, tuple[int, ProbePriority]] = {}
        self._available_at = [0.0] * len(self._slots)
        self._background_limit = background_limit

    @property
    def slots(self) -> int:
        return len(self._slots)

    def enqueue(self, priority: ProbePriority) -> int:
        with self._lock:
            ticket = next(self._sequence)
            self._waiting[ticket] = priority
            return ticket

    def _free_slot(self) -> int | None:
        busy = {slot for slot, _ in self._active.values()}
        now = monotonic()
        for slot in range(len(self._slots)):
            if slot not in busy and now >= self._available_at[slot]:
                return slot
        return None

    def _background_full(self) -> bool:
        if self._background_limit is None:
            return False
        running = sum(1 for _, priority in self._active.values() if priority == ProbePriority.BACKGROUND)
        return running >= max(1, self._background_limit())

    async def acquire(self, ticket: int) -> str | None:
        # asyncio locks/futures cannot be shared between the scheduler thread
        # and HTTP loop. Hold this thread lock only for in-memory bookkeeping.
        try:
            while True:
                with self._lock:
                    first = min(self._waiting, key=lambda key: (self._waiting[key], key))
                    if first == ticket:
                        priority = self._waiting[ticket]
                        slot = self._free_slot()
                        if slot is not None and not (priority == ProbePriority.BACKGROUND and self._background_full()):
                            self._waiting.pop(ticket)
                            self._active[ticket] = (slot, priority)
                            return self._slots[slot]
                await asyncio.sleep(0.05)
        except BaseException:
            self.cancel(ticket)
            raise

    def cancel(self, ticket: int) -> None:
        with self._lock:
            self._waiting.pop(ticket, None)

    def release(self, ticket: int, *, probed: bool, engine_unavailable: bool = False) -> None:
        with self._lock:
            held = self._active.pop(ticket, None)
            if held is None:
                return
            if probed:
                delay = self.outage_backoff if engine_unavailable else self.cooldown
                self._available_at[held[0]] = monotonic() + delay


def _viewing_grace() -> float:
    try:
        return max(0.0, float(os.environ.get('VIEWING_GRACE_SECONDS', '300')))
    except ValueError:
        return 300.0


def background_slots(slots: int, while_watching: int = 1) -> int:
    """Fork: background probes hold ``while_watching`` slots (one by default)
    while someone watches, so the checker's traffic stays small next to the
    viewer's; all of them otherwise.

    "Watching" lasts VIEWING_GRACE_SECONDS (300) after the TV's last relay
    closed: on 09-12 Kodi reopened a failing channel every 20-30 s, with gaps
    of up to 2.5 min, and in each gap three checks ran at once."""
    from app.services import viewing
    from app.services.stream_relay import relay_registry
    closed = relay_registry.last_closed_at
    recent = closed is not None and time.time() - closed < _viewing_grace()
    return min(slots, max(1, while_watching)) if recent or viewing.watching() is not None else slots


def queue_from_environment() -> ProbeQueue:
    """Fork: CHECK_ENGINE_SESSIONS probes at once on each dedicated checking
    engine (ACE_CHECK_ENGINE_URL plus CHECK_ENGINE_EXTRA_URLS). Measured on the
    device: one engine served four sessions at once without errors, five or
    more lost sessions. Without a dedicated engine, one slot as upstream."""
    main = os.environ.get('ACE_CHECK_ENGINE_URL', '').strip()
    if not main:
        return ProbeQueue()
    engines = [main] + [url.strip() for url in os.environ.get('CHECK_ENGINE_EXTRA_URLS', '').split(',') if url.strip()]
    try:
        sessions = max(1, int(os.environ.get('CHECK_ENGINE_SESSIONS', '1')))
    except ValueError:
        sessions = 1
    if sessions == 1 and len(engines) == 1:
        return ProbeQueue()
    queue = ProbeQueue(engines=engines, sessions_per_engine=sessions)
    # Fork: CHECK_SLOTS_WHILE_WATCHING lets a light checker (outpace) keep
    # more than one background probe while someone watches (default one).
    try:
        while_watching = max(1, int(os.environ.get('CHECK_SLOTS_WHILE_WATCHING', '1')))
    except ValueError:
        while_watching = 1
    queue._background_limit = lambda: background_slots(queue.slots, while_watching)
    return queue


probe_queue = queue_from_environment()
