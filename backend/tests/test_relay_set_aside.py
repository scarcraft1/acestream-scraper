"""The relay with the set-aside memory (Óscar, 27-11).

- A cut, an engine refusal or error and an empty session weigh the same: the
  same source is tried once more after a pause, and three of them within ten
  minutes set it aside for half an hour.
- No byte in the whole start time sets it aside at once, without a retry.
- Leaving a source for stutter is one failure.
"""
import time

import pytest

from app.services.engine_client import EngineRefusedError, EngineUnavailableError
from app.services.set_aside_sources import SetAsideSources
from app.services.stream_relay import EngineStreamError, RelayRegistry
from app.services import tuner_playback_service as playback
from app.services.tuner_playback_service import relay_ranked_streams
from fake_source_reader import FakeReader


class ScriptedReader(FakeReader):
    """Each read of a source plays the next of its scripts; the last one repeats."""

    def __init__(self, scripts):
        super().__init__()
        self.per_read = {cid: list(reads) for cid, reads in scripts.items()}
        self.opened_at = []

    def read(self, content_id, attempt):
        self.opened.append(content_id)
        self.opened_at.append(time.monotonic())
        reads = self.per_read.get(content_id, [[]])
        script = reads.pop(0) if len(reads) > 1 else reads[0]
        return self._play(content_id, list(script))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _relay(reader, sources, set_aside, **kwargs):
    registry = RelayRegistry()
    claim = registry.try_open(sources[0], 'viewer', 1)
    options = dict(attempt_seconds=0.3, startup_budget_seconds=3)
    options.update(kwargs)
    return relay_ranked_streams(None, sources, 'viewer', claim, registry=registry, reader=reader,
                                set_aside=set_aside, **options)


async def _drain(stream):
    received = []
    with pytest.raises(EngineStreamError):
        async for chunk in stream:
            received.append(chunk)
    return received


@pytest.mark.asyncio
async def test_a_refused_source_is_tried_once_more_after_the_pause_then_the_next():
    reader = ScriptedReader({'a': [[EngineRefusedError('no')]], 'b': [[b'video']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.2)
    first = await anext(_relay(reader, ['a', 'b'], set_aside))
    assert first == b'video'
    assert reader.opened == ['a', 'a', 'b']
    assert reader.opened_at[1] - reader.opened_at[0] >= 0.2
    # Two failures: not set aside yet.
    assert not set_aside.is_set_aside('a')


@pytest.mark.asyncio
async def test_the_retry_can_bring_the_source_back():
    reader = ScriptedReader({'a': [[EngineRefusedError('no')], [b'video']], 'b': [[b'other']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    assert await anext(_relay(reader, ['a', 'b'], set_aside)) == b'video'
    assert reader.opened == ['a', 'a']


@pytest.mark.asyncio
async def test_an_empty_session_with_other_sources_left_is_retried_after_the_pause_too():
    reader = ScriptedReader({'a': [[]], 'b': [[b'video']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    assert await anext(_relay(reader, ['a', 'b'], set_aside)) == b'video'
    assert reader.opened == ['a', 'a', 'b']


@pytest.mark.asyncio
async def test_no_retry_when_the_pause_does_not_fit_in_the_startup_budget():
    reader = ScriptedReader({'a': [[EngineRefusedError('no')]], 'b': [[b'video']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=5.0)
    assert await anext(_relay(reader, ['a', 'b'], set_aside, startup_budget_seconds=2)) == b'video'
    assert reader.opened == ['a', 'b']


@pytest.mark.asyncio
async def test_a_source_that_sends_nothing_is_set_aside_at_once_and_not_retried():
    reader = ScriptedReader({'a': [[10]], 'b': [[b'video']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    assert await anext(_relay(reader, ['a', 'b'], set_aside, attempt_seconds=0.2)) == b'video'
    assert reader.opened == ['a', 'b']
    assert set_aside.is_set_aside('a')


@pytest.mark.asyncio
async def test_a_silent_source_cut_short_by_the_channel_budget_is_not_set_aside():
    # Pipepito's review of the ten-minute cooldown (30-11): a source that did
    # not get its whole start time says nothing about itself.
    reader = ScriptedReader({'a': [[10]], 'b': [[10]]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    outcomes = []
    playback.set_outcome_recorder(lambda cid, tv, outcome, **kw: outcomes.append((cid, outcome)))
    try:
        await _drain(_relay(reader, ['a', 'b'], set_aside, attempt_seconds=0.3, startup_budget_seconds=0.45))
    finally:
        playback.set_outcome_recorder(None)
    assert reader.opened == ['a', 'b']
    assert set_aside.is_set_aside('a')
    assert not set_aside.is_set_aside('b')
    # Nothing is written for it either: stream_attempts.outcome is NOT NULL (30-11, local Kodi).
    assert outcomes == [('a', 'no_data')]


@pytest.mark.asyncio
async def test_a_silent_source_that_kodis_second_get_goes_on_with_is_still_set_aside():
    # The box, 30-11: the second GET took over the first source with what was
    # left of its start time, and its silence was read as cut short.
    import asyncio
    reader = ScriptedReader({'a': [[10]], 'b': [[b'video']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    key = ('viewer', 1)
    first_opening, _ = playback.take_over_opening(key)
    first = _relay(reader, ['a', 'b'], set_aside, opening=first_opening)
    first_task = asyncio.ensure_future(anext(first))
    await asyncio.sleep(0.1)
    second_opening, previous = playback.take_over_opening(key)
    # Kodi closes its first GET once it has bytes (the waiting card).
    first_task.cancel()
    with pytest.raises(BaseException):
        await first_task
    await first.aclose()
    assert not set_aside.is_set_aside('a')
    order, resume_deadline, skip = playback.resume_order(['a', 'b'], previous)
    second = _relay(reader, order, set_aside, opening=second_opening, resume_deadline=resume_deadline, skip=skip,
                    resume_full_time=previous.current_full_time)
    assert await anext(second) == b'video'
    assert reader.opened == ['a', 'a', 'b']
    assert set_aside.is_set_aside('a')
    await second.aclose()


@pytest.mark.asyncio
async def test_three_failures_within_ten_minutes_set_the_source_aside():
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    reader = ScriptedReader({'a': [[EngineRefusedError('no')]], 'b': [[b'video']]})
    await anext(_relay(reader, ['a', 'b'], set_aside))
    assert not set_aside.is_set_aside('a')
    reader = ScriptedReader({'a': [[EngineRefusedError('no')]], 'b': [[b'video']]})
    await anext(_relay(reader, ['a', 'b'], set_aside))
    assert set_aside.is_set_aside('a')


@pytest.mark.asyncio
async def test_a_cut_after_playing_is_retried_on_the_same_source_midstream():
    reader = ScriptedReader({'a': [[b'one', EngineStreamError('cut')], [b'two']], 'b': [[b'other']]})
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    received = await _drain(_relay(reader, ['a', 'b'], set_aside, switch_midstream=True))
    assert received[:2] == [b'one', b'two']
    assert reader.opened[:2] == ['a', 'a']


@pytest.mark.asyncio
async def test_a_set_aside_source_is_still_tried_when_nothing_else_is_left():
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    set_aside.record('a', 'no_data')
    reader = ScriptedReader({'a': [[b'video']]})
    assert await anext(_relay(reader, ['a'], set_aside)) == b'video'


@pytest.mark.asyncio
async def test_the_relay_keeps_the_order_it_is_given():
    # The order (a choice by hand first, set-aside sources behind) is the
    # candidate readers' and the session's; the relay does not undo it.
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    set_aside.record('chosen', 'looping')
    reader = ScriptedReader({'chosen': [[b'video']], 'b': [[b'other']]})
    assert await anext(_relay(reader, ['chosen', 'b'], set_aside)) == b'video'
    assert reader.opened == ['chosen']


@pytest.mark.asyncio
async def test_an_engine_that_is_down_says_nothing_about_the_source():
    # No pause, no retry, no set-aside: the next source (an HTTP one, say)
    # is tried at once.
    set_aside = SetAsideSources(clock=Clock(), retry_pause=5.0)
    for _ in range(3):
        reader = ScriptedReader({'a': [[EngineUnavailableError('down')]], 'url:b': [[b'video']]})
        started = time.monotonic()
        assert await anext(_relay(reader, ['a', 'url:b'], set_aside, startup_budget_seconds=10)) == b'video'
        assert reader.opened == ['a', 'url:b']
        assert time.monotonic() - started < 1
    assert not set_aside.is_set_aside('a')


@pytest.mark.asyncio
async def test_a_source_already_set_aside_still_gets_its_one_more_try():
    # Chosen by hand, or the only one left: set aside, but tried, and a cut
    # gets the retry like any other.
    set_aside = SetAsideSources(clock=Clock(), retry_pause=0.05)
    set_aside.record('a', 'looping')
    reader = ScriptedReader({'a': [[EngineRefusedError('no')], [b'video']], 'b': [[b'other']]})
    assert await anext(_relay(reader, ['a', 'b'], set_aside)) == b'video'
    assert reader.opened == ['a', 'a']
