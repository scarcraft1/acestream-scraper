"""The last good source of a channel («última fuente buena») goes first.

It is the source of the channel's most recent good viewing: ok or handover,
at least 120 s, within the last 6 h, as long as that same source has not
failed since (a cut, a stutter, a bad-audio report, silence). A short look at
it since keeps it; what other sources did since does not matter (Óscar, 30-11). The channel is the source's own
(acestream_channels.tv_channel_id), so an attempt through /tuner/stream,
written with no channel, counts too. ``created_at`` is when the attempt was
recorded: about its end, or its first checkpoint (30 s in) for a long viewing.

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


def attempt(db, cid, outcome, seconds, recorded_ago, tv_channel_id=None):
    db.add(StreamAttempt(content_id=cid, tv_channel_id=tv_channel_id, outcome=outcome, seconds=seconds,
                         created_at=NOW - recorded_ago))
    db.commit()


def last_good(db):
    return last_good_source(db, [A, B, C], NOW)


def test_the_ranking_alone_without_viewings(alembic_db_session):
    tv = seed(alembic_db_session)
    assert relay_candidates(tv.id) == [A, B, C]


def test_a_source_watched_well_goes_first_even_seen_through_its_own_link(alembic_db_session):
    tv = seed(alembic_db_session)
    # Through /tuner/stream/<id>.ts: no channel in the row.
    attempt(alembic_db_session, B, 'ok', 300, timedelta(hours=1))
    assert relay_candidates(tv.id) == [B, A, C]


@pytest.mark.parametrize('outcome', ['ok', 'handover'])
def test_a_good_viewing(alembic_db_session, outcome):
    tv = seed(alembic_db_session)
    attempt(alembic_db_session, C, outcome, 200, timedelta(minutes=30), tv.id)
    assert last_good(alembic_db_session) == C


@pytest.mark.parametrize('outcome, seconds, recorded_ago', [
    ('ok', 119, timedelta(minutes=10)),                  # not two minutes
    ('ok', 300, timedelta(hours=6, minutes=6)),          # over six hours ago
    ('stall', 300, timedelta(minutes=10)),               # the source cut it
    ('ended', 300, timedelta(minutes=10)),
    ('stutter', 300, timedelta(minutes=10)),
    ('jumpy', 300, timedelta(minutes=10)),
    ('bad_audio', 300, timedelta(minutes=10)),
    ('no_data', 0, timedelta(minutes=10)),
    ('ok', 300, -timedelta(days=3)),                     # written by a clock that ran ahead
])
def test_what_is_not_a_good_viewing(alembic_db_session, outcome, seconds, recorded_ago):
    seed(alembic_db_session)
    attempt(alembic_db_session, B, outcome, seconds, recorded_ago)
    assert last_good(alembic_db_session) is None


def test_a_long_viewing_recorded_at_its_first_checkpoint_long_ago_but_ended_lately(alembic_db_session):
    # Recorded 8 h ago, 30 s in; it played 7 h: it ended about an hour ago.
    seed(alembic_db_session)
    attempt(alembic_db_session, C, 'ok', 7 * 3600, timedelta(hours=8))
    assert last_good(alembic_db_session) == C


def test_the_most_recent_good_viewing_wins(alembic_db_session):
    seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=2))
    attempt(alembic_db_session, C, 'ok', 600, timedelta(hours=1))
    assert last_good(alembic_db_session) == C


@pytest.mark.parametrize('outcome, seconds', [('bad_audio', 400), ('stutter', 300), ('stall', 300), ('no_data', 0)])
def test_a_newer_failure_of_that_same_source_means_there_is_none(alembic_db_session, outcome, seconds):
    seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=2))
    # A report, a stutter, a cut or silence of the good source itself.
    attempt(alembic_db_session, B, outcome, seconds, timedelta(minutes=20))
    assert last_good(alembic_db_session) is None


def test_a_short_look_at_that_same_source_keeps_it(alembic_db_session):
    # Óscar, 30-11: it held, and the short look did not fail.
    seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=2))
    attempt(alembic_db_session, B, 'ok', 20, timedelta(minutes=20))
    assert last_good(alembic_db_session) == B


@pytest.mark.parametrize('outcome, seconds', [('bad_audio', 400), ('stutter', 300), ('early_death', 20), ('ok', 20)])
def test_what_other_sources_did_since_does_not_matter(alembic_db_session, outcome, seconds):
    # Óscar, 30-11 (local Kodi: a source tried by hand failed and erased the good one).
    seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=2))
    attempt(alembic_db_session, C, outcome, seconds, timedelta(minutes=20))
    assert last_good(alembic_db_session) == B


def test_an_engine_that_was_down_says_nothing_about_the_sources(alembic_db_session):
    seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=2))
    attempt(alembic_db_session, C, 'engine_unavailable', 0, timedelta(minutes=20))
    assert last_good(alembic_db_session) == B


def test_a_set_aside_source_goes_behind_even_if_it_was_the_last_good_one(alembic_db_session):
    tv = seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=1), tv.id)
    set_aside_sources.record(B, 'looping')
    assert relay_candidates(tv.id) == [A, C, B]


def test_a_choice_by_hand_goes_first_even_when_set_aside(alembic_db_session):
    tv = seed(alembic_db_session)
    attempt(alembic_db_session, B, 'ok', 600, timedelta(hours=1), tv.id)
    set_aside_sources.record(C, 'no_data')
    tuner_first_source.choose_first_source('device', tv.id, C)
    try:
        opening = tuner_first_source.open_channel('device', tv.id)
        assert opening.order(relay_candidates(tv.id)) == [C, B, A]
    finally:
        tuner_first_source.clear_choice('device', tv.id)


def test_rows_are_recorded_at_the_relays_first_checkpoint():
    from app.services.stream_history import RECORDED_AT_CHECKPOINT_SECONDS
    from app.services.tuner_playback_service import CHECKPOINT_SECONDS
    assert RECORDED_AT_CHECKPOINT_SECONDS == CHECKPOINT_SECONDS
