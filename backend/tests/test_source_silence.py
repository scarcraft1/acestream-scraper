"""Fork (10-12): while a TV relay source is silent the relay writes down what
the engine says about it, to tell a stuck session from a bursty one. On 09-12
three 25-s cuts came back 1-13 s after the relay asked again; a healthy
low-bitrate source can be silent 16 s. Only a log line: nothing changes."""
import logging

from app.services.engine_client import EngineStats
from app.services.source_silence import SilenceWatch


def _watch(stats, clock):
    calls = []

    def stat():
        calls.append(clock['t'])
        value = stats.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    return SilenceWatch(stat, 'abc123', clock=lambda: clock['t']), calls


def test_nothing_is_asked_while_bytes_flow_or_in_the_first_seconds_of_silence(caplog):
    clock = {'t': 100.0}
    watch, calls = _watch([], clock)
    watch.data()
    clock['t'] = 104.9
    watch.poll()
    assert calls == []


def test_a_silence_is_written_down_with_the_engine_every_two_seconds(caplog):
    caplog.set_level(logging.INFO, logger='app.services.source_silence')
    clock = {'t': 100.0}
    watch, calls = _watch([EngineStats('dl', 7, 120, 3, downloaded=5000),
                           EngineStats('dl', 7, 0, 0, downloaded=5000)], clock)
    watch.data()
    clock['t'] = 105.0
    watch.poll()
    clock['t'] = 106.0
    watch.poll()            # too soon after the last question
    clock['t'] = 107.0
    watch.poll()
    assert calls == [105.0, 107.0]
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        'TV relay silence content_id=abc123 silent=5 s engine status=dl peers=7 speed_down=120 downloaded=5000',
        'TV relay silence content_id=abc123 silent=7 s engine status=dl peers=7 speed_down=0 downloaded=5000',
    ]


def test_new_bytes_end_the_silence_and_a_failing_engine_is_written_down_too(caplog):
    caplog.set_level(logging.INFO, logger='app.services.source_silence')
    clock = {'t': 0.0}
    watch, calls = _watch([RuntimeError('timed out'), EngineStats('dl', 1, 0, 0)], clock)
    watch.data()
    clock['t'] = 6.0
    watch.poll()
    clock['t'] = 6.5
    watch.data()
    clock['t'] = 9.0
    watch.poll()            # 2.5 s of a new silence: nothing yet
    clock['t'] = 11.5
    watch.poll()
    assert calls == [6.0, 11.5]
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0] == 'TV relay silence content_id=abc123 silent=6 s engine stat failed: timed out'
    assert lines[1].endswith('silent=5 s engine status=dl peers=1 speed_down=0 downloaded=None')


# --- The rules (one place), with the thresholds as they are. ---

def test_the_thresholds_are_the_ones_the_viewer_sees():
    from app.services import source_silence as silence, stream_relay
    # Media silence (nulls dropped): 25 s, a minute once it has played 30 s.
    assert silence.tolerated_silence(0) == 25.0
    assert silence.tolerated_silence(29.9) == 25.0
    assert silence.tolerated_silence(30.0) == 60.0
    assert silence.CARD_MIDSTREAM_SECONDS == 25.0
    # Raw silence (nulls counted): the engine adapter's httpx read timeout.
    assert silence.RAW_SILENCE_SECONDS == 30.0
    assert stream_relay.RELAY_TIMEOUT.read == silence.RAW_SILENCE_SECONDS
    # A healthy bursty source is silent up to 16.4 s between pieces.
    assert silence.SILENCE_SECONDS > 16.4 * 1.4
