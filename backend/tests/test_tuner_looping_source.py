"""A source that keeps repeating itself is left when another one can be tried.

24-11: a source jumped back 27 times in 8 minutes (the same few seconds of a
match over and over) and the relay kept it, because jumping back was only
written down. It was also chosen again 5 minutes later. The relay now leaves
a looping source when another one not tried yet is not set aside, keeps it
as the last resort, and sets it aside for 30 minutes.
On that night the channel had no other live source: leaving it for dead ones
would have ended the channel, worse than a picture that jumps back.
"""
import asyncio
from unittest.mock import Mock

import pytest

from app.services.set_aside_sources import LOOPING, NO_DATA, SetAsideSources, set_aside_sources
from app.services.stream_relay import EngineStreamError, RelayRegistry
from app.services.tuner_playback_service import relay_ranked_streams

# Each chunk carries a PCR: steady, then two jumps back of 5.5 s (too small
# for an early loop, so it takes the second one to turn jumpy).
_LOOP = (100.0, 100.5, 95.0, 95.5, 90.0, 90.5)


@pytest.fixture(autouse=True)
def _past_the_prebuffer(monkeypatch):
    """These sources loop at once; the small jumps of the engine's prebuffer
    are a separate test (test_ts_clock)."""
    from app.services import ts_clock
    monkeypatch.setattr(ts_clock, 'PREBUFFER_SECONDS', 0.0)
# Steps ahead of 4 s, chunk after chunk: stuttering at the 6th step.
_STUTTER = tuple(10.0 + 4 * i for i in range(12))


def _ts(pcr_seconds, pid=0x100):
    base = int(pcr_seconds * 90000) & ((1 << 33) - 1)
    pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                 ((base & 1) << 7) | 0x7E, 0x00])
    adaptation = bytes([7, 0x10]) + pcr
    head = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF, 0x30])
    packet = head + adaptation + bytes(184 - len(adaptation))
    filler = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF, 0x10]) + bytes(184)
    return packet + filler


def _relay(calls, sources):
    async def relay(_engine, content_id, _label, **kwargs):
        calls.append(content_id)
        kind = sources[content_id]
        if kind == 'dead':
            await asyncio.sleep(10)
        pcrs = _LOOP if kind == 'loop' else _STUTTER if kind == 'stutter' else (10.0, 10.5, 11.0, 11.5)
        for i, t in enumerate(pcrs):
            yield _ts(t)
    return relay


async def _play(channel, **kwargs):
    registry = RelayRegistry()
    claim = registry.try_open(channel[0], 'viewer', 1)
    received = []
    with pytest.raises(EngineStreamError):
        async for chunk in relay_ranked_streams(Mock(), channel, 'viewer', claim, registry=registry,
                                                attempt_seconds=0.2, startup_budget_seconds=1,
                                                switch_midstream=True, **kwargs):
            received.append(chunk)
    return received


@pytest.mark.asyncio
async def test_a_looping_source_is_left_for_one_not_tried_yet(monkeypatch):
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop', 'good': 'good'}))
    received = await _play(['loop', 'good'])
    # Four chunks of the loop (left at the second jump back), then all of the
    # good one, twice (it ended: tried once more). When the good one ends
    # too, the loop is the last resort.
    assert calls == ['loop', 'good', 'good', 'loop']
    assert len(received) == 4 + 4 + 4 + 6
    assert set_aside_sources.is_set_aside('loop')


@pytest.mark.asyncio
async def test_when_the_others_are_dead_the_looping_source_comes_back(monkeypatch):
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop', 'dead': 'dead'}))
    received = await _play(['loop', 'dead'])
    # Back on the loop after the dead one, and this time it is played to its end.
    assert calls == ['loop', 'dead', 'loop']
    assert len(received) == 4 + 6


@pytest.mark.asyncio
async def test_a_looping_source_alone_is_never_left(monkeypatch):
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop'}))
    received = await _play(['loop'])
    assert calls == ['loop'] and len(received) == 6


@pytest.mark.asyncio
async def test_a_looping_source_is_left_even_for_one_set_aside(monkeypatch):
    # Set aside is behind, never out (27-11): a source that loops is not kept
    # for half an hour while another one is there to try.
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop', 'good': 'good'}))
    set_aside_sources.record('good', NO_DATA)
    received = await _play(['loop', 'good'])
    # Left at its second jump back, as with a source not set aside.
    assert calls == ['loop', 'good', 'good', 'loop']
    assert len(received) == 4 + 4 + 4 + 6


@pytest.mark.asyncio
async def test_without_midstream_switching_a_looping_source_is_only_kept_behind(monkeypatch):
    # Leaving would end the response, and Kodi goes back to its menu: the
    # loop plays out and is only kept behind the others.
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop', 'good': 'good'}))
    registry = RelayRegistry()
    claim = registry.try_open('loop', 'viewer', 1)
    received = [chunk async for chunk in relay_ranked_streams(
        Mock(), ['loop', 'good'], 'viewer', claim, registry=registry,
        attempt_seconds=0.2, startup_budget_seconds=1, switch_midstream=False)]
    assert calls == ['loop'] and len(received) == 6
    assert set_aside_sources.order(['loop', 'good']) == ['good', 'loop']


def test_a_looping_source_stays_behind_the_others_for_half_an_hour():
    now = [5000.0]
    memory = SetAsideSources(clock=lambda: now[0])
    memory.record('loop', LOOPING)
    # A shorter set-aside later does not cut the half hour short.
    now[0] += 60
    memory.record('loop', NO_DATA)
    now[0] += 25 * 60
    assert memory.is_set_aside('loop')
    assert memory.order(['loop', 'other']) == ['other', 'loop']
    now[0] += 6 * 60
    assert not memory.is_set_aside('loop')


@pytest.mark.asyncio
async def test_a_looping_source_the_viewer_left_is_kept_behind_too(monkeypatch):
    # 24-11: the loop ended with the viewer changing channel, nothing was
    # written against it, and the relay chose it first five minutes later.
    import app.services.tuner_playback_service as playback
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'loop': 'loop'}))
    registry = RelayRegistry()
    claim = registry.try_open('loop', 'viewer', 1)
    # Alone, so the loop is not left; the viewer leaves after it has turned jumpy.
    stream = relay_ranked_streams(Mock(), ['loop'], 'viewer', claim, registry=registry,
                                  attempt_seconds=0.2, startup_budget_seconds=1, switch_midstream=True)
    for _ in range(5):
        await anext(stream)
    await stream.aclose()
    assert set_aside_sources.order(['loop', 'other']) == ['other', 'loop']


@pytest.mark.asyncio
async def test_a_stuttering_source_is_left_and_counts_as_one_failure(monkeypatch):
    # 25-11: a source stepped ahead 52 times in 21 min; the viewer saw it
    # stop and jump. It is left for one not tried yet and kept as the last
    # resort. Leaving it is one failure (27-11), not a set-aside of its own.
    import app.services.tuner_playback_service as playback
    import app.services.ts_clock as ts_clock
    # The fake source sends its steps back to back; count them as if Kodi had
    # waited before each one (26-11: only a step after a wait counts).
    monkeypatch.setattr(ts_clock, 'VISIBLE_WAIT_SECONDS', 0.0)
    calls = []
    monkeypatch.setattr(playback, 'relay_engine_stream', _relay(calls, {'stut': 'stutter', 'good': 'good'}))
    received = await _play(['stut', 'good'])
    assert calls == ['stut', 'good', 'good', 'stut']
    # Left at the 6th step (7th chunk); the last resort plays it out.
    assert len(received) == 6 + 4 + 4 + 12
    assert not set_aside_sources.is_set_aside('stut')


@pytest.mark.asyncio
async def test_a_source_with_a_flapping_clock_is_left_for_one_not_tried_yet(monkeypatch):
    # 10-12: a source danced between clock bases for six minutes and the
    # relay kept it, because a new base is not a jump back.
    import app.services.tuner_playback_service as playback
    from app.services import ts_clock
    monkeypatch.setattr(ts_clock, 'FLAP_MIN_GAP_SECONDS', 0.0)
    calls = []
    flap = (10.0, 5000.0, 10.0, 5000.0, 10.0, 5000.0, 10.0, 5000.0)

    async def relay(_engine, content_id, _label, **kwargs):
        calls.append(content_id)
        for t in (flap if content_id == 'flap' else (10.0, 10.5, 11.0, 11.5)):
            yield _ts(t)

    monkeypatch.setattr(playback, 'relay_engine_stream', relay)
    received = await _play(['flap', 'good'])
    # Four chunks (the join, then left at the third change), then the good one, twice (it
    # ended: tried once more), then the flapping one as the last resort.
    assert calls == ['flap', 'good', 'good', 'flap']
    assert len(received) == 4 + 4 + 4 + 8
    assert set_aside_sources.is_set_aside('flap')
