"""HDHomeRun routes and the token-gated /api/v1/tuner settings/status API (spec 7.2)."""
import asyncio

import pytest

from app.config.settings import get_settings
from app.services.tuner_network import get_tuner_gate

IH = "a" * 40


@pytest.fixture
def open_gate(monkeypatch):
    monkeypatch.setenv("TUNER_ALLOWED_NETWORKS", "*")
    get_settings.cache_clear()
    get_tuner_gate.cache_clear()
    yield
    get_settings.cache_clear()
    get_tuner_gate.cache_clear()


def _seed(db):
    from app.models.models import AcestreamChannel, TVChannel
    tv = TVChannel(name="DAZN 1", channel_number=12, epg_id="DAZN LaLiga HD", category="Sports", is_active=True, logo_url="http://logo")
    db.add(tv)
    db.flush()
    db.add(AcestreamChannel(id=IH, name="feed", is_online=True, is_active=True, tv_channel_id=tv.id))
    db.commit()
    return tv


def test_discover_lineup_status_and_device_xml(client, db_session, open_gate):
    tv = _seed(db_session)
    discover = client.get("/tuner/discover.json", headers={"Host": "scraper.lan:8000"}).json()
    assert discover["Manufacturer"] == "Silicondust" and discover["ModelNumber"] == "HDTC-2US"
    assert discover["FirmwareName"] == "hdhomeruntc_atsc" and discover["FirmwareVersion"] == "20240101"
    assert discover["BaseURL"] == "http://scraper.lan:8000/tuner" and discover["LineupURL"] == "http://scraper.lan:8000/tuner/lineup.json"
    assert discover["TunerCount"] == 4 and discover["DeviceAuth"] == "" and len(discover["DeviceID"]) == 8
    lineup = client.get("/tuner/lineup.json", headers={"Host": "scraper.lan:8000"}).json()
    assert lineup == [{"GuideNumber": "12", "GuideName": "DAZN 1", "URL": f"http://scraper.lan:8000/tuner/channel/{tv.id}.ts"}]
    assert client.get("/tuner/lineup_status.json").json() == {"ScanInProgress": 0, "ScanPossible": 0, "Source": "Cable", "SourceList": ["Cable"]}
    assert client.post("/tuner/lineup.post").status_code == 200
    xml = client.get("/tuner/device.xml", headers={"Host": "scraper.lan:8000"})
    assert xml.headers["content-type"].startswith("application/xml")
    assert f"uuid:{discover['DeviceID']}" in xml.text and "<URLBase>http://scraper.lan:8000/tuner</URLBase>" in xml.text


def test_guide_playlist_and_epg_variants(client, db_session, open_gate):
    tv = _seed(db_session)
    guide = client.get("/tuner/guide.xml")
    assert guide.status_code == 200 and '<channel id="12">' in guide.text and "content-encoding" not in guide.headers
    playlist = client.get("/tuner/playlist.m3u", headers={"Host": "scraper.lan:8000"}).text
    assert 'tvg-id="DAZN LaLiga HD"' in playlist and f"http://scraper.lan:8000/tuner/channel/{tv.id}.ts" in playlist
    epg = client.get("/tuner/epg.xml")
    assert epg.status_code == 200 and epg.headers["content-type"].startswith("application/xml")


def test_settings_and_status_are_token_gated_and_reflect_the_gate(client, db_session, open_gate, monkeypatch):
    _seed(db_session)
    body = client.get("/api/v1/tuner/status").json()
    assert body["channel_count"] == 1 and body["renumbered"] == [] and body["overflow"] == 0
    assert body["urls"]["lineup"].endswith("/tuner/lineup.json") and body["urls"]["stream_template"].endswith("/tuner/channel/{tv_channel_id}.ts")
    assert body["client_allowed"] is True and body["client_source"] == "direct" and body["allowed_networks"] == ["*"]
    assert isinstance(body["ffmpeg_available"], bool)
    updated = client.put("/api/v1/tuner/settings", json={"friendly_name": "Lounge", "tuner_count": 2, "max_channels": 100, "only_online": True}).json()
    assert updated == {"friendly_name": "Lounge", "tuner_count": 2, "max_channels": 100, "only_online": True, "hide_unusable": False, "live_sources": False, "plex_compatible_audio": False, "experimental_transcoding": False,
                       "source_start_seconds": 15, "startup_budget_seconds": 45, "waiting_card_seconds": 20}
    assert client.get("/tuner/discover.json").json()["FriendlyName"] == "Lounge"
    assert client.put("/api/v1/tuner/settings", json={"max_channels": 0}).status_code == 422

    monkeypatch.setenv("API_TOKEN", "t")
    assert client.get("/api/v1/tuner/status").status_code == 401
    assert client.get("/tuner/discover.json").status_code == 200


def test_status_reports_docker_gateway_warning_and_denials(client, db_session, monkeypatch):
    monkeypatch.setenv("TUNER_ALLOWED_NETWORKS", "10.0.0.0/8")
    get_settings.cache_clear()
    get_tuner_gate.cache_clear()
    try:
        assert client.get("/tuner/lineup.json").status_code == 403
        body = client.get("/api/v1/tuner/status").json()
        assert body["client_allowed"] is False
        assert body["recent_denials"][0]["path"] == "/tuner/lineup.json"
        gate = get_tuner_gate()
        assert gate.classify_source("172.17.0.1", False) == "docker-gateway"
    finally:
        get_settings.cache_clear()
        get_tuner_gate.cache_clear()


def test_stream_relays_are_capped_by_tuner_count(alembic_client, alembic_db_session, open_gate):
    # The alembic runtime is the one whose SessionLocal the route reads the cap
    # through (the fast-path `client` binds the app to the default database).
    from app.services.stream_relay import relay_registry
    from app.services.tuner_service import TunerService
    TunerService(alembic_db_session).update_settings(tuner_count=1)
    relay_registry.open(IH, "tuner:test")  # one active relay already
    try:
        response = alembic_client.get(f"/tuner/stream/{IH}.ts")
        assert response.status_code == 503 and response.json()["error"]["code"] == "TUNER_BUSY"
    finally:
        for info in relay_registry.active():
            relay_registry.close(info.id)


def test_two_clients_starting_at_once_cannot_exceed_the_tuner_count(alembic_client, alembic_db_session, open_gate, monkeypatch):
    """The slot has to be claimed, not just counted: the engine round-trip in
    between takes seconds, and every client arriving in that window would pass
    a plain count check."""
    import threading

    from app.api.endpoints import tuner as tuner_module
    from app.services.engine_client import EngineUnavailableError
    from app.services.stream_relay import relay_registry
    from app.services.tuner_service import TunerService
    TunerService(alembic_db_session).update_settings(tuner_count=1)

    in_engine, release = threading.Event(), threading.Event()

    def slow_engine():
        in_engine.set()
        release.wait(5)
        raise EngineUnavailableError("Acestream engine is not configured")

    monkeypatch.setattr(tuner_module, "_engine", slow_engine)
    statuses = {}
    first = threading.Thread(target=lambda: statuses.update(first=alembic_client.get(f"/tuner/stream/{IH}.ts").status_code))
    first.start()
    try:
        assert in_engine.wait(5), "the first request never reached the engine"
        statuses["second"] = alembic_client.get(f"/tuner/stream/{IH}.ts").status_code
    finally:
        release.set()
        first.join(5)
    assert statuses["second"] == 503  # the one slot is already claimed
    assert statuses["first"] == 502
    assert relay_registry.count_active() == 0


def test_a_relay_that_never_starts_gives_its_tuner_slot_back(alembic_client, alembic_db_session, open_gate, monkeypatch):
    """The slot is claimed before the engine is contacted, so every path that
    fails afterwards has to release it -- otherwise one 502 leaves a one-tuner
    device permanently busy."""
    from app.api.endpoints import tuner as tuner_module
    from app.services.engine_client import EngineUnavailableError
    from app.services.stream_relay import relay_registry
    from app.services.tuner_service import TunerService
    TunerService(alembic_db_session).update_settings(tuner_count=1)

    def unavailable():
        raise EngineUnavailableError("Acestream engine is not configured")

    monkeypatch.setattr(tuner_module, "_engine", unavailable)
    try:
        first = alembic_client.get(f"/tuner/stream/{IH}.ts")
        assert first.status_code == 502 and first.json()["error"]["code"] == "ENGINE_UNAVAILABLE"
        assert relay_registry.count_active() == 0
        second = alembic_client.get(f"/tuner/stream/{IH}.ts")
        assert second.status_code == 502 and second.json()["error"]["code"] == "ENGINE_UNAVAILABLE"
    finally:
        for info in relay_registry.active():
            relay_registry.close(info.id)


def test_status_warns_when_the_allowlist_cannot_see_clients_apart_and_when_capped(backend_runtime, override_get_db, db_session, open_gate):
    from fastapi.testclient import TestClient
    from app.models.models import AcestreamChannel, TVChannel
    _seed(db_session)
    second = TVChannel(name="DAZN 2", channel_number=13, is_active=True)
    db_session.add(second)
    db_session.flush()
    db_session.add(AcestreamChannel(id="b" * 40, name="feed 2", is_online=True, is_active=True, tv_channel_id=second.id))
    db_session.commit()
    from app.services.tuner_service import TunerService
    TunerService(db_session).update_settings(max_channels=1)
    # Behind Docker's bridge every client arrives as the gateway address, so the
    # allowlist cannot tell them apart and the page has to say so.
    docker = TestClient(backend_runtime.app, client=("172.17.0.1", 51000))
    body = docker.get("/api/v1/tuner/status").json()
    assert body["client_source"] == "docker-gateway"
    assert body["warnings"] == ["TUNER_ALLOWLIST_INEFFECTIVE", "TUNER_LINEUP_CAPPED"]
    assert body["channel_count"] == 1 and body["overflow"] == 1


def test_experimental_transcoding_requires_explicit_opt_in(client):
    url = '/api/v1/tuner/settings'
    assert client.get(url).json()['experimental_transcoding'] is False
    assert client.put(url, json={'experimental_transcoding': True}).json()['experimental_transcoding'] is True
    assert client.put(url, json={'friendly_name': 'Changed'}).json()['experimental_transcoding'] is True
    assert client.put(url, json={'experimental_transcoding': False}).json()['experimental_transcoding'] is False


def test_individual_source_json_start_uses_saved_tuner_budget(alembic_client, alembic_db_session, open_gate, monkeypatch):
    import httpx
    from app.api.endpoints import tuner
    from app.services.engine_client import EngineClient
    from app.services.tuner_service import TunerService

    TunerService(alembic_db_session).update_settings(source_start_seconds=90, startup_budget_seconds=60)
    starts = []

    def respond(request):
        starts.append(request.extensions['timeout']['read'])
        return httpx.Response(200, json={'error': 'test refusal'})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr(tuner, '_engine', lambda: EngineClient('http://engine', client=transport))
        assert alembic_client.head(f'/tuner/stream/{IH}.ts').status_code == 200
        assert starts == []
        assert alembic_client.get(f'/tuner/stream/{IH}.ts').status_code == 502
    assert len(starts) == 1 and 59 < starts[0] <= 60


@pytest.mark.asyncio
async def test_cancelled_individual_start_closes_engine_pool(monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace
    import httpx
    from starlette.requests import Request
    from app.api.endpoints import tuner
    from app.services.engine_client import EngineClient
    from app.services.stream_relay import RelayRegistry

    entered, release = threading.Event(), threading.Event()
    stops = []

    def respond(request):
        if request.url.path == '/ace/getstream':
            entered.set()
            release.wait(2)
            return httpx.Response(200, json={'response': {
                'playback_url': 'http://engine/media', 'stat_url': 'http://engine/stat',
                'command_url': 'http://engine/stop',
            }})
        stops.append(request.url.path)
        return httpx.Response(200)

    engine = EngineClient('http://engine')
    engine._client.close()
    engine._client = httpx.Client(transport=httpx.MockTransport(respond))
    registry = RelayRegistry()
    monkeypatch.setattr(tuner, '_engine', lambda: engine)
    monkeypatch.setattr(tuner, '_tuner_count', lambda: 1)
    monkeypatch.setattr(tuner, '_relay_settings', lambda: SimpleNamespace(source_start_seconds=5, startup_budget_seconds=5, waiting_card_seconds=0))
    monkeypatch.setattr(tuner, 'relay_registry', registry)
    opening = asyncio.create_task(tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET'})))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        opening.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert stops == ['/stop']
        assert engine._client.is_closed
        assert registry.count_active() == 0
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
        engine.close()


@pytest.mark.asyncio
async def test_individual_source_going_silent_ends_the_stream_as_a_stall(monkeypatch):
    from types import SimpleNamespace
    import httpx
    from starlette.requests import Request
    from app.api.endpoints import tuner
    from app.services import tuner_playback_service
    from app.services.stream_relay import EngineStreamError, RelayRegistry

    class Engine:
        closed = False

        def close(self):
            self.closed = True

    async def relay(*args, **kwargs):
        yield b'\x47' + b'\xff' * 187
        raise EngineStreamError('Engine stream failed') from httpx.ReadTimeout('silent')

    engine, recorded = Engine(), []
    registry = RelayRegistry()
    monkeypatch.setattr(tuner, '_engine', lambda: engine)
    monkeypatch.setattr(tuner, '_tuner_count', lambda: 1)
    monkeypatch.setattr(tuner, '_relay_settings', lambda: SimpleNamespace(source_start_seconds=5, startup_budget_seconds=5, waiting_card_seconds=0))
    monkeypatch.setattr(tuner, 'relay_registry', registry)
    monkeypatch.setattr(tuner, 'relay_engine_stream', relay)
    monkeypatch.setattr(tuner_playback_service, 'record_outcome',
                        lambda content_id, tv_channel_id, outcome, **kw: recorded.append((content_id, outcome)))

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(chunks) == 1             # it had not played 30 s: no retry
    # Not a minute of video before the cut: early_death, as the channel relay says.
    assert recorded == [(IH, 'early_death')]
    assert engine.closed


def _individual_route(monkeypatch, relay, clock=None):
    """The per-source route with a fake engine and relay; returns what it recorded."""
    from types import SimpleNamespace
    from app.api.endpoints import tuner
    from app.services import tuner_playback_service
    from app.services.stream_relay import RelayRegistry

    class Engine:
        closed = False

        def close(self):
            self.closed = True

    engine, recorded = Engine(), []
    monkeypatch.setattr(tuner, '_engine', lambda: engine)
    monkeypatch.setattr(tuner, '_tuner_count', lambda: 1)
    monkeypatch.setattr(tuner, '_relay_settings', lambda: SimpleNamespace(source_start_seconds=5, startup_budget_seconds=5, waiting_card_seconds=0))
    monkeypatch.setattr(tuner, 'relay_registry', RelayRegistry())
    monkeypatch.setattr(tuner, 'relay_engine_stream', relay)
    if clock is not None:
        # Only this module's clock: the event loop keeps the real one.
        monkeypatch.setattr(tuner, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(tuner_playback_service, 'record_outcome',
                        lambda content_id, tv_channel_id, outcome, **kw: recorded.append(
                            (outcome, round(kw['seconds']), kw.get('final', True))))
    return tuner, engine, recorded


@pytest.mark.asyncio
async def test_individual_source_viewing_is_written_while_it_plays_and_when_it_ends(monkeypatch):
    from starlette.requests import Request
    packet = b'\x47' + b'\xff' * 187

    async def relay(*args, **kwargs):
        for _ in range(4):
            yield packet

    # 20 s pass between chunks: nothing is written before 30 s of play.
    ticks = iter(range(0, 2000, 20))
    tuner, engine, recorded = _individual_route(monkeypatch, relay, clock=lambda: float(next(ticks)))

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks == [packet] * 4
    assert recorded == [('ok', 40, False), ('ok', 60, True)]
    assert engine.closed


@pytest.mark.asyncio
async def test_individual_source_viewing_shorter_than_a_checkpoint_is_not_written(monkeypatch):
    # Kodi's first GET of a pair lasts a moment: it says nothing about the source.
    from starlette.requests import Request

    async def relay(*args, **kwargs):
        yield b'\x47' + b'\xff' * 187

    tuner, engine, recorded = _individual_route(monkeypatch, relay)

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    assert len([chunk async for chunk in response.body_iterator]) == 1
    assert recorded == []
    assert engine.closed


@pytest.mark.asyncio
async def test_individual_source_whose_clock_goes_back_is_recorded_as_jumpy(monkeypatch):
    from starlette.requests import Request
    from tests.test_ts_clock import _chunk

    async def relay(*args, **kwargs):
        # The picture loops: the source's own clock goes back 40 s right away.
        for seconds in (100.0, 100.5, 60.0, 60.5):
            yield _chunk(seconds)

    tuner, engine, recorded = _individual_route(monkeypatch, relay)

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    assert len([chunk async for chunk in response.body_iterator]) == 4
    assert [(outcome, final) for outcome, _seconds, final in recorded] == [('jumpy', True)]
    assert engine.closed


def _cut_route(monkeypatch, relay, clock=None):
    """The per-source route recording what it writes (outcome, seconds, final,
    set_aside) and what it notes in the set-aside memory."""
    tuner, engine, _ = _individual_route(monkeypatch, relay, clock=clock)
    from app.services import tuner_playback_service
    from app.services.set_aside_sources import SetAsideSources
    recorded, noted = [], []

    class Memory(SetAsideSources):
        def record(self, source_id, reason, **kw):
            noted.append((source_id, reason))
            return super().record(source_id, reason, **kw)
    monkeypatch.setattr(tuner, 'set_aside_sources', Memory())
    monkeypatch.setattr(tuner_playback_service, 'record_outcome',
                        lambda cid, tv, outcome, **kw: recorded.append(
                            (outcome, round(kw['seconds']), kw.get('final', True), kw.get('set_aside'))))
    return tuner, recorded, noted


def _long_then(error):
    """Video for 100 s of the route's clock (20 s a chunk), then ``error``."""
    from tests.test_ts_clock import _chunk

    async def relay(*args, **kwargs):
        for i in range(6):
            yield _chunk(100.0 + i * 20)
        raise error
    return relay


@pytest.mark.asyncio
@pytest.mark.parametrize('error, outcome', [
    # The 10-12 cuts: httpx's ReadTimeout (after 2934 s and 1604 s played) is a silent source.
    ('read_timeout', 'stall'),
    ('http_status', 'ended'),
    ('engine_down', 'ended'),
])
async def test_individual_source_cut_after_it_played_is_classified_as_the_channel_does(monkeypatch, error, outcome):
    import httpx
    from starlette.requests import Request
    from app.services.engine_client import EngineUnavailableError
    from app.services.stream_relay import EngineStreamError
    raised = {'read_timeout': EngineStreamError('Engine stream failed'),
              'http_status': EngineStreamError('Engine stream returned HTTP 500'),
              'engine_down': EngineUnavailableError('down')}[error]
    if error == 'read_timeout':
        raised.__cause__ = httpx.ReadTimeout('silent')
    ticks = iter(range(0, 4000, 20))
    tuner, recorded, noted = _cut_route(monkeypatch, _long_then(raised), clock=lambda: float(next(ticks)))

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    [chunk async for chunk in response.body_iterator]

    final = [r for r in recorded if r[2]]
    assert [(r[0], r[3]) for r in final] == [(outcome, 'none' if error == 'engine_down' else 'failure')]
    assert final[0][1] >= 60
    # Noted against the source like the channel relay does (the engine being down says nothing about it).
    assert noted == ([] if error == 'engine_down' else [(IH, 'failure')])


@pytest.mark.asyncio
async def test_individual_source_that_stutters_or_loops_is_recorded_as_such_and_set_aside(monkeypatch):
    from starlette.requests import Request
    from tests.test_ts_clock import _chunk

    async def relay(*args, **kwargs):
        for seconds in (100.0, 100.5, 60.0, 60.5):
            yield _chunk(seconds)

    tuner, recorded, noted = _cut_route(monkeypatch, relay)
    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    [chunk async for chunk in response.body_iterator]
    assert [(r[0], r[2], r[3]) for r in recorded] == [('jumpy', True, 'looping')]
    assert noted == [(IH, 'looping')]


def _restart(recorded, noted, ended_at_seconds):
    """Live memory from what the route noted, and a memory seeded after a
    "restart" from the rows it recorded (with the column), both as of the same moment."""
    from datetime import datetime, timedelta, timezone
    from app.services.set_aside_sources import SetAsideSources
    from app.services.viewing_record import attempt_ended_at
    created = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)
    live_clock, back_clock = [1000.0], [1000.0]
    live, back = SetAsideSources(clock=lambda: live_clock[0]), SetAsideSources(clock=lambda: back_clock[0])
    for source, reason in noted:
        live.record(source, reason)
    rows = [(IH, outcome, seconds, created, stored) for outcome, seconds, final, stored in recorded if final]
    back.seed(rows, attempt_ended_at(created, ended_at_seconds))
    return live, live_clock, back, back_clock


@pytest.mark.asyncio
async def test_individual_cuts_are_set_aside_the_same_after_a_restart(monkeypatch):
    import httpx
    from starlette.requests import Request
    from app.services.stream_relay import EngineStreamError
    cut = EngineStreamError('Engine stream failed')
    cut.__cause__ = httpx.ReadTimeout('silent')
    ticks = iter(range(0, 40000, 20))
    tuner, recorded, noted = _cut_route(monkeypatch, _long_then(cut), clock=lambda: float(next(ticks)))
    for _ in range(3):                         # one failure is not enough: three in ten minutes
        response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
        [chunk async for chunk in response.body_iterator]
    assert noted == [(IH, 'failure')] * 3
    live, live_clock, back, back_clock = _restart(recorded, noted, max(r[1] for r in recorded))
    assert live.is_set_aside(IH) and back.is_set_aside(IH)
    live_clock[0] += 1799.0
    back_clock[0] += 1799.0
    assert live.is_set_aside(IH) and back.is_set_aside(IH)
    live_clock[0] += 2.0
    back_clock[0] += 2.0
    assert not live.is_set_aside(IH) and not back.is_set_aside(IH)


@pytest.mark.asyncio
async def test_individual_source_with_a_flapping_clock_is_jumpy_and_looping_for_half_an_hour(monkeypatch):
    from types import SimpleNamespace
    from starlette.requests import Request
    from app.services.ts_clock import ClockWatch, PCR_WRAP
    from tests.test_ts_clock import _DANCING, _chunk

    now = SimpleNamespace(now=1000.0)

    async def relay(*args, **kwargs):
        pcr = 1000.0
        for second in range(140):               # 10-12: the source changed base every 15-40 s
            pcr += 1.0 + _DANCING.get(second, 0.0)
            now.now = 1000.0 + second
            yield _chunk(pcr % PCR_WRAP)

    tuner, recorded, noted = _cut_route(monkeypatch, relay, clock=lambda: now.now)
    monkeypatch.setattr(tuner, 'ClockWatch', lambda cid, capture_label=None: ClockWatch(
        cid, clock=lambda: now.now, capture_label=capture_label))
    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    [chunk async for chunk in response.body_iterator]

    final = [r for r in recorded if r[2]]
    assert [(r[0], r[3]) for r in final] == [('jumpy', 'looping')]
    assert noted == [(IH, 'looping')]
    live, live_clock, back, back_clock = _restart(recorded, noted, final[0][1])
    assert live.is_set_aside(IH) and back.is_set_aside(IH)
    live_clock[0] += 1799.0
    back_clock[0] += 1799.0
    assert live.is_set_aside(IH) and back.is_set_aside(IH)
    live_clock[0] += 2.0
    back_clock[0] += 2.0
    assert not live.is_set_aside(IH) and not back.is_set_aside(IH)


def test_report_marks_the_source_this_client_watches(client, open_gate):
    from app.services.stream_relay import relay_registry
    assert client.post("/tuner/report", params={"problem": "loud"}).status_code == 400
    assert client.post("/tuner/report", params={"problem": "bad_audio"}).status_code == 404
    info = relay_registry.open(IH, "tuner:testclient")
    try:
        relay_registry.source_playing(info.id)
        answer = client.post("/tuner/report", params={"problem": "bad_audio"})
        assert answer.status_code == 200 and answer.json() == {"content_id": IH, "problem": "bad_audio"}
        assert info.problem == "bad_audio"
    finally:
        relay_registry.close(info.id)


def test_channel_without_engine_ends_cleanly_when_its_relay_never_registered(alembic_client, alembic_db_session, open_gate, monkeypatch):
    """HTTP-only playback runs with no engine (`engine` stays None). When the
    relay ends without ever releasing the reserved claim, the route releases it
    itself, and must not try to close an engine it never had."""
    from unittest.mock import Mock
    from app.api.endpoints import tuner
    from app.services.engine_client import EngineUnavailableError
    tv = _seed(alembic_db_session)
    packet = b'\x47' + bytes(187)

    def no_engine():
        raise EngineUnavailableError("Acestream engine is not configured")

    async def ranked(engine, content_ids, label, claim, **kwargs):
        assert engine is None
        yield packet

    monkeypatch.setattr(tuner, '_engine', no_engine)
    monkeypatch.setattr(tuner, '_switch_on_failure', lambda: False)
    monkeypatch.setattr(tuner, '_refresh_while_playing', lambda: False)
    monkeypatch.setattr(tuner.tuner_probe_service, 'start', Mock())
    monkeypatch.setattr(tuner, 'relay_ranked_streams', ranked)

    response = alembic_client.get(f"/tuner/channel/{tv.id}.ts")

    assert response.status_code == 200 and response.content == packet
    assert tuner.relay_registry.active() == []


@pytest.mark.asyncio
async def test_individual_source_with_a_flapping_clock_is_captured_as_itself_and_not_cut(monkeypatch, tmp_path):
    from starlette.requests import Request
    from app.services import ts_clock
    from app.services.relay_capture import CaptureConfig, RelayCapture
    monkeypatch.setattr(ts_clock, 'FLAP_MIN_GAP_SECONDS', 0.0)

    def chunk(seconds):
        base = int(seconds * 90000)
        pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                     ((base & 1) << 7) | 0x7E, 0x00])
        adaptation = bytes([7, 0x10]) + pcr
        return (bytes([0x47, 0x01, 0x00, 0x30]) + adaptation + bytes(184 - len(adaptation))
                + bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184))

    sent = [chunk(t) for t in (10.0, 5000.0, 10.0, 5000.0, 10.0, 5000.0, 10.0)]

    async def relay(*args, **kwargs):
        for item in sent:
            yield item
            await asyncio.sleep(0.01)

    tuner, engine, recorded = _individual_route(monkeypatch, relay)
    capture = RelayCapture(CaptureConfig(max_bytes=1 << 20, directory=tmp_path, after_seconds=0))
    monkeypatch.setattr(tuner, 'relay_capture', capture)
    monkeypatch.setattr(ts_clock, 'relay_capture', capture)
    # Another channel playing at the same time must not be what is written.
    other = capture.tap(_endless(b'OTHER'), 'canal9')
    await other.__anext__()

    response = await tuner.tuner_stream(IH, Request({'type': 'http', 'method': 'GET', 'headers': []}))
    received = [c async for c in response.body_iterator]
    for _ in range(50):
        await asyncio.sleep(0.02)
        if list(tmp_path.glob('*.ts')):
            break
    await other.aclose()

    assert received == sent                      # not cut: there is no other source
    files = sorted(tmp_path.glob('*.ts'))
    assert [f.name.split('-', 2)[2] for f in files] == [f'fuente{IH[:8]}-clock-flapping.ts']
    kept = files[0].read_bytes()
    assert kept and b'OTHER' not in kept and kept in b''.join(sent)


async def _endless(payload):
    while True:
        yield payload
        await asyncio.sleep(0.01)
