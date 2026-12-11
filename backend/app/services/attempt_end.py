"""How an attempt at a source ended, decided in one place.

The relay hands over what happened (``AttemptFacts``) and gets back three
things (``AttemptEnd``): the outcome written to ``stream_attempts``, the reason
it logs, and what the set-aside memory notes against the source; plus whether
the source is worth one more try. A new case is one more branch here, not one
in each of three chains.

Outcomes: no_data (no byte in time), empty_session (the engine ended it at
once), engine_refused, engine_unavailable, upstream_error, early_death (video,
then dead within EARLY_DEATH_SECONDS), stall (silent after that), ended (the
source ended after that), jumpy (its clock went back: the viewer saw the same
play again; or kept changing base, reason ``clock_flapping``), stutter (it kept stopping and stepping ahead), ok (it played
until the viewer left). A source that sent nothing before a start time cut
short by the channel (not its own) leaves nothing: reason ``cut_short``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from app.services.engine_client import EngineRefusedError, EngineUnavailableError
from app.services.ts_clock import SourceFlapping, SourceLooping, SourceStuttering
from app.services.viewing_record import FAILURE, set_aside_reason

# Video that dies within its first minute is most likely an old broadcast the
# engine still holds pieces of. Its own outcome, for the statistics; against
# the source it weighs as any other cut.
EARLY_DEATH_SECONDS = 60.0


@dataclass(frozen=True)
class AttemptFacts:
    #: What ended it; None when the viewer left or a newer GET took over.
    error: Optional[BaseException]
    #: Whether a first byte of the source arrived.
    first_byte: bool
    #: Seconds from the first byte to the last.
    played: float
    #: What the clock watch saw: jumps back (ClockWatch.jumpy) ...
    looping: bool = False
    #: ... and steps ahead after a visible wait (ClockWatch.stuttering).
    stuttering: bool = False
    #: ... and its clock changing base again and again (ClockWatch.flapping):
    #: recorded as jumpy, like a loop.
    flapping: bool = False
    #: Whether the source had its whole start time. False when the channel's
    #: start budget, the last-resort wait or a resumed opening cut it short:
    #: no byte by then says nothing about the source.
    full_time: bool = True


@dataclass(frozen=True)
class AttemptEnd:
    #: For stream_attempts; None when nothing is written (never played, no error).
    outcome: Optional[str]
    #: For the log line; None when the source did not fail.
    reason: Optional[str]
    #: What the set-aside memory notes (set_aside_sources reasons), or None.
    set_aside: Optional[str]
    #: Whether the same source is worth one more try after a pause.
    retry: bool


def _reason(error: BaseException) -> str:
    # No upstream exception text: it can contain URLs with credentials.
    return ('clock_flapping' if isinstance(error, SourceFlapping) else
            'stuttering' if isinstance(error, SourceStuttering) else
            'looping' if isinstance(error, SourceLooping) else
            'read_timeout' if isinstance(error, TimeoutError) else
            'upstream_eof' if isinstance(error, StopAsyncIteration) else
            'engine_refused' if isinstance(error, EngineRefusedError) else
            'engine_unavailable' if isinstance(error, EngineUnavailableError) else
            'upstream_error')


def _outcome(facts: AttemptFacts) -> Optional[str]:
    error = facts.error
    if facts.first_byte:
        if isinstance(error, SourceStuttering):
            return 'stutter'
        if isinstance(error, SourceLooping):
            return 'jumpy'
        if error is not None and facts.played < EARLY_DEATH_SECONDS:
            return 'early_death'
        played = 'ok' if error is None else 'stall' if isinstance(error, TimeoutError) else 'ended'
        # A source that played but jumped back in time or kept stuttering is
        # recorded against it, not as a good viewing.
        return 'jumpy' if facts.looping or facts.flapping else 'stutter' if facts.stuttering else played
    if error is None:
        return None
    return ('no_data' if isinstance(error, TimeoutError) else
            'empty_session' if isinstance(error, StopAsyncIteration) else
            'engine_refused' if isinstance(error, EngineRefusedError) else
            'engine_unavailable' if isinstance(error, EngineUnavailableError) else
            'upstream_error')


def end_of_attempt(facts: AttemptFacts) -> AttemptEnd:
    """What ``facts`` mean for the source: see the module docstring."""
    error = facts.error
    if not facts.first_byte and isinstance(error, TimeoutError) and not facts.full_time:
        return AttemptEnd(outcome=None, reason='cut_short', set_aside=None, retry=False)
    outcome = _outcome(facts)
    looping = facts.looping or facts.flapping or (isinstance(error, SourceLooping) and not isinstance(error, SourceStuttering))
    stuttering = facts.stuttering or isinstance(error, SourceStuttering)
    # What each outcome weighs is the viewing record's row (the same one a
    # restart reads back); only which row applies is decided here.
    if looping and facts.first_byte:
        kind = 'jumpy'
    elif stuttering and facts.first_byte:
        # Leaving for stutter counts as one failure, not a set-aside of its own.
        kind = 'stutter'
    elif error is None or isinstance(error, EngineUnavailableError):
        # The engine was down: nothing about the source (no pause, no retry).
        kind = None
    else:
        # A cut, an engine refusal or stream error, an empty session: its own row.
        kind = outcome
    set_aside = set_aside_reason(kind) if kind else None
    retry = set_aside == FAILURE and error is not None and not stuttering
    return AttemptEnd(outcome=outcome, reason=_reason(error) if error is not None else None,
                      set_aside=set_aside, retry=retry)
