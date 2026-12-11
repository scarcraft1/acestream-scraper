"""The viewing record («registro de visionados»): what each outcome of an
attempt at a source means, in one table.

An attempt ends with an outcome (a string written to ``stream_attempts``). The
relay produces it (``attempt_end``), and four readers interpret it: the live
set-aside (``attempt_end``), the set-aside rehydrated after a restart
(``set_aside_sources.seed``), the ranking and the last good source
(``stream_history``), and the viewer's reports (``tuner_playback_service`` and
the ``/tuner`` routes). They all read ``OUTCOMES``: a new outcome is one more
row, and a row cannot be built without saying what it is worth for the ranking
and what it weighs against the source.

Also here: when a row is written (``CHECKPOINT_SECONDS``) and how its end is
read back (``attempt_ended_at``), so the writer and the reader share one number.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

# What an attempt weighs against its source (set_aside_sources memory).
FAILURE = 'failure'
NO_DATA = 'no_data'
LOOPING = 'looping'

# How long each reason keeps a source behind the others. FAILURE only does so
# once FAILURES_TO_SET_ASIDE of them fall within FAILURE_WINDOW_SECONDS.
SET_ASIDE_SECONDS = {
    NO_DATA: 600.0,
    LOOPING: 1800.0,
    FAILURE: 1800.0,
}


@dataclass(frozen=True)
class Outcome:
    #: Value for the ranking (stream_history.score_sources), 0..1; None when the
    #: outcome says nothing about the source. No default: say it.
    value: Optional[float]
    #: What it weighs against the source, a key of SET_ASIDE_SECONDS; None when
    #: nothing. No default: say it.
    set_aside: Optional[str]
    #: Counts as a good viewing for ``stream_history.last_good_source``.
    last_good: bool = False
    #: The source played: a viewer's report replaces this outcome
    #: (``reported``), and it is weighted by how long it was watched.
    played: bool = False
    #: A viewer can report it (the Kodi add-on's menu); it is written at once
    #: and survives however the viewing ends.
    viewer_report: bool = False

    def __post_init__(self) -> None:
        if self.value is not None and not 0.0 <= self.value <= 1.0:
            raise ValueError(f'outcome value out of range: {self.value}')
        if self.set_aside is not None and self.set_aside not in SET_ASIDE_SECONDS:
            raise ValueError(f'unknown set-aside reason: {self.set_aside}')
        if self.value is None and self.set_aside is not None:
            raise ValueError('an outcome that says nothing about the source cannot weigh against it')

    @property
    def set_aside_seconds(self) -> Optional[float]:
        return None if self.set_aside is None else SET_ASIDE_SECONDS[self.set_aside]


OUTCOMES: dict[str, Outcome] = {
    'ok': Outcome(1.0, None, last_good=True, played=True),
    'ended': Outcome(0.5, FAILURE, played=True),
    'stall': Outcome(0.3, FAILURE, played=True),
    # Played, but its clock kept going back: the viewer saw the same play
    # again and again. Low, and weighted by how long it was watched.
    'jumpy': Outcome(0.1, LOOPING, played=True),
    # Played, but kept stepping ahead: the picture stopped and jumped (25-11).
    'stutter': Outcome(0.1, FAILURE, played=True),
    # The viewer said the audio was wrong (03-11: radio commentary over the
    # match): it played, but not what they wanted. Weighted by how long it was
    # watched, like jumpy. Nothing set aside: it is the viewer's report, not a cut.
    'bad_audio': Outcome(0.0, None, viewer_report=True),
    'early_death': Outcome(0.0, FAILURE),
    # No byte in its whole start time.
    'no_data': Outcome(0.0, NO_DATA),
    'empty_session': Outcome(0.0, FAILURE),
    'engine_refused': Outcome(0.0, FAILURE),
    'upstream_error': Outcome(0.0, FAILURE),
    # Not about the source.
    'engine_unavailable': Outcome(None, None),
    # A GET that handed its opening to a newer one (Kodi's second GET): the
    # viewing is recorded once, by the GET that took over. It stands for a
    # good viewing and a played one.
    'handover': Outcome(None, None, last_good=True, played=True),
}

VIEWER_REPORTS = tuple(name for name, row in OUTCOMES.items() if row.viewer_report)
LAST_GOOD_OUTCOMES = tuple(name for name, row in OUTCOMES.items() if row.last_good)


def value_of(outcome: str) -> Optional[float]:
    """The ranking value of ``outcome``; None for one that says nothing (or unknown)."""
    row = OUTCOMES.get(outcome)
    return None if row is None else row.value


def set_aside_reason(outcome: str) -> Optional[str]:
    """What an attempt that ended with ``outcome`` weighs against its source."""
    row = OUTCOMES.get(outcome)
    return None if row is None else row.set_aside


# What ``stream_attempts.set_aside`` holds: the reason the relay set the source
# aside for when the attempt ended (a key of SET_ASIDE_SECONDS), or this when it
# decided on none. NULL is a row written before the column existed.
NOT_SET_ASIDE = 'none'


def stored_set_aside(reason: Optional[str]) -> str:
    """What to write in the row for the reason the relay decided (None: no set-aside)."""
    return NOT_SET_ASIDE if reason is None else reason


def set_aside_of_row(outcome: str, stored: Optional[str]) -> Optional[str]:
    """What a row weighs against its source when it is read back after a
    restart: what the relay decided then, or, for a row without it, what its
    outcome weighs."""
    if stored is None or (stored != NOT_SET_ASIDE and stored not in SET_ASIDE_SECONDS):
        return set_aside_reason(outcome)
    return None if stored == NOT_SET_ASIDE else stored


def is_viewer_report(outcome: str) -> bool:
    row = OUTCOMES.get(outcome)
    return row is not None and row.viewer_report


def reported(outcome: str, claim) -> str:
    """A source the viewer reported keeps the report as its outcome, however its
    viewing ends; one that never played keeps its own."""
    problem = getattr(claim, 'problem', None)
    row = OUTCOMES.get(outcome)
    return problem if problem and row is not None and row.played else outcome


# A viewing is written while it plays, not only when it ends: a machine
# switched off right after Stop never wrote its viewing, however long it was.
# Once a source has played CHECKPOINT_SECONDS it is written as an ``ok`` of that
# length and rewritten every CHECKPOINT_SECONDS; its end rewrites the outcome.
# Shorter than that is Kodi's double GET, and nothing is written early.
# So ``created_at`` is about the end of a short attempt and about
# CHECKPOINT_SECONDS after the start of a long one.
CHECKPOINT_SECONDS = 30.0


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def attempt_ended_at(created_at: datetime, seconds: float) -> datetime:
    """About when an attempt ended, from its row (see CHECKPOINT_SECONDS)."""
    played = max(0.0, float(seconds or 0.0))
    if played >= CHECKPOINT_SECONDS:
        played -= CHECKPOINT_SECONDS
    else:
        played = 0.0
    return _aware(created_at) + timedelta(seconds=played)
