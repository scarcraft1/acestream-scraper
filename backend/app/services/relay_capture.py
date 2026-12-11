"""Fork: keep the last minutes a TV relay sent to its viewer, to save on demand.

A viewer saw a spinner with jumps for minutes during matches, and none of the
faults made up by hand reproduced it (09-12). So while a channel plays, the
relay keeps what it sent in memory (``TUNER_CAPTURE_MB``, off at 0, the
default); ``POST /tuner/capture`` writes each relay's memory to
``TUNER_CAPTURE_DIR`` and goes on writing for ``TUNER_CAPTURE_AFTER_SECONDS``.
Next to each ``.ts`` an ``.idx`` gives every chunk's arrival (seconds from the
first kept chunk, offset, length): bursts and silences are part of the fault.
Only the last ``TUNER_CAPTURE_KEEP`` captures are kept.

Nothing here touches the bytes or slows the relay: chunks are only referenced,
and the files are written in a worker thread.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Callable, Deque, List, Optional, Tuple

import anyio

logger = logging.getLogger(__name__)

SUFFIX = '.ts'
# Captures the relay asks for by itself (not asked by hand): pruned among
# themselves, so they never push out the ones kept on purpose, and at most
# once per source in COOLDOWN_SECONDS.
AUTOMATIC_REASONS = ('clock-flapping',)
AUTOMATIC_KEEP = 5
COOLDOWN_SECONDS = 1800.0


@dataclass
class CaptureConfig:
    max_bytes: int = 0
    directory: Path = Path('/app/config/capturas')
    after_seconds: float = 60.0
    keep: int = 10

    @classmethod
    def from_env(cls) -> 'CaptureConfig':
        def number(name: str, default: float) -> float:
            try:
                return float(os.environ.get(name, default))
            except ValueError:
                logger.warning('Relay capture: %s is not a number; using %s', name, default)
                return default
        return cls(max_bytes=int(number('TUNER_CAPTURE_MB', 0) * 1024 * 1024),
                   directory=Path(os.environ.get('TUNER_CAPTURE_DIR', '/app/config/capturas')),
                   after_seconds=number('TUNER_CAPTURE_AFTER_SECONDS', 60),
                   keep=int(number('TUNER_CAPTURE_KEEP', 10)))


@dataclass
class _Writing:
    path: Path
    until: float
    origin: float
    offset: int = 0
    pending: List[Tuple[float, bytes]] = field(default_factory=list)
    # True while save() writes the memory: nothing else writes the file meanwhile.
    busy: bool = True


class _Ring:
    def __init__(self, label: str, max_bytes: int):
        self.label = label
        self.max_bytes = max_bytes
        self.chunks: Deque[Tuple[float, bytes]] = deque()
        self.size = 0
        self.writing: Optional[_Writing] = None

    def add(self, at: float, chunk: bytes) -> None:
        self.chunks.append((at, chunk))
        self.size += len(chunk)
        while self.size > self.max_bytes and len(self.chunks) > 1:
            self.size -= len(self.chunks.popleft()[1])


def _write(path: Path, origin: float, offset: int, chunks: List[Tuple[float, bytes]]) -> int:
    with open(path, 'ab') as media, open(path.with_suffix('.idx'), 'a') as index:
        for at, chunk in chunks:
            media.write(chunk)
            index.write('%.3f,%d,%d\n' % (at - origin, offset, len(chunk)))
            offset += len(chunk)
    return offset


class RelayCapture:
    def __init__(self, config: Optional[CaptureConfig] = None, clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = datetime.now):
        self._config = config
        self._clock = clock
        self._now = now
        self._rings: List[_Ring] = []
        self._lock = threading.Lock()
        self._background: set = set()
        self._asked: dict = {}

    @property
    def config(self) -> CaptureConfig:
        if self._config is None:
            self._config = CaptureConfig.from_env()
        return self._config

    @property
    def enabled(self) -> bool:
        return self.config.max_bytes > 0

    async def tap(self, stream: AsyncIterator[bytes], label: str) -> AsyncIterator[bytes]:
        """``stream`` unchanged, its chunks also kept in memory while it plays."""
        if not self.enabled:
            async for chunk in stream:
                yield chunk
            return
        ring = _Ring(label, self.config.max_bytes)
        with self._lock:
            self._rings.append(ring)
        try:
            async for chunk in stream:
                at = self._clock()
                ring.add(at, chunk)
                writing = ring.writing
                if writing is not None:
                    writing.pending.append((at, chunk))
                    if not writing.busy and (at >= writing.until
                                             or sum(len(c) for _, c in writing.pending) >= 1024 * 1024):
                        await self._flush(ring, final=at >= writing.until)
                yield chunk
        finally:
            with self._lock:
                self._rings.remove(ring)
            if ring.writing is not None:
                with anyio.CancelScope(shield=True):
                    await self._flush(ring, final=True)
            aclose = getattr(stream, 'aclose', None)
            if aclose is not None:
                with anyio.CancelScope(shield=True):
                    await aclose()

    async def _flush(self, ring: _Ring, *, final: bool) -> None:
        writing = ring.writing
        if writing is None:
            return
        while writing.busy:
            await anyio.sleep(0.05)
        chunks, writing.pending = writing.pending, []
        if final:
            ring.writing = None
        try:
            writing.offset = await anyio.to_thread.run_sync(_write, writing.path, writing.origin, writing.offset, chunks)
        except OSError as exc:
            logger.warning('Relay capture %s could not be written: %s', writing.path.name, exc)
            ring.writing = None
            return
        if final:
            logger.info('Relay capture finished path=%s bytes=%d', writing.path, writing.offset)

    async def save(self, reason: str, label: Optional[str] = None) -> List[str]:
        """Write every playing relay's memory to a new file, and keep writing
        what it sends for ``after_seconds``. A relay already being written is
        extended instead. With ``label``, only the relay with that label.
        Returns the file names."""
        if not self.enabled:
            return []
        config = self.config
        reason = re.sub(r'[^A-Za-z0-9_-]+', '-', reason)[:40] or 'manual'
        with self._lock:
            rings = [ring for ring in self._rings if label is None or ring.label == label]
        names: List[str] = []
        for ring in rings:
            until = self._clock() + config.after_seconds
            if ring.writing is not None:
                ring.writing.until = max(ring.writing.until, until)
                names.append(ring.writing.path.name)
                continue
            chunks = list(ring.chunks)
            if not chunks:
                continue
            path = config.directory / f"{self._now():%Y%m%d-%H%M%S}-{ring.label}-{reason}{SUFFIX}"
            writing = _Writing(path=path, until=until, origin=chunks[0][0])
            ring.writing = writing
            try:
                await anyio.to_thread.run_sync(lambda: config.directory.mkdir(parents=True, exist_ok=True))
                writing.offset = await anyio.to_thread.run_sync(_write, path, writing.origin, 0, chunks)
            except OSError as exc:
                logger.warning('Relay capture %s could not be written: %s', path.name, exc)
                ring.writing = None
                continue
            finally:
                writing.busy = False
            logger.info('Relay capture started path=%s reason=%s kept_bytes=%d kept_seconds=%.0f',
                        path, reason, writing.offset, chunks[-1][0] - chunks[0][0])
            names.append(path.name)
        if names:
            await anyio.to_thread.run_sync(self._prune)
        return names

    def save_soon(self, reason: str, label: Optional[str] = None, key: Optional[str] = None) -> None:
        """``save`` in the background, for a caller that must not wait or fail
        (the clock watch asking for a capture of a broken source). Does nothing
        when capture is off or there is no running loop; a failure is logged.
        With ``key`` (a source), once per COOLDOWN_SECONDS."""
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if key is not None:
            now = self._clock()
            self._asked = {k: t for k, t in self._asked.items() if now - t < COOLDOWN_SECONDS}
            if (reason, key) in self._asked:
                return
            self._asked[(reason, key)] = now
        task = loop.create_task(self._save_quietly(reason, label))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _save_quietly(self, reason: str, label: Optional[str]) -> None:
        try:
            await self.save(reason, label)
        except Exception as exc:  # a capture never affects the relay
            logger.warning('Relay capture on %s failed: %s', reason, exc)

    def _prune(self) -> None:
        files = sorted(self.config.directory.glob('*' + SUFFIX))
        automatic = [f for f in files if f.stem.endswith(AUTOMATIC_REASONS)]
        by_hand = [f for f in files if f not in automatic]
        doomed = (by_hand[:max(0, len(by_hand) - self.config.keep)]
                  + automatic[:max(0, len(automatic) - min(self.config.keep, AUTOMATIC_KEEP))])
        for old in doomed:
            for path in (old, old.with_suffix('.idx')):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass


relay_capture = RelayCapture()
