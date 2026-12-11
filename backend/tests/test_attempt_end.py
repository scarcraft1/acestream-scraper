"""How an attempt at a source ended: one pure function decides the outcome
written to stream_attempts, the reason logged and what the set-aside memory
notes, from what happened."""
import pytest

from app.services.attempt_end import AttemptEnd, AttemptFacts, end_of_attempt
from app.services.engine_client import EngineRefusedError, EngineUnavailableError
from app.services.set_aside_sources import FAILURE, LOOPING, NO_DATA
from app.services.stream_relay import EngineStreamError
from app.services.ts_clock import SourceLooping, SourceStuttering

T, F = True, False

CASES = [
    # error, first byte, played, clock looping, clock stuttering -> outcome, reason, set aside, retry
    # The relay left it for its clock.
    (SourceStuttering('x'), T, 40.0, F, T, 'stutter', 'stuttering', FAILURE, F),
    (SourceLooping('x'), T, 40.0, T, F, 'jumpy', 'looping', LOOPING, F),
    # Cut after it played: in its first minute, later, or the source ended.
    (TimeoutError(), T, 30.0, F, F, 'early_death', 'read_timeout', FAILURE, T),
    (TimeoutError(), T, 300.0, F, F, 'stall', 'read_timeout', FAILURE, T),
    (StopAsyncIteration(), T, 300.0, F, F, 'ended', 'upstream_eof', FAILURE, T),
    # A cut of a source whose clock looped or stuttered keeps what the clock saw.
    (TimeoutError(), T, 300.0, T, F, 'jumpy', 'read_timeout', LOOPING, F),
    (TimeoutError(), T, 300.0, F, T, 'stutter', 'read_timeout', FAILURE, F),
    (TimeoutError(), T, 30.0, T, F, 'early_death', 'read_timeout', LOOPING, F),
    # Never played.
    (TimeoutError(), F, 0.0, F, F, 'no_data', 'read_timeout', NO_DATA, F),
    (StopAsyncIteration(), F, 0.0, F, F, 'empty_session', 'upstream_eof', FAILURE, T),
    (EngineRefusedError('no'), F, 0.0, F, F, 'engine_refused', 'engine_refused', FAILURE, T),
    # The engine was down: nothing about the source, no retry, no set-aside.
    (EngineUnavailableError('down'), F, 0.0, F, F, 'engine_unavailable', 'engine_unavailable', None, F),
    (EngineStreamError('broken'), F, 0.0, F, F, 'upstream_error', 'upstream_error', FAILURE, T),
    # The viewer left (or a newer GET took over): no error.
    (None, T, 300.0, F, F, 'ok', None, None, F),
    (None, T, 300.0, T, F, 'jumpy', None, LOOPING, F),
    (None, T, 300.0, F, T, 'stutter', None, FAILURE, F),
    (None, F, 0.0, F, F, None, None, None, F),
]


@pytest.mark.parametrize('error, first_byte, played, looping, stuttering, outcome, reason, set_aside, retry', CASES)
def test_how_an_attempt_ended(error, first_byte, played, looping, stuttering, outcome, reason, set_aside, retry):
    facts = AttemptFacts(error=error, first_byte=first_byte, played=played, looping=looping, stuttering=stuttering)
    assert end_of_attempt(facts) == AttemptEnd(outcome=outcome, reason=reason, set_aside=set_aside, retry=retry)


def test_no_byte_before_a_cut_short_start_time_says_nothing_about_the_source():
    facts = AttemptFacts(error=TimeoutError(), first_byte=False, played=0.0, full_time=False)
    assert end_of_attempt(facts) == AttemptEnd(outcome=None, reason='cut_short', set_aside=None, retry=False)


def test_a_cut_short_start_time_does_not_excuse_a_source_that_played():
    facts = AttemptFacts(error=TimeoutError(), first_byte=True, played=30.0, full_time=False)
    assert end_of_attempt(facts).set_aside is not None


def test_a_flapping_clock_is_left_as_looping_with_its_own_reason():
    from app.services.ts_clock import SourceFlapping
    end = end_of_attempt(AttemptFacts(error=SourceFlapping('x'), first_byte=True, played=40.0, looping=False))
    assert (end.outcome, end.reason, end.set_aside, end.retry) == ('jumpy', 'clock_flapping', LOOPING, False)


def test_a_flapping_clock_still_set_aside_when_the_viewer_left_with_no_other_source():
    end = end_of_attempt(AttemptFacts(error=None, first_byte=True, played=300.0, flapping=True))
    assert (end.outcome, end.set_aside) == ('jumpy', LOOPING)
