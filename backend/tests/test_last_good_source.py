"""The last good source of a channel («última fuente buena») goes first.

A good viewing: ok, ended, stall or handover, at least 120 s, ended within the
last 6 h. The channel is the source's own (acestream_channels.tv_channel_id),
so a viewing through /tuner/stream, written with no channel, counts too.

Order: a choice by hand, then set-aside sources behind (even the last good
one), then the last good source, then the ranking.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.models import AcestreamChannel, TVChannel
from app.models.stream_attempts import StreamAttempt
from app.services import tuner_first_source
from app.services.channel_session import relay_candidates
from app.services.set_aside_sources import set_aside_sources
from app.services.stream_history import last_good_source

A, B, C = 'a' * 40, 'b' * 40, 'c' * 40
NOW = datetime.now(timezone.utc)


def seed(db):
    """A channel whose ranking is A, B, C (by bitrate)."""
    tv = TVChannel(name='Example channel', is_active=True)
    db.add(tv)
    db.flush()
    for cid, bitrate in ((A, 3000), (B, 2000), (C, 1000)):
        db.add(AcestreamChannel(id=cid, name='Example source', tv_channel_id=tv.id, is_active=True, is_online=True,
                                last_checked=NOW - timedelta(minutes=1), bitrate_bps=bitrate))
    db.commit()
    return tv


def viewing(db, cid, outcome, seconds, started_ago, tv_channel_id=None):
    db.add(StreamAttempt(content_id=cid, tv_channel_id=tv_channel_id, outcome=outcome, seconds=seconds,
                         created_at=NOW - started_ago))
    db.commit()


def test_the_ranking_alone_without_viewings(alembic_db_session):
    tv = seed(alembic_db_session)
    assert relay_candidates(tv.id) == [A, B, C]


def test_a_source_watched_well_goes_first_even_seen_through_its_own_link(alembic_db_session):
    tv = seed(alembic_db_session)
    # Through /tuner/stream/<id>.ts: no channel in the row.
    viewing(alembic_db_session, B, 'ok', 300, timedelta(hours=1))
    assert relay_candidates(tv.id) == [B, A, C]


@pytest.mark.parametrize('outcome, seconds, started_ago', [
    ('ok', 119, timedelta(minutes=10)),                  # not two minutes
    ('ok', 300, timedelta(hours=6, minutes=6)),          # ended over six hours ago
    ('no_data', 300, timedelta(minutes=10)),             # not a good viewing
    ('jumpy', 300, timedelta(minutes=10)),
    ('ok', 300, -timedelta(days=3)),                     # written by a clock that ran ahead
])
def test_what_is_not_a_good_viewing(alembic_db_session, outcome, seconds, started_ago):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, B, outcome, seconds, started_ago, tv.id)
    # (The viewing still weighs in the ranking's playback history.)
    assert last_good_source(alembic_db_session, [A, B, C], NOW) is None


@pytest.mark.parametrize('outcome', ['ended', 'stall', 'handover'])
def test_a_viewing_the_source_cut_after_two_minutes_still_counts(alembic_db_session, outcome):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, C, outcome, 200, timedelta(minutes=30), tv.id)
    assert relay_candidates(tv.id)[0] == C


def test_a_long_viewing_that_started_long_ago_but_ended_lately_counts(alembic_db_session):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, C, 'ok', 7 * 3600, timedelta(hours=8), tv.id)
    assert relay_candidates(tv.id)[0] == C


def test_the_most_recent_good_viewing_wins(alembic_db_session):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, B, 'ok', 600, timedelta(hours=2), tv.id)
    viewing(alembic_db_session, C, 'ok', 600, timedelta(hours=1), tv.id)
    assert last_good_source(alembic_db_session, [A, B, C], NOW) == C


def test_a_set_aside_source_goes_behind_even_if_it_was_the_last_good_one(alembic_db_session):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, B, 'ok', 600, timedelta(hours=1), tv.id)
    set_aside_sources.record(B, 'looping')
    assert relay_candidates(tv.id) == [A, C, B]


def test_a_choice_by_hand_goes_first_even_when_set_aside(alembic_db_session):
    tv = seed(alembic_db_session)
    viewing(alembic_db_session, B, 'ok', 600, timedelta(hours=1), tv.id)
    set_aside_sources.record(C, 'no_data')
    tuner_first_source.choose_first_source('device', tv.id, C)
    try:
        opening = tuner_first_source.open_channel('device', tv.id)
        assert opening.order(relay_candidates(tv.id)) == [C, B, A]
    finally:
        tuner_first_source.clear_choice('device', tv.id)
