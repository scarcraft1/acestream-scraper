"""A source that has played well and goes silent is cut by the relay at the
official 30 s, through the real engine adapter (relay_engine_stream + httpx).

The other tuner tests patch ``relay_engine_stream`` and never see httpx. Here
the engine is a local HTTP server that sends video, then goes silent, and the
thresholds are scaled down 100x (30 s -> 0.3 s). The httpx read timeout is
set generously (0.45 s = 45 s), as in production: it must not be what cuts.
"""
import asyncio
import logging
import time

import httpx
import pytest

from app.services import attempt_end, source_silence, stream_relay, tuner_playback_service as playback
from app.services.engine_client import EngineSession
from app.services.stream_relay import RelayRegistry

PACKET = (b'G' + bytes(187)) * 350      # >= the relay's 64 KB read chunk, or httpx holds it back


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


def _server(plays_for):
    """Video for ``plays_for`` seconds, then silence with the connection open."""
    async def serve(reader, writer):
        await reader.readuntil(b'\r\n\r\n')
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nTransfer-Encoding: chunked\r\n\r\n')
        end = time.monotonic() + plays_for
        try:
            while time.monotonic() < end:
                writer.write(b'%x\r\n%s\r\n' % (len(PACKET), PACKET))
                await writer.drain()
                await asyncio.sleep(0.02)
            await asyncio.sleep(30)
        except ConnectionError:
            pass
        writer.close()
    return serve


@pytest.fixture
def scaled(monkeypatch):
    monkeypatch.setattr(source_silence, 'SILENCE_SECONDS', 0.25)
    monkeypatch.setattr(source_silence, 'PLAYED_SECONDS', 0.3)
    monkeypatch.setattr(source_silence, 'SILENCE_PLAYED_SECONDS', 0.3)
    monkeypatch.setattr(source_silence, 'ENGINE_READ_SECONDS', 0.45)
    monkeypatch.setattr(stream_relay, 'RELAY_TIMEOUT',
                        httpx.Timeout(connect=1.0, read=0.45, write=1.0, pool=1.0))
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


async def _until_cut(plays_for):
    server = await asyncio.start_server(_server(plays_for), '127.0.0.1', 0)
    registry = RelayRegistry()
    claim = registry.try_open('src', 'test', 1)
    relay = playback.relay_ranked_streams(
        FakeEngine(server.sockets[0].getsockname()[1]), ['src'], 'test', claim, registry=registry,
        attempt_seconds=1.0, startup_budget_seconds=1.0)
    last = None
    try:
        async with asyncio.timeout(5):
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
async def test_a_source_that_played_30_s_is_cut_at_30_s_not_at_the_engine_read_timeout(scaled, caplog):
    caplog.set_level(logging.INFO, logger='app.services.tuner_playback_service')
    silent = await _until_cut(plays_for=0.5)
    # 0.3 s of silence (30 s), not the httpx 0.45 (45 s) and not 2.4 x 0.25.
    assert 0.28 <= silent < 0.42
    assert scaled[0].outcome == 'ended'          # as the httpx cut was, not 'stall'
    assert scaled[0].reason == 'upstream_error'
    assert scaled[0].set_aside == 'failure' and scaled[0].retry
    assert 'phase=streaming' in caplog.text and 'reason=upstream_error' in caplog.text


@pytest.mark.asyncio
async def test_a_source_that_has_not_played_30_s_is_cut_at_25_s(scaled):
    silent = await _until_cut(plays_for=0.1)
    assert 0.23 <= silent < 0.28
    assert scaled[0].outcome == 'stall'
