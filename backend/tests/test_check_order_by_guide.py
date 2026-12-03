"""Fork: right after the never-checked sources, the checker takes the sources
of channels with something on the guide now or within the next hour.

With ``live_sources`` a source that comes back to life at kick-off only
returns to the list once the checker reaches it; a full pass takes hours, so
the channels with an event go first. A programme longer than
``GUIDE_EVENT_MAX_HOURS`` is filler (a whole slot with the same title) and
does not count: with it nearly every channel with a guide would qualify.
"""
from datetime import datetime, timedelta, timezone

from app.models.models import AcestreamChannel, EPGChannel, EPGProgram, EPGSource, TVChannel
from app.services.channel_status_service import channels_in_check_order

T0 = datetime(2026, 10, 14, 20, 0, tzinfo=timezone.utc)


def _guide(db):
    source = EPGSource(name='Example guide', url='https://guide.example/epg.xml')
    db.add(source)
    db.flush()
    return source


def _tv(db, name, source=None, xml_id=None, favourite=False):
    tv = TVChannel(name=name, is_favorite=favourite, is_active=True,
                   epg_source_id=source.id if source else None, epg_id=xml_id)
    db.add(tv)
    db.flush()
    if source is not None:
        db.add(EPGChannel(epg_source_id=source.id, channel_xml_id=xml_id, name=name))
        db.flush()
    return tv


def _programme(db, source, xml_id, start, hours=2.0, title='Match'):
    channel = db.query(EPGChannel).filter_by(epg_source_id=source.id, channel_xml_id=xml_id).one()
    db.add(EPGProgram(epg_channel_id=channel.id, title=title, start_time=start,
                      end_time=start + timedelta(hours=hours)))


def _stream(db, key, tv=None, checked=T0 - timedelta(minutes=10)):
    db.add(AcestreamChannel(id=key, name=key, is_active=True, last_checked=checked,
                            tv_channel_id=tv.id if tv else None))


def test_a_channel_with_a_programme_on_now_goes_before_older_checks(db_session):
    guide = _guide(db_session)
    live = _tv(db_session, 'Live Channel', guide, 'live.example')
    quiet = _tv(db_session, 'Quiet Channel', favourite=True)
    _programme(db_session, guide, 'live.example', T0 - timedelta(minutes=30))
    _stream(db_session, 'quiet_old', quiet, checked=T0 - timedelta(days=2))
    _stream(db_session, 'live_recent', live, checked=T0 - timedelta(minutes=1))
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['live_recent', 'quiet_old']


def test_a_programme_within_the_next_hour_counts_and_one_later_does_not(db_session):
    guide = _guide(db_session)
    soon = _tv(db_session, 'Soon Channel', guide, 'soon.example')
    later = _tv(db_session, 'Later Channel', guide, 'later.example')
    _programme(db_session, guide, 'soon.example', T0 + timedelta(minutes=50))
    _programme(db_session, guide, 'later.example', T0 + timedelta(minutes=70))
    _stream(db_session, 'later', later, checked=T0 - timedelta(days=1))
    _stream(db_session, 'soon', soon, checked=T0 - timedelta(minutes=1))
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['soon', 'later']


def test_a_finished_programme_does_not_count(db_session):
    guide = _guide(db_session)
    done = _tv(db_session, 'Done Channel', guide, 'done.example')
    other = _tv(db_session, 'Other Channel')
    _programme(db_session, guide, 'done.example', T0 - timedelta(hours=3))
    _stream(db_session, 'other', other, checked=T0 - timedelta(days=1))
    _stream(db_session, 'done', done, checked=T0 - timedelta(minutes=1))
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['other', 'done']


def test_filler_spanning_a_whole_slot_does_not_count(db_session):
    guide = _guide(db_session)
    filler = _tv(db_session, 'Filler Channel', guide, 'filler.example')
    other = _tv(db_session, 'Other Channel')
    _programme(db_session, guide, 'filler.example', T0 - timedelta(hours=2), hours=12, title='Off air')
    _stream(db_session, 'other', other, checked=T0 - timedelta(days=1))
    _stream(db_session, 'filler', filler, checked=T0 - timedelta(minutes=1))
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['other', 'filler']


def test_never_checked_still_goes_first(db_session):
    guide = _guide(db_session)
    live = _tv(db_session, 'Live Channel', guide, 'live.example')
    _programme(db_session, guide, 'live.example', T0)
    _stream(db_session, 'live', live)
    _stream(db_session, 'brand_new', checked=None)
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['brand_new', 'live']


def test_within_the_event_group_the_oldest_check_goes_first(db_session):
    guide = _guide(db_session)
    live = _tv(db_session, 'Live Channel', guide, 'live.example')
    _programme(db_session, guide, 'live.example', T0)
    _stream(db_session, 'live_recent', live, checked=T0 - timedelta(minutes=1))
    _stream(db_session, 'live_old', live, checked=T0 - timedelta(hours=5))
    db_session.commit()
    assert channels_in_check_order(db_session, now=T0) == ['live_old', 'live_recent']
