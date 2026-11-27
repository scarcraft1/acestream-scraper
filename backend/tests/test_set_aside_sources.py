"""Set-aside sources («fuentes apartadas»): behind the others for a while,
never out, for every device, and seeded from the attempts table at startup."""
from datetime import datetime, timedelta, timezone

from app.services.set_aside_sources import (
    FAILURE, LOOPING, NO_DATA, SetAsideSources, reason_for_outcome,
)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_one_or_two_failures_do_not_set_a_source_aside():
    sources = SetAsideSources(clock=Clock())
    assert not sources.record('a', FAILURE)
    assert not sources.record('a', FAILURE)
    assert not sources.is_set_aside('a')
    assert sources.order(['a', 'b']) == ['a', 'b']


def test_three_failures_in_ten_minutes_set_it_aside_for_half_an_hour():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    sources.record('a', FAILURE)
    clock.advance(4 * 60)
    sources.record('a', FAILURE)
    clock.advance(5 * 60)
    assert sources.record('a', FAILURE)
    assert sources.order(['a', 'b']) == ['b', 'a']
    clock.advance(29 * 60)
    assert sources.is_set_aside('a')
    clock.advance(61)
    assert not sources.is_set_aside('a')
    assert sources.order(['a', 'b']) == ['a', 'b']


def test_three_failures_spread_over_more_than_ten_minutes_do_not():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    for _ in range(3):
        sources.record('a', FAILURE)
        clock.advance(5 * 60 + 1)
    assert not sources.is_set_aside('a')


def test_no_data_sets_a_source_aside_at_once_for_ten_minutes():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    assert sources.record('a', NO_DATA)
    clock.advance(9 * 60 + 59)
    assert sources.is_set_aside('a')
    clock.advance(2)
    assert not sources.is_set_aside('a')


def test_looping_sets_a_source_aside_for_half_an_hour_and_a_shorter_one_does_not_cut_it():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    sources.record('a', LOOPING)
    clock.advance(60)
    sources.record('a', NO_DATA)
    clock.advance(25 * 60)
    assert sources.is_set_aside('a')
    clock.advance(5 * 60)
    assert not sources.is_set_aside('a')


def test_set_aside_sources_go_behind_never_out():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    sources.record('b', LOOPING)
    clock.advance(1)
    sources.record('a', NO_DATA)
    # Behind the others, in the order they come back: the one back sooner first.
    assert sources.order(['a', 'b', 'c']) == ['c', 'a', 'b']
    # With nothing else, they are still there to try.
    assert sources.order(['b', 'a']) == ['a', 'b']


def test_outcomes_map_to_what_they_weigh():
    assert [reason_for_outcome(o) for o in ('stall', 'ended', 'early_death', 'empty_session', 'engine_refused',
                                            'upstream_error', 'stutter')] == [FAILURE] * 7
    assert reason_for_outcome('no_data') == NO_DATA
    # The engine was down: nothing about the source.
    assert reason_for_outcome('engine_unavailable') is None
    assert reason_for_outcome('jumpy') == LOOPING
    assert [reason_for_outcome(o) for o in ('ok', 'handover', 'bad_audio')] == [None] * 3


NOW = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)


def test_seeded_from_attempts_it_survives_a_restart():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    attempts = [
        # (content id, outcome, seconds played, when it was recorded in UTC:
        # about its end, or its first checkpoint for a long viewing)
        ('dead', 'no_data', 0.0, NOW - timedelta(minutes=4)),
        ('cut', 'stall', 300.0, NOW - timedelta(minutes=20)),
        ('cut', 'engine_refused', 0.0, NOW - timedelta(minutes=12)),
        ('cut', 'empty_session', 0.0, NOW - timedelta(minutes=8)),
        ('good', 'ok', 600.0, NOW - timedelta(minutes=15)),
        ('old', 'no_data', 0.0, NOW - timedelta(minutes=11)),
    ]
    sources.seed(attempts, NOW)
    assert sources.is_set_aside('dead')
    # Its three failures ended about 15.5 (a 300 s viewing recorded at its
    # first checkpoint, 30 s in), 12 and 8 minutes ago: within ten minutes,
    # aside for half an hour from the last one.
    assert sources.is_set_aside('cut')
    assert not sources.is_set_aside('good')
    assert not sources.is_set_aside('old')
    clock.advance(6 * 60 + 1)
    assert not sources.is_set_aside('dead')
    clock.advance(16 * 60)
    assert not sources.is_set_aside('cut')


def test_seeding_ignores_rows_from_a_clock_that_ran_ahead():
    sources = SetAsideSources(clock=Clock())
    sources.seed([('ahead', 'no_data', 0.0, NOW + timedelta(days=30)),
                  ('ahead', 'jumpy', 60.0, NOW + timedelta(minutes=10))], NOW)
    assert not sources.is_set_aside('ahead')


def test_seeded_at_startup_from_the_attempts_table(db_session):
    from sqlalchemy.orm import Session
    from app.models.stream_attempts import StreamAttempt
    from app.services.set_aside_sources import seed_from_history
    now = datetime.now(timezone.utc)
    db_session.add_all([
        StreamAttempt(content_id='dead', outcome='no_data', seconds=0.0, created_at=now - timedelta(minutes=3)),
        StreamAttempt(content_id='long-ago', outcome='no_data', seconds=0.0, created_at=now - timedelta(hours=2)),
        StreamAttempt(content_id='ahead', outcome='jumpy', seconds=90.0, created_at=now + timedelta(days=40)),
        StreamAttempt(content_id='down', outcome='engine_unavailable', seconds=0.0,
                      created_at=now - timedelta(minutes=1)),
    ])
    db_session.commit()
    sources = SetAsideSources(clock=Clock())
    assert seed_from_history(lambda: Session(bind=db_session.get_bind()), sources, now=now) == 1
    assert sources.is_set_aside('dead')
    assert not sources.is_set_aside('long-ago') and not sources.is_set_aside('ahead')
    assert not sources.is_set_aside('down')


def test_record_says_whether_this_failure_set_the_source_aside():
    sources = SetAsideSources(clock=Clock())
    sources.record('a', LOOPING)
    # Already aside for looping: a failure that does not reach three does not
    # set it aside, so the relay still gives it its one more try.
    assert not sources.record('a', FAILURE)
    assert sources.is_set_aside('a')


def test_failures_seeded_out_of_order_count_by_when_they_happened():
    clock = Clock()
    sources = SetAsideSources(clock=clock)
    sources.record('a', FAILURE)                      # live, now
    sources.record('a', FAILURE, ago=25 * 60)         # seeded afterwards, older
    sources.record('a', FAILURE, ago=22 * 60)
    # Three failures, but not within ten minutes of each other.
    assert not sources.is_set_aside('a')
    sources.record('a', FAILURE, ago=5 * 60)          # with the live one: still two in ten minutes
    assert not sources.is_set_aside('a')
    sources.record('a', FAILURE, ago=2 * 60)          # three within ten minutes
    assert sources.is_set_aside('a')


def test_source_ids_are_one_whatever_their_case():
    sources = SetAsideSources(clock=Clock())
    sources.record('ABC', NO_DATA)
    assert sources.is_set_aside('abc')
    assert sources.order(['ABC', 'x']) == ['x', 'ABC']
