"""Whether someone is watching right now, so background work can wait.

The scheduled status pass opens the engine for every source it checks. On a
small box that ran next to the channel being watched: on 2026-10-14 the
hourly pass started at 21:49, in the middle of a match, and was still going
when the box was switched off at 22:58. The pass only skipped the one source
the relay was playing, not the others on the same engine.

What counts as watching, and for how long (the grace after the last viewer
leaves), is decided in ``app.services.presence``; this is the question the
background work asks. A recording that is about to start also counts: its
capture takes the engine soon.
"""
from typing import Optional


def watching() -> Optional[str]:
    """What someone is watching through, or None when nobody is."""
    from app.services.recording_coordinator import recording_coordinator
    if recording_coordinator.activity():
        return "recording"
    from app.services.presence import presence
    return presence.watching()
