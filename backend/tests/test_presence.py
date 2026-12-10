"""One flag per profile and source answers "is anyone watching?".

On 2026-12-09 Kodi reopened a failing channel every 20-30 s, with gaps of up
to 2.5 min, and the status checks slipped into those gaps because each
consumer had its own idea of "watching" and only one of them had a grace.
"""
import logging
from types import SimpleNamespace

import pytest

from app.services import viewing
from app.services.presence import NO_PROFILE, Presence, presence
from app.services.stream_relay import RelayRegistry

A, B = 'a' * 40, 'b' * 40


@pytest.fixture
def clock():
    return SimpleNamespace(now=1000.0)


@pytest.fixture
def book(clock, monkeypatch):
    monkeypatch.delenv('VIEWING_GRACE_SECONDS', raising=False)
    return Presence(clock=lambda: clock.now)


def test_nobody_watching_by_default(book):
    assert book.watching() is None
    assert book.in_use(A) is False


def test_a_held_source_is_watched_for_as_long_as_it_is_held(book, clock):
    book.hold('r1', 'salon', A)
    clock.now += 10_000
    assert book.watching() == 'salon'
    assert book.in_use(A) is True
    assert book.holds() == [('salon', A)]


def test_without_a_profile_it_is_nobodys_profile(book):
    book.hold('r1', None, A)
    assert book.watching() == NO_PROFILE


def test_the_flag_stays_up_for_the_grace_after_the_release(book, clock):
    book.hold('r1', 'salon', A)
    book.release('r1')
    assert book.holds() == []
    clock.now += 299
    assert book.watching() == 'salon' and book.in_use(A)
    clock.now += 2
    assert book.watching() is None and not book.in_use(A)


def test_holding_again_before_the_end_renews_the_grace(book, clock):
    book.hold('r1', 'salon', A)
    book.release('r1')
    clock.now += 250
    book.hold('r2', 'salon', A)
    book.release('r2')
    clock.now += 250
    assert book.watching() == 'salon'
    clock.now += 51
    assert book.watching() is None


def test_the_grace_comes_from_the_environment(book, clock, monkeypatch):
    monkeypatch.setenv('VIEWING_GRACE_SECONDS', '600')
    book.hold('r1', 'salon', A)
    book.release('r1')
    clock.now += 599
    assert book.watching() == 'salon'
    clock.now += 2
    assert book.watching() is None


def test_a_zero_grace_drops_the_flag_at_the_release(book, monkeypatch):
    monkeypatch.setenv('VIEWING_GRACE_SECONDS', '0')
    book.hold('r1', 'salon', A)
    book.release('r1')
    assert book.watching() is None


def test_releasing_twice_or_an_unknown_holder_changes_nothing(book, clock):
    book.release('nobody')
    book.hold('r1', 'salon', A)
    book.release('r1')
    clock.now += 200
    book.release('r1')
    clock.now += 101
    assert book.watching() is None


def test_move_gives_the_old_source_its_grace_and_holds_the_new_one(book, clock):
    book.hold('r1', 'salon', A)
    book.move('r1', B)
    assert book.holds() == [('salon', B)]
    assert book.in_use(A) and book.in_use(B)
    clock.now += 301
    assert not book.in_use(A) and book.in_use(B)


def test_move_of_an_unknown_holder_is_ignored(book):
    book.move('ghost', A)
    assert book.watching() is None


def test_in_use_takes_several_keys_in_lower_case(book):
    book.hold('r1', 'salon', A)
    assert book.in_use(B, A.upper())
    assert not book.in_use(B, '')
    assert not book.in_use()


def test_a_second_holder_of_the_same_flag_keeps_it_up(book, clock):
    book.hold('r1', 'salon', A)
    book.hold('r2', 'salon', A)
    book.release('r1')
    clock.now += 10_000
    assert book.in_use(A)


def test_profiles_are_separate_flags(book, clock):
    book.hold('r1', 'salon', A)
    book.hold('r2', 'cocina', B)
    book.release('r1')
    clock.now += 301
    assert book.watching() == 'cocina'
    assert not book.in_use(A) and book.in_use(B)


def test_the_change_to_watching_and_back_is_logged_once(book, clock, caplog):
    caplog.set_level(logging.INFO, logger='app.services.presence')
    book.hold('r1', 'salon', A)
    book.hold('r2', 'salon', A)       # a renewal: no line
    book.move('r2', B)                # nor a move
    book.release('r1')
    book.release('r2')
    assert [r.getMessage() for r in caplog.records] == [f'Presence: watching (profile=salon, source={A})']
    clock.now += 301
    book.watching()
    book.watching()
    assert [r.getMessage() for r in caplog.records][1:] == ['Presence: nobody watching']


def test_it_is_safe_from_several_threads(book):
    import threading

    def work(n):
        for i in range(200):
            book.hold(f'{n}-{i}', 'salon', A)
            book.in_use(A)
            book.release(f'{n}-{i}')

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert book.holds() == []


# --- the consumers ask the same book ----------------------------------------

def test_viewing_watching_answers_from_presence():
    assert viewing.watching() is None
    presence.hold('r1', 'salon', A)
    assert viewing.watching() == 'salon'
    presence.release('r1')
    assert viewing.watching() == 'salon'   # grace


def test_the_probe_queue_keeps_its_slot_through_the_grace(clock, monkeypatch):
    from app.services import probe_queue
    monkeypatch.delenv('VIEWING_GRACE_SECONDS', raising=False)
    presence.reset(clock=lambda: clock.now)
    presence.hold('r1', 'salon', A)
    presence.release('r1')
    assert probe_queue.background_slots(3) == 1
    clock.now += 301
    assert probe_queue.background_slots(3) == 3


def test_the_in_use_guard_of_a_source_takes_every_key_in_any_case():
    from app.services.channel_status_service import ChannelStatusService
    presence.hold('r1', 'salon', A)
    assert ChannelStatusService._in_use(A.upper(), B)
    assert not ChannelStatusService._in_use(B)


@pytest.fixture
def lan(monkeypatch):
    """The tuner routes answer the test client."""
    from app.config.settings import get_settings
    from app.services.tuner_network import get_tuner_gate
    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("TUNER_ALLOWED_NETWORKS", "*")
            get_settings.cache_clear()
            get_tuner_gate.cache_clear()
            yield
    finally:
        get_settings.cache_clear()
        get_tuner_gate.cache_clear()


# --- the hooks ---------------------------------------------------------------

def test_the_relay_registry_holds_from_the_opening_and_follows_the_source():
    registry = RelayRegistry()
    claim = registry.try_open(A, 'tuner:1.2.3.4', 4, profile='salon')
    assert presence.holds() == [('salon', A)]
    registry.select_stream(claim.id, B)
    assert presence.holds() == [('salon', B)]
    registry.close(claim.id)
    assert presence.holds() == []
    assert presence.in_use(B)          # in grace
    registry.close(claim.id)           # twice: nothing more


def test_a_relay_without_a_profile_is_without_profile():
    registry = RelayRegistry()
    registry.open(A, 'tuner:1.2.3.4')
    assert presence.holds() == [(NO_PROFILE, A)]
    registry.close(registry.active()[0].id)


@pytest.mark.asyncio
async def test_a_channel_opened_with_a_profile_holds_it():
    from app.services.channel_session import ChannelSession
    from fake_source_reader import FakeReader, environment
    registry = RelayRegistry()
    env = environment(FakeReader({A: [b'video', 5]}), candidates=[A], registry=registry)
    stream = await ChannelSession(1, 'viewer', env, profile='salon').start()
    assert presence.holds() == [('salon', A)]
    assert await anext(stream) == b'video'
    await stream.aclose()
    assert presence.holds() == []


def test_the_channel_route_takes_the_profile_from_the_list_parameter(client, lan, monkeypatch):
    from app.api.endpoints import tuner
    from fake_source_reader import FakeReader, environment
    seen = []

    class Recording(tuner.ChannelSession):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get('profile'))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(tuner, 'ChannelSession', Recording)
    monkeypatch.setattr(tuner, '_channel_environment',
                        lambda: environment(FakeReader({A: [b'video']}), candidates=[A]))
    client.get('/tuner/channel/1.ts?list=salon')
    client.get('/tuner/channel/1.ts')
    assert seen == ['salon', None]
    assert presence.watching() in ('salon', NO_PROFILE)


def test_the_stream_route_holds_with_the_list_parameter(client, lan, monkeypatch):
    from app.api.endpoints import tuner
    held = []

    async def relay(engine, content_id, label, **kwargs):
        held.append(presence.holds())
        yield b'\x47' * 188
        kwargs['claim'] and tuner.relay_registry.close(kwargs['claim'].id)

    monkeypatch.setattr(tuner, 'relay_engine_stream', relay)
    monkeypatch.setattr(tuner, '_engine', lambda: SimpleNamespace(close=lambda: None))
    client.get(f'/tuner/stream/{A}.ts?list=salon')
    assert held == [[('salon', A)]]


@pytest.mark.parametrize('path', ['/tuner/playlist.m3u', '/tuner/epg.xml', '/tuner/lineup.json',
                                  '/tuner/discover.json', '/tuner/guide.xml'])
def test_asking_for_the_lists_raises_no_flag(client, lan, path):
    assert client.get(path + '?list=salon').status_code == 200
    assert presence.watching() is None


@pytest.mark.asyncio
async def test_a_web_player_session_holds_while_starting_or_ready(tmp_path, monkeypatch):
    from test_player_service import FAKE_FFMPEG, FakeSettings, IH, _engine, _wait
    from app.services.player_service import PlayerService
    monkeypatch.setenv('FAKE_FFMPEG_MODE', 'normal')
    service = PlayerService(settings_getter=lambda: FakeSettings(tmp_path / 'hls'), engine_factory=_engine,
                            ffmpeg_path=str(FAKE_FFMPEG))
    session = await service.open_session(IH)
    try:
        assert presence.holds() == [('reproductor web', IH)]
        assert presence.watching() == 'reproductor web'
    finally:
        await service._teardown(session, immediate=True)
    assert presence.holds() == []
    assert presence.in_use(IH)


@pytest.mark.asyncio
async def test_a_failed_web_player_session_lets_go(tmp_path, monkeypatch):
    from test_player_service import FAKE_FFMPEG, FakeSettings, IH, _engine
    from app.services.player_service import PlayerService
    service = PlayerService(settings_getter=lambda: FakeSettings(tmp_path / 'hls'), engine_factory=_engine,
                            ffmpeg_path=str(FAKE_FFMPEG))
    session = await service.open_session(IH)
    try:
        assert presence.holds()
        await service._fail(session, 'engine_stalled', 'x')
        assert presence.holds() == []
    finally:
        await service._teardown(session, immediate=True)


def test_a_recording_holds_its_source_while_it_captures():
    from app.services.recording_coordinator import RecordingCoordinator
    coordinator = RecordingCoordinator()
    coordinator.begin_source('rec1', A.upper())
    assert presence.holds() == [('grabación', A)]
    assert coordinator.source_active(A)
    coordinator.end_source('rec1')
    assert presence.holds() == []
    assert presence.in_use(A)


def test_held_ignores_the_grace_that_in_use_honours(book, clock):
    book.hold('r1', 'salon', A)
    assert book.held(A) and book.in_use(A)
    book.release('r1')
    clock.now += 10
    assert book.in_use(A) is True
    assert book.held(A) is False


def test_a_check_gives_its_engine_session_back_once_the_viewer_has_let_go(monkeypatch):
    """The grace stops new checks of a source, never the stop of one already
    running: a probe session left open keeps downloading with no reader (that
    is how thirteen sessions choked the box)."""
    from app.services.channel_status_service import ChannelStatusService

    stops = []

    class Engine:
        engine_url = 'http://checker.invalid:6880'

        async def stop(self, session):
            stops.append(session.content_id)

    session = SimpleNamespace(content_id=A, command_url='http://checker.invalid:6880/cmd')
    service = ChannelStatusService.__new__(ChannelStatusService)

    presence.hold('r1', 'salon', A)
    service._give_back(Engine(), session)
    assert stops == []                       # watched right now: left to the engine

    presence.release('r1')                   # within the grace from here on
    assert presence.in_use(A)
    service._give_back(Engine(), session)
    assert stops == [A]


def test_a_source_someone_just_left_can_be_checked_again():
    """The grace is about whether anybody watches (background work stays
    small), not about one source: a hand check of the channel just left, or
    the relay's refresh of a source it gave up, must not be skipped."""
    from app.services.channel_status_service import ChannelStatusService
    presence.hold('r1', 'salon', A)
    assert ChannelStatusService._in_use(A)
    presence.release('r1')
    assert viewing.watching() == 'salon'
    assert not ChannelStatusService._in_use(A)
