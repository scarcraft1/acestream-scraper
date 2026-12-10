"""The two silences of a source, through the real engine adapter
(relay_engine_stream + httpx) and the relay, against a local HTTP server.

The other tuner tests patch ``relay_engine_stream`` and never see httpx.
Thresholds are scaled down 30x: raw silence 30 s -> 1 s (httpx's read
timeout, ``RELAY_TIMEOUT``, which must not be below the attempt's 1 s start
wait), media silence 25 s -> 0.83 s and, once played 30 s (1 s), 60 s -> 2 s.

- RAW silence (no bytes, nulls counted): httpx cuts at 30 s -> EngineStreamError,
  ``upstream_error`` (``ended`` in the ranking).
- MEDIA silence (no bytes once nulls are dropped): the relay cuts, TimeoutError,
  ``stall``: 25 s before the source has played 30 s, 60 s after.
"""
import asyncio
import logging
import time

import httpx
import pytest

from app.services import attempt_end, source_silence, stream_relay, tuner_playback_service as playback
from app.services.engine_client import EngineSession
from app.services.stream_relay import RelayRegistry

VIDEO = (b'G\x40\x11\x10' + bytes(184)) * 350      # >= the relay's 64 KB chunk, or httpx holds it back
NULLS = (b'G\x1f\xff\x10' + bytes(184)) * 350      # PID 0x1FFF: null packets, dropped by the relay


class FakeEngine:
    use_acexy = False

    def __init__(self, port):
        self.engine_url = 'http://127.0.0.1:%d' % port

    def start(self, content_id, *, startup_deadline=None):
        url = '%s/ace/r/%s' % (self.engine_url, content_id)
        return EngineSession(content_id=content_id, pid='p', playback_url=url, stat_url=url,
                             command_url=url, is_live=True)

    def stop(self, session, *, linger_seconds=0):
        pass

    def stat(self, session):
        return None

    def close(self):
        pass


def _server(plays_for, then):
    """Video for ``plays_for`` seconds, then ``then`` (None: silence, else nulls
    every 20 ms) with the connection open."""
    async def serve(reader, writer):
        await reader.readuntil(b'\r\n\r\n')
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nTransfer-Encoding: chunked\r\n\r\n')
        start = time.monotonic()
        try:
            while True:
                playing = time.monotonic() - start < plays_for
                if playing or then is not None:
                    data = VIDEO if playing else then
                    writer.write(b'%x\r\n%s\r\n' % (len(data), data))
                    await writer.drain()
                await asyncio.sleep(0.02)
        except ConnectionError:
            pass
        writer.close()
    return serve


@pytest.fixture
def scaled(monkeypatch):
    monkeypatch.setattr(source_silence, 'SILENCE_SECONDS', 0.83)
    monkeypatch.setattr(source_silence, 'PLAYED_SECONDS', 1.0)
    monkeypatch.setattr(source_silence, 'MEDIA_SILENCE_PLAYED_SECONDS', 2.0)
    monkeypatch.setattr(stream_relay, 'RELAY_TIMEOUT', httpx.Timeout(connect=1.0, read=1.0, write=1.0, pool=1.0))
    monkeypatch.setattr(attempt_end, 'EARLY_DEATH_SECONDS', 0.0)
    ends = []
    real = playback.end_of_attempt

    def spy(facts):
        end = real(facts)
        if facts.error is not None:
            ends.append(end)
        return end
    monkeypatch.setattr(playback, 'end_of_attempt', spy)
    return ends


async def _seconds_until_cut(plays_for, then=None):
    """Seconds from the last video byte the viewer got to the cut."""
    server = await asyncio.start_server(_server(plays_for, then), '127.0.0.1', 0)
    registry = RelayRegistry()
    claim = registry.try_open('src', 'test', 1)
    relay = playback.relay_ranked_streams(
        FakeEngine(server.sockets[0].getsockname()[1]), ['src'], 'test', claim, registry=registry,
        attempt_seconds=1.0, startup_budget_seconds=3.0)
    last = None
    try:
        async with asyncio.timeout(15):
            async for _ in relay:
                last = time.monotonic()
    except Exception:
        pass
    finally:
        await relay.aclose()
        server.close()
    assert last is not None
    return time.monotonic() - last


@pytest.mark.asyncio
async def test_raw_silence_after_playing_is_cut_by_the_engine_adapter_at_30_s(scaled, caplog):
    caplog.set_level(logging.INFO, logger='app.services.tuner_playback_service')
    silent = await _seconds_until_cut(plays_for=1.3)
    assert 0.95 <= silent < 1.5           # httpx's 30 s, not the relay's 60 s
    assert scaled[0].outcome == 'ended' and scaled[0].reason == 'upstream_error'
    assert scaled[0].set_aside == 'failure' and scaled[0].retry
    assert 'phase=streaming' in caplog.text and 'reason=upstream_error' in caplog.text


@pytest.mark.asyncio
async def test_a_source_that_played_30_s_and_sends_only_nulls_is_cut_at_60_s_as_a_stall(scaled):
    # Bytes keep arriving (raw silence never reaches 30 s), but none is media.
    silent = await _seconds_until_cut(plays_for=1.3, then=NULLS)
    assert 1.9 <= silent < 2.6
    assert scaled[0].outcome == 'stall' and scaled[0].reason == 'read_timeout'


@pytest.mark.asyncio
async def test_a_source_that_has_not_played_30_s_and_sends_only_nulls_is_cut_at_25_s(scaled):
    silent = await _seconds_until_cut(plays_for=0.2, then=NULLS)
    assert 0.8 <= silent < 1.15
    assert scaled[0].outcome == 'stall'


@pytest.mark.asyncio
async def test_the_stream_route_reads_with_the_raw_silence_timeout():
    """/tuner/stream (relay_engine_stream with read_seconds=source_start_seconds):
    httpx gets the 30 s read timeout, not a looser one."""
    seen = []

    def factory(**kwargs):
        seen.append(kwargs['timeout'])
        raise httpx.ConnectError('stop here')

    registry = RelayRegistry()
    relay = stream_relay.relay_engine_stream(FakeEngine(9), 'src', 'tuner:test', client_factory=factory,
                                             registry=registry, read_seconds=15.0)
    with pytest.raises(stream_relay.EngineStreamError):
        await anext(relay)
    assert seen[0].read == 30.0
