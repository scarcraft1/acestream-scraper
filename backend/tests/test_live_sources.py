"""Fork: with ``live_sources`` the playlist lists a source only while it is alive.

A source leaves the list after ``LIST_FAILED_CHECKS`` real checks in a row
found no media, and comes back with the first one that does. TV channels stay
whatever their sources do (the channel entry tries its sources itself, and a
channel that comes and goes moves numbers and guide in the player), except
those ``hide_unusable`` leaves out: no source with a prospect for a week.
"""
import asyncio
from datetime import datetime, timezone

from app.models.models import AcestreamChannel, TVChannel
from app.services.source_health import LIST_FAILED_CHECKS, listed_alive, record_check
from app.services.tuner_service import TunerService

BASE = 'http://tuner.example/tuner/channel/{tv_channel_id}.ts'


def _tv(db, name='Example Sports'):
    tv = TVChannel(name=name, is_active=True)
    db.add(tv)
    db.flush()
    return tv


def _stream(db, key, tv=None, *, failed=0, online=True):
    row = AcestreamChannel(id=key * 40, name=f'Source {key}', tv_channel_id=tv.id if tv else None,
                           is_online=online, is_active=True, failed_checks=failed,
                           last_checked=datetime.now(timezone.utc) if online is not None else None)
    db.add(row)
    db.flush()
    return row


def _playlist(db, **options):
    from app.services.playlist_service import PlaylistService
    options.setdefault('per_source', True)
    options.setdefault('include_unassigned', True)
    return asyncio.run(PlaylistService(db).generate_playlist(only_online=False, base_url=BASE, **options))


def test_the_rule_takes_three_failed_checks():
    assert LIST_FAILED_CHECKS == 3
    assert listed_alive(AcestreamChannel(failed_checks=2))
    assert not listed_alive(AcestreamChannel(failed_checks=3))
    assert listed_alive(AcestreamChannel(failed_checks=None))


def test_a_source_of_a_channel_leaves_after_three_failed_checks(db_session):
    tv = _tv(db_session)
    _stream(db_session, 'a', tv, failed=3, online=False)
    _stream(db_session, 'b', tv, failed=2, online=False)
    _stream(db_session, 'c', tv)
    db_session.commit()
    body = _playlist(db_session, live_sources=True)
    assert 'a' * 40 not in body
    assert 'b' * 40 in body and 'c' * 40 in body
    # Without the option nothing changes.
    assert 'a' * 40 in _playlist(db_session, live_sources=False)


def test_a_channel_stays_when_none_of_its_sources_is_alive(db_session):
    tv = _tv(db_session, 'Quiet Channel')
    _stream(db_session, 'a', tv, failed=3, online=False)
    _stream(db_session, 'b', tv, failed=7, online=False)
    db_session.commit()
    body = _playlist(db_session, live_sources=True)
    assert 'Quiet Channel' in body
    assert 'a' * 40 not in body and 'b' * 40 not in body


def test_a_loose_source_leaves_and_an_unchecked_one_stays(db_session):
    _tv(db_session)
    _stream(db_session, 'd', failed=3, online=False)
    _stream(db_session, 'e', online=None)
    _stream(db_session, 'f')
    db_session.commit()
    body = _playlist(db_session, live_sources=True)
    assert 'd' * 40 not in body
    assert 'e' * 40 in body and 'f' * 40 in body


def test_one_check_with_media_brings_the_source_back(db_session):
    tv = _tv(db_session)
    row = _stream(db_session, 'a', tv, failed=4, online=False)
    db_session.commit()
    assert 'a' * 40 not in _playlist(db_session, live_sources=True)
    record_check(row, True, 'found', datetime.now(timezone.utc))
    row.is_online = True
    db_session.commit()
    assert 'a' * 40 in _playlist(db_session, live_sources=True)


def test_with_hide_unusable_a_channel_with_no_prospect_stays_hidden(db_session):
    """hide_unusable still decides which channels go: only one whose sources
    have no prospect (five failed checks and a week without working). A channel
    whose sources failed this morning stays, with none of them listed."""
    since = datetime(2020, 1, 1, tzinfo=timezone.utc)
    stale = _tv(db_session, 'Stale Channel')
    row = _stream(db_session, 'a', stale, failed=5, online=False)
    row.last_worked_at = since
    row.failing_since = since
    recent = _tv(db_session, 'Recent Channel')
    _stream(db_session, 'b', recent, failed=3, online=False)
    db_session.commit()
    body = _playlist(db_session, live_sources=True, hide_unusable=True)
    assert 'Stale Channel' not in body and 'a' * 40 not in body
    assert 'Recent Channel' in body and 'b' * 40 not in body


def test_the_tuner_setting_turns_it_on(db_session):
    tv = _tv(db_session)
    _stream(db_session, 'a', tv, failed=3, online=False)
    db_session.commit()
    tuner = TunerService(db_session)
    assert not tuner.settings().live_sources
    assert 'a' * 40 in _playlist(db_session)
    tuner.update_settings(live_sources=True)
    assert tuner.settings().live_sources
    assert 'a' * 40 not in _playlist(db_session)
    assert 'a' * 40 in _playlist(db_session, live_sources=False)


ROUTES = ('/playlists/m3u', '/playlist.m3u', '/api/playlists/m3u', '/api/v1/playlists/m3u')
QUERY = 'only_online=false&include_unassigned=true&per_source=true'


def test_every_playlist_route_honours_the_option_and_the_setting(client, db_session):
    """The player-facing routes live in main.py, apart from the API router:
    an option the service knows is useless until each route passes it on."""
    tv = _tv(db_session)
    _stream(db_session, 'a', tv, failed=3, online=False)
    _stream(db_session, 'c', tv)
    _stream(db_session, 'd', failed=4, online=False)
    db_session.commit()
    for route in ROUTES:
        body = client.get(f'{route}?{QUERY}&live_sources=true').text
        assert 'c' * 40 in body, route
        assert 'a' * 40 not in body and 'd' * 40 not in body, route
        assert 'a' * 40 in client.get(f'{route}?{QUERY}&live_sources=false').text, route
    TunerService(db_session).update_settings(live_sources=True)
    db_session.commit()
    for route in ROUTES:
        assert 'a' * 40 not in client.get(f'{route}?{QUERY}').text, route
