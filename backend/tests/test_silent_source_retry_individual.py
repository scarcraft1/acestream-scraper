"""A loose source (/tuner/stream/<id>.ts) that has played and goes silent is asked again.

Measured on the 10-12 match: the engine stopped delivering for 30 s twice,
the relay cut the response (``ReadTimeout route=individual``), Kodi stopped,
and the viewer reopened it by hand 10 s later: data came back in ~25 s. The
channel route never behaves like that (it retries or switches source), so the
loose route now keeps the response, shows the waiting card, closes the engine
session and asks the SAME source again, up to RETRY_MAX_ATTEMPTS times or
RETRY_WINDOW_SECONDS in all.

Through the route, the real engine adapter (httpx) and a local HTTP server,
thresholds scaled 30x down: raw silence 30 s -> 1 s, played 30 s -> 1 s, card
midstream 25 s -> 0.5 s.
"""
import asyncio
import logging
import re
import time
from types import SimpleNamespace

import httpx
import pytest

from app.api.endpoints import tuner
from app.api.error_handlers import APIError
from app.services import attempt_end, source_silence, stream_relay, tuner_playback_service as playback
from app.services.engine_client import EngineSession
from app.services.presence import NO_PROFILE, presence
from app.services.stream_relay import relay_registry

SRC = 'c' * 40
VIDEO = (b'G\x40\x11\x10' + bytes(184)) * 350      # >= the relay's 64 KB chunk


def _is_video(chunk: bytes) -> bool:
    return chunk.count(b'G\x40\x11\x10') >= 100


class FakeEngine:
    use_acexy = False

    def __init__(self, port, start_delays=None):
        self.engine_url = 'http://127.0.0.1:%d' % port
        self.events = []
        self.start_delays = start_delays or {}      # nth start (1-based) -> seconds it takes

    def start(self, content_id, *, startup_deadline=None):
        self.events.append('start')
        time.sleep(self.start_delays.get(self.events.count('start'), 0))
        url = '%s/ace/r/%s' % (self.engine_url, content_id)
        return EngineSession(content_id=content_id, pid='p', playback_url=url, stat_url=url,
                             command_url=url, is_live=True)

    def stop(self, session, *, linger_seconds=0):
        self.events.append('stop')

    def stat(self, session):
        return None

    def close(self):
        pass


def _server(scripts):
    """Connection N plays video for scripts[N] seconds (the last script repeats)
    and then is silent with the connection open; None never plays."""
    count = {'n': 0}

    async def serve(reader, writer):
        plays_for = scripts[min(count['n'], len(scripts) - 1)]
        count['n'] += 1
        await reader.readuntil(b'\r\n\r\n')
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nTransfer-Encoding: chunked\r\n\r\n')
        start = time.monotonic()
        try:
            while True:
                if plays_for is not None and time.monotonic() - start < plays_for:
                    writer.write(b'%x\r\n%s\r\n' % (len(VIDEO), VIDEO))
                    await writer.drain()
                await asyncio.sleep(0.02)
        except ConnectionError:
            pass
        writer.close()
    return serve


@pytest.fixture
def scaled(monkeypatch):
    monkeypatch.setattr(source_silence, 'PLAYED_SECONDS', 1.0)
    monkeypatch.setattr(source_silence, 'CARD_MIDSTREAM_SECONDS', 0.5)
    monkeypatch.setattr(stream_relay, 'RELAY_TIMEOUT', httpx.Timeout(connect=1.0, read=1.0, write=1.0, pool=1.0))
    monkeypatch.setattr(attempt_end, 'EARLY_DEATH_SECONDS', 0.0)
    monkeypatch.setattr(tuner, 'CHECKPOINT_SECONDS', 1.0)
    monkeypatch.setattr(tuner, '_relay_settings', lambda: SimpleNamespace(
        source_start_seconds=1.0, startup_budget_seconds=3.0, waiting_card_seconds=20))
    monkeypatch.setattr(tuner, '_tuner_count', lambda: 4)
    outcomes = []
    playback.set_outcome_recorder(lambda content_id, tv, outcome, **kw: outcomes.append((outcome, kw.get('final', True), kw.get('seconds'))))
    presence.reset()
    yield outcomes
    playback.set_outcome_recorder(None)
    presence.reset()
    for info in relay_registry.active():
        relay_registry.close(info.id)


async def _open(monkeypatch, scripts, start_delays=None):
    server = await asyncio.start_server(_server(scripts), '127.0.0.1', 0)
    engine = FakeEngine(server.sockets[0].getsockname()[1], start_delays)
    monkeypatch.setattr(tuner, '_engine', lambda: engine)
    request = SimpleNamespace(method='GET', client=SimpleNamespace(host='10.0.0.9'), scope={'query_string': b''})
    return server, engine, request


async def _chunks(response, limit=15.0):
    """(is_video, seconds since start) for every chunk the viewer gets, until the response ends."""
    seen, begun = [], time.monotonic()
    try:
        async with asyncio.timeout(limit):
            async for chunk in response.body_iterator:
                seen.append((_is_video(chunk), time.monotonic() - begun))
    finally:
        await response.body_iterator.aclose()
    return seen


def _phases(seen):
    """video / card runs: ['video', 'card', 'video']."""
    runs = []
    for is_video, _ in seen:
        kind = 'video' if is_video else 'card'
        if not runs or runs[-1] != kind:
            runs.append(kind)
    return runs


@pytest.mark.asyncio
async def test_a_silent_source_is_asked_again_and_spliced_into_the_same_response(scaled, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    server, engine, request = await _open(monkeypatch, [1.3, None, 3.0])
    # Connection 1 plays 1.3 s then goes silent; the retry is silent too; the second retry plays.
    begun = time.monotonic()
    response = await tuner.tuner_stream(SRC, request)
    held, seen = [], []
    try:
        async with asyncio.timeout(15):
            async for chunk in response.body_iterator:
                seen.append(_is_video(chunk))
                if not seen[-1] and not held:
                    held.append(presence.holds())      # while waiting on the card
                if seen[-1] and False in seen and seen.count(True) > 30:
                    break                              # video again after the card
    finally:
        await response.body_iterator.aclose()
        server.close()
    assert seen[0] is True and False in seen and seen[-1] is True        # video, card, video: one response
    assert held == [[(NO_PROFILE, SRC)]]                                 # the presence flag stayed up
    assert engine.events[:4] == ['start', 'stop', 'start', 'stop']       # old session closed before asking again
    assert 'TV relay retrying silent source content_id=%s attempt=1/3 route=individual' % SRC in caplog.text
    assert 'attempt=2/3' in caplog.text
    assert 'stall' not in [o for o, *_ in scaled]
    # A success after retrying leaves its mark in the log (the checkpoint only
    # holds an outcome and the seconds played), and the card and the silence are not played.
    assert re.search(r'silent source is back content_id=%s attempt=2/3 silent=[1-9]\d* s route=individual' % SRC, caplog.text)
    final = [o for o in scaled if o[1]]
    assert final and final[-1][0] == 'ok' and final[-1][2] <= time.monotonic() - begun - 1.5
    assert caplog.text.count('source clock summary') == engine.events.count('start')      # one watch per attempt


@pytest.mark.asyncio
async def test_three_failed_retries_cut_the_response_as_before(scaled, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    server, engine, request = await _open(monkeypatch, [1.3, None])
    response = await tuner.tuner_stream(SRC, request)
    try:
        seen = await _chunks(response)
    finally:
        server.close()
    assert engine.events.count('start') == 4 and engine.events.count('stop') == 4      # 1 + 3 retries, none left open
    assert 'attempt=3/3' in caplog.text and 'attempt=4' not in caplog.text
    assert 'TV relay silent source gave up content_id=%s attempts=3 route=individual' % SRC in caplog.text
    assert 'TV relay source ended content_id=%s reason=ReadTimeout route=individual' % SRC in caplog.text
    assert _phases(seen)[0] == 'video'
    assert ('stall', True) in [o[:2] for o in scaled]                                   # the cut is what it was: a stall
    assert not [i for i in relay_registry.active() if i.finished_at is None]


@pytest.mark.asyncio
async def test_the_window_bounds_the_retries(scaled, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(source_silence, 'RETRY_WINDOW_SECONDS', 1.5)
    server, engine, request = await _open(monkeypatch, [1.3, None])
    response = await tuner.tuner_stream(SRC, request)
    try:
        seen = await _chunks(response)
    finally:
        server.close()
    # 0.5 s of the window left after the first retry: less than a start's wait (1 s).
    assert engine.events.count('start') == 2
    assert engine.events.count('start') == engine.events.count('stop')
    assert 'gave up' in caplog.text


@pytest.mark.asyncio
async def test_a_retry_that_plays_30_s_resets_the_count(scaled, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    # cut, retry 1 plays 1.4 s (>= 1 s scaled), cut, then three silent retries.
    server, engine, request = await _open(monkeypatch, [1.3, 1.4, None])
    response = await tuner.tuner_stream(SRC, request)
    try:
        await _chunks(response, limit=25.0)
    finally:
        server.close()
    assert caplog.text.count('attempt=1/3 ') == 3      # retrying, back, retrying again
    assert engine.events.count('start') == 5


@pytest.mark.asyncio
async def test_the_client_leaving_during_the_wait_stops_the_engine_session(scaled, monkeypatch):
    server, engine, request = await _open(monkeypatch, [1.3, None])
    response = await tuner.tuner_stream(SRC, request)
    saw_card = False
    try:
        async with asyncio.timeout(10):
            async for chunk in response.body_iterator:
                if not _is_video(chunk):
                    saw_card = True
                    break                       # the card: waiting for the retry
        assert saw_card
        assert presence.holds() == [(NO_PROFILE, SRC)]      # held while it waits
        assert engine.events.count('start') >= 1
    finally:
        await response.body_iterator.aclose()   # Kodi hangs up
        server.close()
    assert engine.events.count('start') == engine.events.count('stop')
    assert not [i for i in relay_registry.active() if i.finished_at is None]
    assert presence.holds() == []


@pytest.mark.asyncio
async def test_a_source_that_never_played_is_not_retried(scaled, monkeypatch):
    server, engine, request = await _open(monkeypatch, [None])
    try:
        with pytest.raises(APIError) as error:
            await tuner.tuner_stream(SRC, request)
    finally:
        server.close()
    assert error.value.status_code == 502
    assert engine.events == ['start', 'stop']


@pytest.mark.asyncio
async def test_a_short_burst_is_not_retried(scaled, monkeypatch, caplog):
    """A frozen source hands over its window at once and stops: it had not played 30 s."""
    caplog.set_level(logging.INFO)
    server, engine, request = await _open(monkeypatch, [0.4, None])
    response = await tuner.tuner_stream(SRC, request)
    try:
        await _chunks(response)
    finally:
        server.close()
    assert engine.events == ['start', 'stop']
    assert 'retrying' not in caplog.text and 'route=individual after' in caplog.text
    assert ('stall', True) in [o[:2] for o in scaled]


@pytest.mark.asyncio
async def test_the_client_leaving_during_a_slow_retry_start_stops_that_session(scaled, monkeypatch):
    server, engine, request = await _open(monkeypatch, [1.3, None], start_delays={2: 1.5})
    response = await tuner.tuner_stream(SRC, request)
    try:
        async with asyncio.timeout(10):
            async for _ in response.body_iterator:
                if engine.events.count('start') == 2:
                    break                       # the retry's start is under way
        assert engine.events.count('start') == 2 and engine.events.count('stop') == 1
    finally:
        await response.body_iterator.aclose()   # Kodi hangs up in the middle of it
        server.close()
    assert engine.events.count('stop') == 2
    assert not [i for i in relay_registry.active() if i.finished_at is None]
    assert presence.holds() == []


@pytest.mark.asyncio
async def test_cancelling_the_opening_with_the_default_waiting_card_releases_everything(scaled, monkeypatch):
    server, engine, request = await _open(monkeypatch, [None], start_delays={1: 1.0})
    opening = asyncio.create_task(tuner.tuner_stream(SRC, request))
    try:
        async with asyncio.timeout(5):
            while 'start' not in engine.events:
                await asyncio.sleep(0.02)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
    finally:
        server.close()
    assert engine.events == ['start', 'stop']
    assert not [i for i in relay_registry.active() if i.finished_at is None]
    assert presence.holds() == []


def _pcr_packet(seconds: float) -> bytes:
    base = int(seconds * 90000)
    pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                 ((base & 1) << 7) | 0x7E, 0x00])
    adaptation = bytes([7, 0x10]) + pcr
    return bytes([0x47, 0x01, 0x00, 0x30]) + adaptation + bytes(184 - len(adaptation))


def _pcr_server(jump):
    """Like _server, but connection N carries a PCR clock that starts N * ``jump`` s on."""
    count = {'n': 0}

    async def serve(reader, writer):
        base = count['n'] * jump
        count['n'] += 1
        await reader.readuntil(b'\r\n\r\n')
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nTransfer-Encoding: chunked\r\n\r\n')
        start = time.monotonic()
        try:
            while True:
                if time.monotonic() - start < 1.3:
                    data = _pcr_packet(base + time.monotonic() - start) + VIDEO
                    writer.write(b'%x\r\n%s\r\n' % (len(data), data))
                    await writer.drain()
                await asyncio.sleep(0.02)
        except ConnectionError:
            pass
        writer.close()
    return serve


@pytest.mark.asyncio
async def test_a_retried_source_back_with_its_clock_40_s_ahead_is_not_flapping_nor_captured(scaled, monkeypatch, tmp_path, caplog):
    """Each retry comes back on a new session with a new clock base. Three of them in a
    row, 40 s ahead each, would be "flapping" for one clock watch over the whole
    response; with one watch per attempt none is, and no capture is asked for. The
    capture memory is the source's, one for the whole response, not one per attempt."""
    from app.services import ts_clock
    from app.services.relay_capture import CaptureConfig, RelayCapture
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(ts_clock, 'FLAP_MIN_GAP_SECONDS', 0.0)
    monkeypatch.setattr(ts_clock, 'FLAP_JOIN_SECONDS', 0.0)
    capture = RelayCapture(CaptureConfig(max_bytes=1 << 20, directory=tmp_path, after_seconds=0))
    asked, taps = [], []
    real_save_soon, real_tap = capture.save_soon, capture.tap
    monkeypatch.setattr(capture, 'save_soon', lambda *a, **k: (asked.append((a, k)), real_save_soon(*a, **k)))
    monkeypatch.setattr(capture, 'tap', lambda stream, label: (taps.append(label), real_tap(stream, label))[1])
    monkeypatch.setattr(tuner, 'relay_capture', capture)
    monkeypatch.setattr(ts_clock, 'relay_capture', capture)

    server = await asyncio.start_server(_pcr_server(40.0), '127.0.0.1', 0)
    engine = FakeEngine(server.sockets[0].getsockname()[1])
    monkeypatch.setattr(tuner, '_engine', lambda: engine)
    request = SimpleNamespace(method='GET', client=SimpleNamespace(host='10.0.0.9'), scope={'query_string': b''})
    response = await tuner.tuner_stream(SRC, request)
    try:
        async with asyncio.timeout(25):
            async for chunk in response.body_iterator:
                if _is_video(chunk) and engine.events.count('start') >= 4:
                    break                       # the third retry is back, 120 s ahead of the first session
    finally:
        await response.body_iterator.aclose()
        server.close()
    await asyncio.sleep(0.1)
    assert 'is flapping' not in caplog.text and asked == []
    assert not list(tmp_path.glob('*.ts'))
    assert taps == ['fuente%s' % SRC[:8]]
    assert caplog.text.count('source clock summary') == 4 and 'flapping=True' not in caplog.text


@pytest.mark.asyncio
async def test_cancelling_while_the_first_chunk_is_pending_closes_the_source_with_capture_off(scaled, monkeypatch):
    """The card wrapper's pending read has already brought a chunk when the request is
    cancelled: its cleanup closes what it wraps, and with capture off that is a tap that
    does not close the source underneath. The route has to, or the engine session stays
    open until the garbage collector runs."""
    assert not tuner.relay_capture.enabled
    server, engine, request = await _open(monkeypatch, [5.0])

    async def card_wrapper(inner, card, **kwargs):
        pending = asyncio.ensure_future(anext(inner))
        try:
            await asyncio.sleep(10)             # the cancellation arrives here, the read is done
            yield await pending
        finally:
            await inner.aclose()

    monkeypatch.setattr(tuner.waiting_card, 'with_waiting_card', card_wrapper)
    opening = asyncio.create_task(tuner.tuner_stream(SRC, request))
    try:
        async with asyncio.timeout(5):
            while 'start' not in engine.events:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.5)                # the chunk is in
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert engine.events == ['start', 'stop']
    finally:
        server.close()
