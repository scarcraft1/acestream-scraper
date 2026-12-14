"""Kodi opens a channel with a HEAD and two GETs, closing the first early.

Real pieces: EngineClient against a fake engine that records getstream and
stop, relay_engine_stream and relay_ranked_streams; the client leaves through
an anyio cancellation, as the server does, followed by the response's
shielded close (ClosingStreamingResponse). The second GET must keep its
session, and every session must be stopped once the last client is gone.
"""
import asyncio
import time

import anyio
import httpx
import pytest

import app.services.tuner_playback_service as playback
from app.services import engine_client as engine_module
from app.services.engine_client import EngineClient
from app.services.stream_relay import RelayRegistry

CID = "d" * 40


@pytest.fixture
def engine(monkeypatch):
    events = []
    t0 = time.monotonic()
    base = "http://engine:%d" % (20000 + id(events) % 20000)   # own source ownership per test

    def handler(request):
        now = round(time.monotonic() - t0, 3)
        if request.url.path == "/ace/getstream":
            pid = request.url.params["pid"]
            events.append((now, "start", pid))
            return httpx.Response(200, json={"response": {
                "playback_url": f"{base}/ace/r/x/{pid}", "stat_url": f"{base}/ace/stat/x/s",
                "command_url": f"{base}/ace/cmd/x/{pid}", "is_live": 1}, "error": None})
        events.append((now, "stop", request.url.path.rsplit("/", 1)[-1]))
        return httpx.Response(200, json={"response": "ok", "error": None})

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(engine_module.httpx, "Client", lambda *a, **k: real_client(transport=transport))

    async def video(request):
        # Whole relay chunks: the reader hands on CHUNK_SIZE blocks.
        for _ in range(200):
            yield (b"\x47" + bytes(187)) * 349
            await asyncio.sleep(0.02)

    readings = []

    def play(request):
        # Reads listed in factory.empty (1-based) end at once without a byte.
        readings.append(request.url.path)
        if len(readings) in factory.empty:
            return httpx.Response(200, content=b"")
        if len(readings) in factory.broken:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
        return httpx.Response(200, content=video(request))

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(play), **kwargs)
    factory.empty = set()
    factory.broken = set()

    def new_engine():
        return EngineClient(base, client=real_client(transport=transport))
    return new_engine, factory, events


async def _kodi_get(new_engine, factory, registry, seconds, candidates=(CID,)):
    """One GET as the route serves it, consumed until the client leaves (anyio
    cancellation), then the response's shielded close."""
    claim = registry.try_open(CID, "tuner:kodi", 4)
    stream = playback.relay_ranked_streams(new_engine(), list(candidates), "tuner:kodi", claim, registry=registry,
                                           client_factory=factory)
    got = 0
    with anyio.move_on_after(seconds):
        async for chunk in stream:
            got += len(chunk)
    with anyio.CancelScope(shield=True):
        await stream.aclose()
    return got


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["second_opens_after_first_closed", "overlapping"])
async def test_the_second_get_keeps_its_session_and_every_session_is_stopped(engine, monkeypatch, order):
    """Kodi closes the first GET and then opens the second (measured); the
    overlapping order is covered too."""
    new_engine, factory, events = engine
    monkeypatch.setattr(playback, "STOP_LINGER_SECONDS", 0.3)
    registry = RelayRegistry()
    if order == "overlapping":
        first = asyncio.ensure_future(_kodi_get(new_engine, factory, registry, 0.3))
        await asyncio.sleep(0.2)
        second = await _kodi_get(new_engine, factory, registry, 1.5)
        await first
    else:
        await _kodi_get(new_engine, factory, registry, 0.2)
        second = await _kodi_get(new_engine, factory, registry, 1.5)
    await asyncio.sleep(0.6)                       # linger and the deferred stop
    starts = [e for e in events if e[1] == "start"]
    stops = [e for e in events if e[1] == "stop"]
    assert len(starts) == 2
    # Nothing stopped while the second GET was playing...
    assert all(t >= 1.5 for t, _, _ in stops), events
    # ...and both sessions are stopped once it is gone.
    assert {pid for _, _, pid in stops} == {pid for _, _, pid in starts}, events
    assert second > 1_000_000              # the second GET played


@pytest.mark.asyncio
async def test_three_gets_within_a_second_share_one_engine_session(engine, monkeypatch):
    """01-12/02-12: Kodi sent 3-4 GETs within a second for one opening, each
    start took a new pid and parked the one before, and 3-4 engine sessions
    ran on the same source. A source with a session no reader holds is asked
    for again with that session's pid: the engine hands back the same one."""
    new_engine, factory, events = engine
    monkeypatch.setattr(playback, "STOP_LINGER_SECONDS", 0.3)
    registry = RelayRegistry()
    await _kodi_get(new_engine, factory, registry, 0.2)
    await _kodi_get(new_engine, factory, registry, 0.2)
    third = await _kodi_get(new_engine, factory, registry, 1.5)
    await asyncio.sleep(0.6)                       # linger and the deferred stop
    starts = [e for e in events if e[1] == "start"]
    stops = [e for e in events if e[1] == "stop"]
    assert len(starts) == 3
    assert len({pid for _, _, pid in starts}) == 1, events
    # Nothing stopped while the GETs came and the third played; one stop at the end.
    assert len(stops) == 1 and stops[0][2] == starts[0][2], events
    assert all(t >= 1.9 for t, _, _ in stops), events
    assert third > 1_000_000


@pytest.mark.asyncio
async def test_an_empty_start_on_a_warm_session_is_retried_at_once_with_its_pid(engine, monkeypatch):
    """02-12: the last of Kodi's GETs read nothing (upstream_eof
    phase=starting) after 0.2 s; it stopped every parked session and, with
    another candidate left, the source came back cold 7 s later. With a warm
    session the same source is asked again at once, with the same pid, and
    nothing is stopped."""
    new_engine, factory, events = engine
    monkeypatch.setattr(playback, "STOP_LINGER_SECONDS", 0.3)
    other = "e" * 40
    factory.empty = {2}                            # the second GET's first read is empty
    registry = RelayRegistry()
    await _kodi_get(new_engine, factory, registry, 0.2)
    second = await _kodi_get(new_engine, factory, registry, 1.5, candidates=(CID, other))
    await asyncio.sleep(0.6)
    starts = [e for e in events if e[1] == "start"]
    stops = [e for e in events if e[1] == "stop"]
    assert len(starts) == 3 and len({pid for _, _, pid in starts}) == 1, events
    assert all(t >= 1.6 for t, _, _ in stops) and len(stops) == 1, events
    assert second > 1_000_000


@pytest.mark.asyncio
async def test_a_warm_session_that_fails_before_its_first_byte_gives_way_to_a_new_pid_at_once(engine, monkeypatch):
    """03-12 on the box: Kodi's second GET took the parked session back, the
    engine answered getstream and the 302, and the stream itself failed. The
    relay stopped that session and tried the source again 7 s later, twice in
    one opening (25 s to the picture). Now the source is asked again at once
    with a new pid, and nothing is stopped while the viewer is there."""
    from app.services.set_aside_sources import RETRY_PAUSE_SECONDS, set_aside_sources
    new_engine, factory, events = engine
    monkeypatch.setattr(playback, "STOP_LINGER_SECONDS", 0.3)
    monkeypatch.setattr(set_aside_sources, "retry_pause", RETRY_PAUSE_SECONDS)   # the real 7 s
    factory.broken = {2}                           # the second GET's warm read fails
    registry = RelayRegistry()
    await _kodi_get(new_engine, factory, registry, 0.2)
    started = time.monotonic()
    second = await _kodi_get(new_engine, factory, registry, 1.5)
    await asyncio.sleep(0.6)
    starts = [e for e in events if e[1] == "start"]
    stops = [e for e in events if e[1] == "stop"]
    pids = [pid for _, _, pid in starts]
    assert len(starts) == 3, events
    assert pids[1] == pids[0] and pids[2] != pids[0], events      # warm, then a new pid
    assert second > 1_000_000 and time.monotonic() - started < 3   # no 7 s pause
    # Nothing stopped while the second GET played; both sessions stopped after.
    assert all(t >= 1.6 for t, _, _ in stops), events
    assert {pid for _, _, pid in stops} == set(pids), events


# --- an engine session that is empty at once ---------------------------------

def _empty_then(monkeypatch, outcomes, delay=0):
    calls = []

    async def relay(_engine, content_id, _label, **kwargs):
        calls.append(content_id)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        await asyncio.sleep(delay)
        if outcome == 'empty':
            return
        yield b'video'
    monkeypatch.setattr(playback, 'relay_engine_stream', relay)
    monkeypatch.setattr(playback, 'ATTEMPT_SECONDS', 1)
    monkeypatch.setattr(playback, 'STARTUP_BUDGET_SECONDS', 2)
    return calls


@pytest.mark.asyncio
async def test_a_session_empty_at_start_is_retried_once(monkeypatch):
    """Seen with Kodi (intermittent): the engine answered 200 and closed at
    once for the second GET's session; with one source the channel failed."""
    from unittest.mock import Mock
    calls = _empty_then(monkeypatch, ['empty', 'video'])
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    first = await anext(playback.relay_ranked_streams(Mock(), [CID], 'kodi', claim, registry=registry))
    assert first == b'video' and calls == [CID, CID]


@pytest.mark.asyncio
async def test_only_once(monkeypatch):
    from unittest.mock import Mock
    from app.services.stream_relay import EngineStreamError
    calls = _empty_then(monkeypatch, ['empty'])
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    with pytest.raises(EngineStreamError):
        await anext(playback.relay_ranked_streams(Mock(), [CID], 'kodi', claim, registry=registry))
    assert calls == [CID, CID]


@pytest.mark.asyncio
async def test_a_source_that_takes_long_to_end_is_retried_after_the_pause_as_a_failure(monkeypatch):
    """Not empty at once: not the double GET's race but a failure like any
    other (27-11), so the same source again after the relay's pause."""
    import time
    from unittest.mock import Mock
    from app.services.set_aside_sources import SetAsideSources
    monkeypatch.setattr(playback, 'EMPTY_START_RETRY_SECONDS', 0.05)
    calls = _empty_then(monkeypatch, ['empty', 'video'], delay=0.1)
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    memory = SetAsideSources(retry_pause=0.3)
    started = time.monotonic()
    first = await anext(playback.relay_ranked_streams(Mock(), [CID], 'kodi', claim, registry=registry,
                                                      set_aside=memory))
    assert first == b'video' and calls == [CID, CID]
    assert time.monotonic() - started >= 0.1 + 0.3 + 0.1
    assert not memory.is_set_aside(CID)


@pytest.mark.asyncio
async def test_a_warm_session_empty_twice_is_asked_once_more_with_a_new_pid(engine, monkeypatch):
    """13-12 on the box, three openings: Kodi's third GET took the parked
    session back, it was empty, the retry with the same pid was empty too,
    and the channel dropped the source (its others were dead) that played
    when opened by hand. Now a new pid after a short pause, before any
    other source."""
    new_engine, factory, events = engine
    monkeypatch.setattr(playback, "STOP_LINGER_SECONDS", 0.3)
    monkeypatch.setattr(playback, "EMPTY_COLD_RETRY_PAUSE", 0.1)
    other = "e" * 40
    factory.empty = {3, 4}                         # the third GET: warm empty, warm empty again
    registry = RelayRegistry()
    await _kodi_get(new_engine, factory, registry, 0.2)
    await _kodi_get(new_engine, factory, registry, 0.2)
    third = await _kodi_get(new_engine, factory, registry, 1.5, candidates=(CID, other))
    await asyncio.sleep(0.6)
    starts = [e for e in events if e[1] == "start"]
    pids = [pid for _, _, pid in starts]
    assert len(starts) == 5, events
    assert len(set(pids[:4])) == 1 and pids[4] != pids[0], events      # warm ×4, then a new pid
    assert third > 1_000_000
    # Every session stopped once the viewer is gone.
    assert {pid for _, kind, pid in events if kind == "stop"} == set(pids), events


def _warm_then(monkeypatch, script):
    """``script`` maps a source to what each of its reads does in turn: 'warm'
    (a warm session ended empty), 'empty' or 'video'."""
    from app.services.stream_relay import WarmSessionEmpty
    calls = []

    async def relay(_engine, content_id, _label, **kwargs):
        calls.append(content_id)
        steps = script[content_id]
        step = steps[min(calls.count(content_id), len(steps)) - 1]
        await asyncio.sleep(0)
        if step == 'warm':
            raise WarmSessionEmpty("warm session ended empty")
        if step == 'empty':
            return
        yield b'video'
    monkeypatch.setattr(playback, 'relay_engine_stream', relay)
    monkeypatch.setattr(playback, 'ATTEMPT_SECONDS', 1)
    monkeypatch.setattr(playback, 'STARTUP_BUDGET_SECONDS', 2)
    monkeypatch.setattr(playback, 'EMPTY_COLD_RETRY_PAUSE', 0.05)
    return calls


@pytest.mark.asyncio
async def test_a_source_empty_even_with_a_new_pid_is_tried_again_after_the_others(monkeypatch):
    """Not dropped for the opening: once the other sources fail it gets one
    more try, and a newer GET of the opening does not skip it."""
    from unittest.mock import Mock
    other = 'e' * 40
    calls = _warm_then(monkeypatch, {CID: ['warm', 'warm', 'empty', 'video'], other: ['empty']})
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    opening = playback.ChannelOpening()
    first = await anext(playback.relay_ranked_streams(Mock(), [CID, other], 'kodi', claim, registry=registry,
                                                      opening=opening))
    assert first == b'video'
    assert calls[:3] == [CID, CID, CID] and calls[-1] == CID and other in calls[3:-1], calls
    assert CID not in opening.failed


@pytest.mark.asyncio
async def test_a_source_empty_every_time_gets_only_one_more_try(monkeypatch):
    from unittest.mock import Mock
    from app.services.stream_relay import EngineStreamError
    other = 'e' * 40
    calls = _warm_then(monkeypatch, {CID: ['warm', 'warm', 'empty'], other: ['empty']})
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    with pytest.raises(EngineStreamError):
        await anext(playback.relay_ranked_streams(Mock(), [CID, other], 'kodi', claim, registry=registry))
    assert calls.count(CID) == 4, calls


@pytest.mark.asyncio
async def test_the_source_a_get_resumed_from_empty_twice_gets_a_pause_and_another_try(monkeypatch):
    """14-12 on the box, Kodi's guide: the warm session was empty, the retry
    (already a new pid) was empty too, and the channel dropped the source.
    For the source the GET resumed from, a pause and one more try first."""
    from unittest.mock import Mock
    other = 'e' * 40
    calls = _warm_then(monkeypatch, {CID: ['warm', 'empty', 'video'], other: ['empty']})
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    opening = playback.ChannelOpening(resumed_from=CID)
    first = await anext(playback.relay_ranked_streams(Mock(), [CID, other], 'kodi', claim, registry=registry,
                                                      opening=opening))
    assert first == b'video' and calls == [CID, CID, CID], calls


@pytest.mark.asyncio
async def test_a_plain_empty_retry_of_a_source_not_resumed_from_still_fails(monkeypatch):
    from unittest.mock import Mock
    other = 'e' * 40
    calls = _warm_then(monkeypatch, {CID: ['warm', 'empty', 'video'], other: ['video']})
    registry = RelayRegistry()
    claim = registry.try_open(CID, 'kodi', 1)
    first = await anext(playback.relay_ranked_streams(Mock(), [CID, other], 'kodi', claim, registry=registry,
                                                      opening=playback.ChannelOpening()))
    assert first == b'video' and calls == [CID, CID, other], calls
