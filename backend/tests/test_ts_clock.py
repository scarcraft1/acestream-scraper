"""The relay logs a source whose own clock (PCR) jumps back, without touching the bytes."""
import asyncio
import logging

from app.services import ts_clock
from app.services.ts_clock import ClockWatch, watch_clock


def _packet(pid, pcr_seconds=None):
    """One 188-byte TS packet, with a PCR in its adaptation field when given."""
    head = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF])
    if pcr_seconds is None:
        return head + bytes([0x10]) + bytes(184)
    base = int(pcr_seconds * 90000) & ((1 << 33) - 1)
    pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                 ((base & 1) << 7) | 0x7E, 0x00])
    adaptation = bytes([7, 0x10]) + pcr
    return head + bytes([0x30]) + adaptation + bytes(184 - len(adaptation))


def _chunk(pcr_seconds, pid=0x100):
    return _packet(pid) * 3 + _packet(pid, pcr_seconds) + _packet(pid) * 3


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_a_clock_going_back_is_logged_once_per_burst(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        for t in (100.0, 100.5, 101.0, 61.0, 61.5, 30.0):
            watch.feed(_chunk(t))
            clock.now += 0.5
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["TV relay source clock went back 40.0 s content_id=abc"]
    assert watch.back_jumps == 2 and round(watch.worst_back, 1) == 40.0


def test_a_steady_clock_and_a_wrapping_pcr_log_nothing(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    top = ts_clock.PCR_WRAP
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        for t in (top - 1.0, top - 0.5, 0.0, 0.5):
            watch.feed(_chunk(t))
            clock.now += 0.5
    assert caplog.records == [] and watch.back_jumps == 0


def test_a_jump_far_ahead_of_the_wall_clock_is_logged(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        watch.feed(_chunk(10.0))
        clock.now += 1
        watch.feed(_chunk(100.0))
    assert [r.getMessage() for r in caplog.records] == ["TV relay source clock jumped ahead 89.0 s content_id=abc"]


def test_only_the_first_pcr_pid_counts_and_misaligned_chunks_are_read():
    watch = ClockWatch("abc", clock=_Clock())
    watch.feed(b"\x00\x01" + _chunk(50.0, pid=0x100) + _chunk(5.0, pid=0x200))
    assert watch.back_jumps == 0


def test_the_wrapper_passes_every_byte_through_and_summarises(caplog):
    chunks = [_chunk(100.0), _chunk(60.0), b"not a transport stream"]

    async def source():
        for c in chunks:
            yield c

    async def read_all():
        return [c async for c in watch_clock(source(), "abc")]

    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        assert asyncio.run(read_all()) == chunks
    assert any("summary content_id=abc back_jumps=1" in r.getMessage() for r in caplog.records)


def test_a_step_ahead_between_two_samples_is_logged_even_without_a_wall_jump(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        for t in (10.0, 10.5, 18.0, 18.5):
            watch.feed(_chunk(t))
            clock.now += 0.5
    assert [r.getMessage() for r in caplog.records] == ["TV relay source clock stepped ahead 7.5 s after 0.5 s content_id=abc"]
    assert watch.forward_steps == 1 and not watch.jumpy


def test_a_burst_of_steady_chunks_is_not_a_step(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        clock.now += 16.0  # sixteen seconds of nothing, then the buffer at once
        for i in range(40):
            watch.feed(_chunk(100.0 + i * 0.4))
            clock.now += 0.01
    assert caplog.records == [] and watch.forward_steps == 0


def test_two_jumps_back_make_a_source_jumpy():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    for t in (100.0, 100.5, 90.0, 90.5, 80.0):
        watch.feed(_chunk(t))
        clock.now += 0.5
    assert watch.back_jumps == 2 and watch.jumpy and watch.watched_seconds == 2.0


def test_a_jump_back_across_the_pcr_wrap_counts_as_a_jump_back(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    top = ts_clock.PCR_WRAP
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        for t in (5.0, 5.5, top - 10.0):
            watch.feed(_chunk(t))
            clock.now += 0.5
    assert [r.getMessage() for r in caplog.records] == ["TV relay source clock went back 15.5 s content_id=abc"]
    assert watch.back_jumps == 1


def _single_jump(back_seconds, after_seconds):
    """A source that plays steadily, then jumps back once."""
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    t = 500.0
    for _ in range(int(after_seconds / 0.5)):
        watch.feed(_chunk(t))
        t += 0.5
        clock.now += 0.5
    watch.feed(_chunk(t - back_seconds))
    return watch


def test_one_large_jump_back_in_the_first_seconds_makes_a_source_jumpy():
    watch = _single_jump(161.9, after_seconds=2.0)
    assert watch.back_jumps == 1 and watch.early_loop and watch.jumpy


def test_one_jump_back_is_not_jumpy_when_late_small_or_a_new_clock_base():
    late = _single_jump(161.9, after_seconds=60.0)
    small = _single_jump(5.0, after_seconds=8.0)
    for watch in (late, small):
        assert watch.back_jumps == 1 and not watch.early_loop and not watch.jumpy
    # A small jump while the engine prebuffers is not counted at all, and a
    # new clock base clears the count.
    for watch in (_single_jump(5.0, after_seconds=2.0), _single_jump(3000.0, after_seconds=2.0)):
        assert watch.back_jumps == 0 and not watch.early_loop and not watch.jumpy


def _play(watch, clock, pcrs, step=0.5):
    for t in pcrs:
        watch.feed(_chunk(t))
        clock.now += step


def test_a_new_clock_base_clears_the_jumps_back_before_it():
    # A source that played fine for 17 min jumped back 23.9 s and then
    # 26,559.7 s, and was set aside 30 min as looping.
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    _play(watch, clock, [1000.0 + 0.5 * i for i in range(17 * 120)])
    t = 1000.0 + 0.5 * (17 * 120)
    _play(watch, clock, [t - 23.9, t - 23.4])
    assert watch.back_jumps == 1
    _play(watch, clock, [t - 23.4 - 26559.7, t - 23.4 - 26559.2, t - 23.4 - 26558.7])
    assert watch.back_jumps == 0 and not watch.jumpy


def test_a_loop_after_a_new_clock_base_is_still_a_loop():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    _play(watch, clock, [5000.0 + 0.5 * i for i in range(120)])
    _play(watch, clock, [100.0, 100.5, 101.0, 71.0, 71.5, 72.0, 42.0])
    assert watch.back_jumps == 2 and watch.jumpy


def test_small_jumps_back_while_the_engine_prebuffers_do_not_count():
    # A source was left at 1.3 s with back_jumps=2 and worst_back=5.4 s.
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    _play(watch, clock, [100.0, 100.3, 94.9, 95.2, 89.8, 90.1], step=0.25)
    assert watch.back_jumps == 0 and not watch.jumpy


def test_the_same_small_jumps_after_the_prebuffer_still_make_a_loop():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    _play(watch, clock, [100.0 + 0.5 * i for i in range(12)])   # 6 s of steady play
    _play(watch, clock, [106.0, 106.5, 100.5, 101.0, 95.5])
    assert watch.back_jumps == 2 and watch.jumpy


def test_a_large_jump_back_while_the_engine_prebuffers_still_counts():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    _play(watch, clock, [100.0, 100.5, 70.0, 70.5, 40.0], step=0.25)
    assert watch.back_jumps == 2 and watch.jumpy


def test_the_summary_is_written_even_without_jumps_so_a_zero_can_be_read(caplog):
    clock = _Clock()
    steady = ClockWatch("abc", clock=clock)
    blind = ClockWatch("def", clock=clock)
    for t in (10.0, 10.5, 11.0):
        steady.feed(_chunk(t))
        clock.now += 0.5
    blind.feed(b"not a transport stream")
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        steady.summary()
        blind.summary()
    lines = [r.getMessage() for r in caplog.records]
    assert any("content_id=abc back_jumps=0" in m and "pcr_samples=3" in m for m in lines)
    assert any("content_id=def back_jumps=0" in m and "pcr_samples=0" in m for m in lines)


def test_a_chunk_that_loses_packet_alignment_is_left_alone():
    # Two aligned packets, then bytes that are not a packet: the watch stops
    # reading there instead of taking a PCR out of the middle of the payload.
    watch = ClockWatch("abc", clock=_Clock())
    watch.feed(_packet(0x100, 100.0) + _packet(0x100) + bytes(188) + _packet(0x100, 50.0))
    assert watch.pcr_samples == 1
    assert watch.back_jumps == 0


def test_a_failing_watch_never_breaks_playback(caplog):
    class Broken(ClockWatch):
        def feed(self, chunk):
            raise RuntimeError('unexpected packet')

    async def source():
        yield b'one'
        yield b'two'

    async def collect():
        return [chunk async for chunk in watch_clock(source(), "abc", Broken("abc"))]

    with caplog.at_level(logging.DEBUG, logger=ts_clock.__name__):
        assert asyncio.run(collect()) == [b'one', b'two']
    assert 'TV relay clock watch failed' in caplog.text


def _looping_source():
    """Jumps back of 5.5 s; the tests that use it set PREBUFFER_SECONDS to
    0 so that they count from the first chunk."""
    async def source():
        for t in (100.0, 100.5, 95.0, 95.5, 90.0, 90.5):
            yield _chunk(t)
    return source()


def test_a_looping_source_is_left_when_the_caller_says_so(caplog, monkeypatch):
    monkeypatch.setattr(ts_clock, "PREBUFFER_SECONDS", 0.0)
    from app.services.ts_clock import SourceLooping

    async def collect(received):
        async for chunk in watch_clock(_looping_source(), "abc", give_up=lambda: True):
            received.append(chunk)

    received = []
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        try:
            asyncio.run(collect(received))
        except SourceLooping:
            pass
        else:
            raise AssertionError("the looping source was not left")
    # Left at the chunk that made it jumpy (the second jump back), not before.
    assert len(received) == 4
    assert "TV relay leaving a looping source content_id=abc back_jumps=2" in caplog.text


def test_a_looping_source_plays_on_when_there_is_nothing_else(monkeypatch):
    monkeypatch.setattr(ts_clock, "PREBUFFER_SECONDS", 0.0)
    async def collect():
        return [c async for c in watch_clock(_looping_source(), "abc", give_up=lambda: False)]

    assert len(asyncio.run(collect())) == 6


def _pcr_chunk(seconds, pid=0x100):
    base = int(seconds * 90000) & ((1 << 33) - 1)
    pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                 ((base & 1) << 7) | 0x7E, 0x00])
    adaptation = bytes([7, 0x10]) + pcr
    packet = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF, 0x30]) + adaptation + bytes(184 - len(adaptation))
    return packet + bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF, 0x10]) + bytes(184)


def test_frequent_steps_ahead_after_a_wait_turn_stuttering_and_spread_ones_do_not():
    from app.services.ts_clock import STUTTER_STEPS, STUTTER_WINDOW, VISIBLE_WAIT_SECONDS, ClockWatch
    now = [0.0]
    wait = VISIBLE_WAIT_SECONDS + 1.0
    often = ClockWatch('a', clock=lambda: now[0])
    for i in range(STUTTER_STEPS + 1):        # a 4 s step after each wait, back to back
        often.feed(_pcr_chunk(10.0 + (wait + 4.0) * i))
        now[0] += wait
    assert often.stuttering and often.doubtful and not often.jumpy

    now[0] = 0.0
    spread = ClockWatch('b', clock=lambda: now[0])
    gap = STUTTER_WINDOW / (STUTTER_STEPS - 2)   # never STUTTER_STEPS inside one window
    for i in range(3 * STUTTER_STEPS):
        spread.feed(_pcr_chunk(10.0 + (gap + 4.0) * i))
        now[0] += gap
    assert spread.forward_steps == 3 * STUTTER_STEPS - 1
    assert not spread.stuttering


def test_steps_ahead_with_no_wait_before_them_do_not_count():
    # 26-11: the source with the commentary the viewer wanted stepped ahead
    # 3-9 s about once every 40 s without a visible wait, and the viewer did
    # not mind; the relay had left it at ten steps in five minutes.
    from app.services.ts_clock import STUTTER_STEPS, ClockWatch
    now = [0.0]
    watch = ClockWatch('a', clock=lambda: now[0])
    for i in range(6 * STUTTER_STEPS):        # steps back to back, half a second apart
        watch.feed(_pcr_chunk(10.0 + 4.5 * i))
        now[0] += 0.5
    assert watch.forward_steps == 6 * STUTTER_STEPS - 1
    assert watch.waited_steps == 0
    assert not watch.stuttering and not watch.doubtful


def test_the_step_line_says_how_long_the_source_waited_before_it(caplog):
    from app.services.ts_clock import ClockWatch
    now = [0.0]
    watch = ClockWatch('abc', clock=lambda: now[0])
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        watch.feed(_pcr_chunk(10.0))
        now[0] += 6.0
        watch.feed(_pcr_chunk(20.0))
    assert [r.getMessage() for r in caplog.records] == [
        "TV relay source clock stepped ahead 10.0 s after 6.0 s content_id=abc"]
    assert watch.waited_steps == 1


def test_up_to_five_waited_steps_a_minute_are_tolerated_and_six_are_stutter():
    # Óscar 27-11: «se aguantan hasta 5 por minuto; con 6 o más el relé la deja».
    from app.services.ts_clock import ClockWatch
    now = [0.0]
    watch = ClockWatch('a', clock=lambda: now[0])
    for i in range(6):                         # five steps of 4 s, each after a 3 s wait
        watch.feed(_pcr_chunk(10.0 + 7.0 * i))
        now[0] += 3.0
    assert watch.waited_steps == 5 and not watch.stuttering
    watch.feed(_pcr_chunk(10.0 + 7.0 * 6))     # the sixth within the same minute
    assert watch.waited_steps == 6 and watch.stuttering


def _play_clock(watch, clock, base_changes, seconds, until=None):
    """Feed one chunk a second for ``seconds``; the PCR runs on by itself and
    jumps by each ``{second: jump}`` of ``base_changes`` at that second."""
    pcr = 1000.0
    for second in range(int(seconds)):
        pcr += 1.0 + base_changes.get(second, 0.0)
        clock.now = 1000.0 + second
        watch.feed(_chunk(pcr % ts_clock.PCR_WRAP))
        if until is not None and watch.flapping and second >= until:
            return second
    return None


# 10-12, ac21a32b: the source danced between clock bases. Seconds from its first
# PCR, jumps in stream seconds (join at 1 s, then ahead, back, ahead, ...).
_DANCING = {1: -6595.4, 19: 17527.0, 33: -10939.5, 50: 10931.6, 102: 10928.2, 130: -17531.8}
# 10-12, e880ab71: steps ahead of 3-9 s now and then, and one new base.
_STEADY = {3: 3.0, 40: 3.6, 95: 4.2, 150: 5.0, 190: 8.0, 233: 6.6, 300: -6000.0, 380: 3.8}


def test_a_source_dancing_between_clock_bases_is_flapping_within_a_minute(caplog):
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        found = _play_clock(watch, clock, _DANCING, 140, until=0)
    # The join at 1 s is not counted: flagged at the third change after it.
    assert found == 50
    assert watch.flapping and watch.doubtful and not watch.jumpy
    assert "TV relay source clock is flapping" in caplog.text


def test_a_source_dancing_is_not_flapping_before_the_third_change():
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock)
    _play_clock(watch, clock, _DANCING, 49)
    assert not watch.flapping


def test_a_steady_source_with_steps_and_one_new_base_is_not_flapping():
    clock = _Clock()
    watch = ClockWatch("e880", clock=clock)
    _play_clock(watch, clock, _STEADY, 600)
    assert not watch.flapping and not watch.doubtful


def test_the_base_a_source_joins_on_is_not_counted():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    # The join plus two more changes in a minute: two counted, not three.
    _play_clock(watch, clock, {1: -5000.0, 20: 7000.0, 40: -7000.0}, 80)
    assert not watch.flapping


def test_changes_spread_over_more_than_the_window_are_not_flapping():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    spread = {1: -5000.0}
    spread.update({60 + 70 * i: (7000.0 if i % 2 == 0 else -7000.0) for i in range(4)})
    _play_clock(watch, clock, spread, 400)
    assert not watch.flapping


def test_a_flapping_source_is_left_when_the_caller_says_so(caplog, monkeypatch):
    from app.services.ts_clock import SourceFlapping, SourceLooping
    monkeypatch.setattr(ts_clock, "FLAP_MIN_GAP_SECONDS", 0.0)
    clock = _Clock()
    pcrs = [100.0, 5000.0, 100.0, 5000.0, 100.0, 5000.0]

    async def source():
        for t in pcrs:
            yield _chunk(t)

    async def collect(received, give_up):
        async for chunk in watch_clock(source(), "abc", ClockWatch("abc", clock=clock), give_up=give_up):
            received.append(chunk)

    received = []
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        try:
            asyncio.run(collect(received, lambda: True))
        except SourceFlapping as exc:
            assert isinstance(exc, SourceLooping)
        else:
            raise AssertionError("the flapping source was not left")
    # Left at the chunk that made the third change after the join.
    assert len(received) == 4
    assert "TV relay leaving a source with a flapping clock content_id=abc" in caplog.text


def test_a_flapping_source_plays_on_when_there_is_nothing_else(monkeypatch):
    monkeypatch.setattr(ts_clock, "FLAP_MIN_GAP_SECONDS", 0.0)
    clock = _Clock()

    async def source():
        for t in (100.0, 5000.0, 100.0, 5000.0, 100.0, 5000.0):
            yield _chunk(t)

    async def collect():
        return [c async for c in watch_clock(source(), "abc", ClockWatch("abc", clock=clock), give_up=lambda: False)]

    assert len(asyncio.run(collect())) == 6


def test_a_flapping_source_asks_for_one_capture_of_the_relay(monkeypatch):
    calls = []

    class _Capture:
        def save_soon(self, reason, label=None, key=None):
            calls.append((reason, label, key))

    monkeypatch.setattr(ts_clock, "relay_capture", _Capture())
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock, capture_label="canal14")
    _play_clock(watch, clock, _DANCING, 140)
    # Of this channel's memory only, and once per source (the cooldown's key).
    assert calls == [("clock-flapping", "canal14", "ac21")]


def test_a_watch_with_no_memory_to_capture_asks_for_nothing(monkeypatch):
    calls = []

    class _Capture:
        def save_soon(self, *args, **kwargs):
            calls.append(args)

    monkeypatch.setattr(ts_clock, "relay_capture", _Capture())
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock)
    _play_clock(watch, clock, _DANCING, 140)
    assert watch.flapping and calls == []


def test_a_failing_capture_does_not_break_the_clock_watch(monkeypatch):
    class _Capture:
        def save_soon(self, *args, **kwargs):
            raise RuntimeError("no capture")

    monkeypatch.setattr(ts_clock, "relay_capture", _Capture())
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock, capture_label="canal14")
    _play_clock(watch, clock, _DANCING, 140)
    assert watch.flapping


def test_a_short_advert_on_its_own_base_is_not_flapping():
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    # Join, then an advert that comes in on another base and leaves within 10 s
    # (in, a splice, out): the changes within 10 s of the last one count as one.
    _play_clock(watch, clock, {1: -5000.0, 30: 7000.0, 34: -3000.0, 38: -4000.0}, 120)
    assert not watch.flapping


def test_every_new_base_and_big_jump_ahead_is_logged_without_the_quiet_time(caplog):
    clock = _Clock()
    watch = ClockWatch("abc", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        _play_clock(watch, clock, {1: -5000.0, 4: 7000.0, 7: -9000.0}, 12)
    lines = [r.getMessage() for r in caplog.records]
    assert sum("new clock base" in m for m in lines) == 2 and sum("jumped ahead" in m for m in lines) == 1


def test_the_summary_says_whether_the_source_was_flapping(caplog):
    clock = _Clock()
    watch = ClockWatch("ac21", clock=clock)
    _play_clock(watch, clock, _DANCING, 140)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        watch.summary()
    assert "flapping=True" in caplog.text
    caplog.clear()
    quiet = ClockWatch("e880", clock=clock)
    with caplog.at_level(logging.INFO, logger=ts_clock.__name__):
        quiet.summary()
    assert "flapping=False" in caplog.text
