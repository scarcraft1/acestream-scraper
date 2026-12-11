"""The viewing record: one table says what each outcome is worth and weighs.
What the relay decides live, what a restart reads back and what the ranking
scores come from the same row."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.models.stream_attempts import StreamAttempt
from app.services import attempt_end, viewing_record
from app.services.attempt_end import AttemptFacts, end_of_attempt
from app.services.engine_client import EngineRefusedError, EngineUnavailableError
from app.services.set_aside_sources import FAILURES_TO_SET_ASIDE, SetAsideSources, reason_for_outcome
from app.services.stream_history import StreamHistoryRecorder, score_sources
from app.services.stream_relay import EngineStreamError
from app.services.ts_clock import SourceFlapping, SourceLooping, SourceStuttering
from app.services.viewing_record import (
    CHECKPOINT_SECONDS, FAILURE, LOOPING, NO_DATA, OUTCOMES, SET_ASIDE_SECONDS, Outcome, attempt_ended_at,
)

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)
T, F = True, False

# What the table said when it was spread over four modules (bc901ea8): changing
# a row on purpose means changing this too.
PINNED = {
    # outcome: (ranking value, set-aside reason, seconds it stays aside)
    'ok': (1.0, None, None),
    'ended': (0.5, FAILURE, 1800.0),
    'stall': (0.3, FAILURE, 1800.0),
    'jumpy': (0.1, LOOPING, 1800.0),
    'stutter': (0.1, FAILURE, 1800.0),
    'bad_audio': (0.0, None, None),
    'early_death': (0.0, FAILURE, 1800.0),
    'no_data': (0.0, NO_DATA, 600.0),
    'empty_session': (0.0, FAILURE, 1800.0),
    'engine_refused': (0.0, FAILURE, 1800.0),
    'upstream_error': (0.0, FAILURE, 1800.0),
    'engine_unavailable': (None, None, None),
    'handover': (None, None, None),
}

# The facts that make the relay end an attempt with each outcome it produces
# (bad_audio and handover come from the viewer and the second GET, not from here).
LIVE = {
    'ok': AttemptFacts(None, T, 300.0),
    'ended': AttemptFacts(StopAsyncIteration(), T, 300.0),
    'stall': AttemptFacts(TimeoutError(), T, 300.0),
    'jumpy': AttemptFacts(SourceLooping('x'), T, 300.0),
    'stutter': AttemptFacts(SourceStuttering('x'), T, 300.0),
    'early_death': AttemptFacts(TimeoutError(), T, 30.0),
    'no_data': AttemptFacts(TimeoutError(), F, 0.0),
    'empty_session': AttemptFacts(StopAsyncIteration(), F, 0.0),
    'engine_refused': AttemptFacts(EngineRefusedError('no'), F, 0.0),
    'upstream_error': AttemptFacts(EngineStreamError('x'), F, 0.0),
    'engine_unavailable': AttemptFacts(EngineUnavailableError('down'), F, 0.0),
}


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_the_table_still_says_what_it_said():
    assert {name: (row.value, row.set_aside, row.set_aside_seconds) for name, row in OUTCOMES.items()} == PINNED
    assert viewing_record.LAST_GOOD_OUTCOMES == ('ok', 'handover')
    assert viewing_record.VIEWER_REPORTS == ('bad_audio',)
    assert CHECKPOINT_SECONDS == 30.0


def test_every_outcome_the_relay_produces_has_a_row():
    assert set(LIVE) <= set(OUTCOMES)
    assert set(OUTCOMES) - set(LIVE) == {'bad_audio', 'handover'}
    for name, facts in LIVE.items():
        assert end_of_attempt(facts).outcome == name


def test_a_row_cannot_be_built_without_saying_its_value_and_what_it_weighs():
    with pytest.raises(TypeError):
        Outcome()
    with pytest.raises(TypeError):
        Outcome(0.5)
    with pytest.raises(ValueError):
        Outcome(0.5, 'made_up_reason')
    with pytest.raises(ValueError):
        Outcome(None, FAILURE)
    with pytest.raises(ValueError):
        Outcome(1.5, None)


def test_every_row_of_the_table_is_complete():
    for name, row in OUTCOMES.items():
        assert row.set_aside is None or row.set_aside in SET_ASIDE_SECONDS, name
        assert (row.set_aside_seconds is None) == (row.set_aside is None), name


def _written_rows(db_session, name):
    """The row the relay's recorder writes for an attempt that ended with ``name``."""
    recorder = StreamHistoryRecorder(lambda: Session(bind=db_session.get_bind()), clock=lambda: NOW)
    recorder.record('a' * 40, 1, name, seconds=600.0)
    recorder.flush()
    db_session.expire_all()
    return db_session.query(StreamAttempt.content_id, StreamAttempt.outcome, StreamAttempt.seconds,
                            StreamAttempt.created_at).all()


def _aside_after(sources, clock, seconds):
    clock.now += seconds
    return sources.is_set_aside('a' * 40)


@pytest.mark.parametrize('name', sorted(LIVE))
def test_what_is_set_aside_live_is_what_a_restart_reads_back(db_session, name):
    end = end_of_attempt(LIVE[name])
    rows = _written_rows(db_session, end.outcome)
    assert [r.outcome for r in rows] == [name]

    # Live: the relay notes the reason (a failure needs three to count).
    live_clock, back_clock = Clock(), Clock()
    live, back = SetAsideSources(clock=live_clock), SetAsideSources(clock=back_clock)
    times = FAILURES_TO_SET_ASIDE if end.set_aside == FAILURE else 1
    if end.set_aside:
        for _ in range(times):
            live.record('a' * 40, end.set_aside)
    # After a restart: the same rows, read from the table, at the time they ended.
    ended = attempt_ended_at(rows[0].created_at, rows[0].seconds)
    back.seed([(r.content_id, r.outcome, r.seconds, r.created_at) for r in rows] * times, ended)

    assert reason_for_outcome(rows[0].outcome) == end.set_aside
    assert live.is_set_aside('a' * 40) == back.is_set_aside('a' * 40) == (end.set_aside is not None)
    lasts = SET_ASIDE_SECONDS.get(end.set_aside)
    if lasts:
        assert _aside_after(live, live_clock, lasts - 1) and _aside_after(back, back_clock, lasts - 1)
        assert not _aside_after(live, live_clock, 2) and not _aside_after(back, back_clock, 2)


@pytest.mark.parametrize('name', sorted(PINNED))
def test_the_ranking_value_written_is_the_one_read_back(db_session, name):
    rows = _written_rows(db_session, name)
    value = PINNED[name][0]
    scores = score_sources([type('S', (), {'id': 'a' * 40})()], rows, {}, NOW)['a' * 40]
    if value is None:
        assert scores.evidence == 0.0
    else:
        weight = min(3.0, 1.0 + 600.0 / 1800.0) if value > 0 or name == 'bad_audio' else 1.0
        assert scores.evidence == weight
        assert scores.score == pytest.approx((viewing_record_prior() * 0.5 + weight * value)
                                             / (viewing_record_prior() + weight))


def viewing_record_prior():
    from app.services.stream_history import PRIOR_STRENGTH
    return PRIOR_STRENGTH


def test_a_viewer_report_replaces_only_an_outcome_that_played():
    class Claim:
        problem = 'bad_audio'
    played = [n for n in OUTCOMES if n != 'bad_audio' and viewing_record.reported(n, Claim) == 'bad_audio']
    assert played == ['ok', 'ended', 'stall', 'jumpy', 'stutter', 'handover']


def test_a_viewing_is_read_back_to_where_its_checkpoint_left_it():
    at = NOW
    assert attempt_ended_at(at, 10.0) == at
    assert attempt_ended_at(at, CHECKPOINT_SECONDS) == at
    assert attempt_ended_at(at, 300.0) == at + timedelta(seconds=300.0 - CHECKPOINT_SECONDS)


# Where the live rule and the rehydrated one DIFFER today. Kept as they were,
# not fixed: the table gives the rehydrated answer, attempt_end overrides it live.
@pytest.mark.parametrize('facts, live, rehydrated', [
    # The engine went down after it played: live notes nothing, but the row
    # (ended / early_death) weighs a failure.
    (AttemptFacts(EngineUnavailableError('down'), T, 300.0), None, FAILURE),
    (AttemptFacts(EngineUnavailableError('down'), T, 30.0), None, FAILURE),
    # Cut within its first minute with a clock that looped: live LOOPING, the row says early_death.
    (AttemptFacts(TimeoutError(), T, 30.0, looping=T), LOOPING, FAILURE),
    (AttemptFacts(TimeoutError(), T, 30.0, flapping=T), LOOPING, FAILURE),
    # Left for stutter with the clock also looping or flapping: live LOOPING, the row says stutter.
    (AttemptFacts(SourceStuttering('x'), T, 300.0, looping=T), LOOPING, FAILURE),
    (AttemptFacts(SourceStuttering('x'), T, 300.0, flapping=T), LOOPING, FAILURE),
])
def test_known_differences_between_live_and_rehydrated(facts, live, rehydrated):
    end = end_of_attempt(facts)
    assert end.set_aside == live
    assert reason_for_outcome(end.outcome) == rehydrated


def test_a_viewer_report_weighs_nothing_after_a_restart_though_the_cut_did_live():
    class Claim:
        problem = 'bad_audio'
    end = end_of_attempt(AttemptFacts(TimeoutError(), T, 300.0))
    assert (end.outcome, end.set_aside) == ('stall', FAILURE)
    assert reason_for_outcome(viewing_record.reported(end.outcome, Claim)) is None
