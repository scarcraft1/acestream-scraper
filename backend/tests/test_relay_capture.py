"""Fork: what a TV relay sent in the last minutes, saved on demand (relay_capture)."""
from datetime import datetime

import anyio
import pytest

from app.services.relay_capture import CaptureConfig, RelayCapture


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _capture(tmp_path, clock, max_bytes=10, after=5, keep=10):
    return RelayCapture(CaptureConfig(max_bytes=max_bytes, directory=tmp_path, after_seconds=after, keep=keep),
                        clock=clock, now=lambda: datetime(2026, 12, 9, 21, 0, 0))


async def _source(chunks, clock, step=1.0, gate=None):
    for index, chunk in enumerate(chunks):
        if gate is not None and index == gate[0]:
            await gate[1].wait()
        clock.now += step
        yield chunk


@pytest.mark.asyncio
async def test_the_bytes_pass_unchanged_and_nothing_is_written_without_a_save(tmp_path):
    clock = Clock()
    capture = _capture(tmp_path, clock)
    out = [chunk async for chunk in capture.tap(_source([b'aaaa', b'bbbb', b'cccc'], clock), 'canal16')]
    assert out == [b'aaaa', b'bbbb', b'cccc']
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_save_writes_the_last_bytes_kept_and_what_follows_for_a_while(tmp_path):
    clock = Clock()
    capture = _capture(tmp_path, clock, max_bytes=8, after=2.5)
    saved = anyio.Event()
    out, names = [], []
    stream = capture.tap(_source([b'1111', b'2222', b'3333', b'4444', b'5555', b'6666', b'7777'], clock,
                                 gate=(3, saved)), 'canal16')

    async def save_after_three():
        while len(out) < 3:
            await anyio.sleep(0)
        names.extend(await capture.save('stalled'))
        saved.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(save_after_three)
        async for chunk in stream:
            out.append(chunk)

    assert names == ['20261209-210000-canal16-stalled.ts']
    media = (tmp_path / names[0]).read_bytes()
    # The memory held 8 bytes (2222 3333); then 2.5 s more of what came (4444 5555, and 6666 reached the end).
    assert media == b'2222333344445555' + b'6666'
    index = (tmp_path / names[0]).with_suffix('.idx').read_text().splitlines()
    assert index[0] == '0.000,0,4' and index[1] == '1.000,4,4' and index[-1] == '4.000,16,4'


@pytest.fixture
def tuner_open(monkeypatch):
    from app.config.settings import get_settings
    from app.services.tuner_network import get_tuner_gate
    monkeypatch.setenv('TUNER_ALLOWED_NETWORKS', '*')
    get_settings.cache_clear()
    get_tuner_gate.cache_clear()
    yield
    get_settings.cache_clear()
    get_tuner_gate.cache_clear()


def test_off_by_default_the_endpoint_says_so(client, tuner_open, monkeypatch):
    from app.api.endpoints import tuner
    monkeypatch.setattr(tuner, 'relay_capture', RelayCapture(CaptureConfig()))
    assert client.post('/tuner/capture').status_code == 404


def test_on_the_endpoint_saves_what_is_playing(client, tuner_open, monkeypatch, tmp_path):
    from app.api.endpoints import tuner
    monkeypatch.setattr(tuner, 'relay_capture', RelayCapture(CaptureConfig(max_bytes=1024, directory=tmp_path)))
    response = client.post('/tuner/capture?reason=stream stalled')
    assert response.status_code == 200 and response.json() == {'files': []}


@pytest.mark.asyncio
async def test_only_the_last_captures_are_kept(tmp_path):
    for name in ('20261201-a.ts', '20261202-b.ts', '20261203-c.ts'):
        (tmp_path / name).write_bytes(b'x')
        (tmp_path / name).with_suffix('.idx').write_text('')
    capture = _capture(tmp_path, Clock(), keep=2)
    capture._prune()
    assert sorted(p.name for p in tmp_path.iterdir()) == ['20261202-b.idx', '20261202-b.ts',
                                                         '20261203-c.idx', '20261203-c.ts']


def test_the_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv('TUNER_CAPTURE_MB', '64')
    monkeypatch.setenv('TUNER_CAPTURE_DIR', '/tmp/x')
    config = CaptureConfig.from_env()
    assert config.max_bytes == 64 * 1024 * 1024 and str(config.directory) == '/tmp/x'
    assert config.after_seconds == 60 and config.keep == 10


@pytest.mark.asyncio
async def test_a_slow_disk_keeps_the_capture_in_order_and_whole(tmp_path, monkeypatch):
    import time as real_time
    from app.services import relay_capture as module
    slow = module._write

    def slow_write(*args):
        real_time.sleep(0.2)
        return slow(*args)

    monkeypatch.setattr(module, '_write', slow_write)
    clock = Clock()
    capture = _capture(tmp_path, clock, max_bytes=8, after=3)
    chunks = [b'%04d' % n for n in range(40)]
    out, names = [], []

    async def source():
        for chunk in chunks:
            await anyio.sleep(0.02)
            clock.now += 1
            yield chunk

    async def save_soon():
        while len(out) < 3:
            await anyio.sleep(0.01)
        names.extend(await capture.save('manual'))
        sent_by_then.append(len(out))

    sent_by_then = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(save_soon)
        async for chunk in capture.tap(source(), 'canal16'):
            out.append(chunk)

    media = (tmp_path / names[0]).read_bytes()
    start = b''.join(chunks).index(media[:4])
    # In order, with no gap: the memory, then everything that came while it was written.
    assert media == b''.join(chunks)[start:start + len(media)]
    # Saved when the third chunk came (clock 103): it runs at least to 106, the sixth.
    assert start // 4 + len(media) // 4 - 1 >= 5


@pytest.mark.asyncio
async def test_save_soon_writes_one_capture_without_making_the_caller_wait(tmp_path):
    clock = Clock()
    capture = _capture(tmp_path, clock, max_bytes=8, after=2.5)
    out = []
    stream = capture.tap(_source([b'1111', b'2222', b'3333', b'4444'], clock), 'canal16')
    async for chunk in stream:
        out.append(chunk)
        if len(out) == 3:
            # Twice (two watches, or one watch asking again): one file.
            capture.save_soon('clock-flapping')
            capture.save_soon('clock-flapping')
            await anyio.sleep(0.2)
    names = sorted(path.name for path in tmp_path.glob('*.ts'))
    assert names == ['20261209-210000-canal16-clock-flapping.ts']


@pytest.mark.asyncio
async def test_save_soon_never_raises_even_when_the_save_fails(tmp_path, caplog):
    capture = _capture(tmp_path, Clock())

    async def broken(reason, label=None):
        raise RuntimeError('disk on fire')

    capture.save = broken
    capture.save_soon('clock-flapping')
    await anyio.sleep(0.05)
    assert 'disk on fire' in caplog.text


def test_save_soon_without_a_running_loop_or_with_capture_off_does_nothing(tmp_path):
    _capture(tmp_path, Clock()).save_soon('clock-flapping')
    RelayCapture(CaptureConfig()).save_soon('clock-flapping')
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_save_with_a_label_writes_only_that_relays_memory(tmp_path):
    clock = Clock()
    capture = _capture(tmp_path, clock, max_bytes=100, after=0)
    gate = anyio.Event()

    async def drain(chunks, label, out):
        async for chunk in capture.tap(_source(chunks, clock, gate=(len(chunks) - 1, gate)), label):
            out.append(chunk)

    one, two = [], []
    async with anyio.create_task_group() as tg:
        tg.start_soon(drain, [b'aaaa', b'aaaa', b'aaaa'], 'canal1', one)
        tg.start_soon(drain, [b'bbbb', b'bbbb', b'bbbb'], 'fuente2', two)
        while len(one) < 2 or len(two) < 2:
            await anyio.sleep(0)
        names = await capture.save('clock-flapping', label='fuente2')
        gate.set()
    assert names == ['20261209-210000-fuente2-clock-flapping.ts']
    assert [p.name for p in tmp_path.glob('*.ts')] == names
    assert set((tmp_path / names[0]).read_bytes()) == {ord('b')}


@pytest.mark.asyncio
async def test_a_source_is_captured_once_in_its_cooldown(tmp_path):
    clock = Clock()
    capture = _capture(tmp_path, clock)
    saved = []

    async def fake_save(reason, label=None):
        saved.append((reason, label))
        return []

    capture.save = fake_save
    capture.save_soon('clock-flapping', label='canal1', key='aaaa')
    await anyio.sleep(0.02)
    clock.now += 600
    capture.save_soon('clock-flapping', label='canal1', key='aaaa')   # the same source again: no
    capture.save_soon('clock-flapping', label='canal1', key='bbbb')   # another one: yes
    await anyio.sleep(0.02)
    clock.now += 1300
    capture.save_soon('clock-flapping', label='canal1', key='aaaa')   # 30 min after the first: yes
    await anyio.sleep(0.02)
    assert len(saved) == 3


def test_captures_that_the_relay_asks_for_never_push_out_the_ones_asked_by_hand(tmp_path):
    names = ['20261201-100000-canal1-stalled', '20261201-110000-canal1-manual',
             '20261202-100000-canal1-clock-flapping', '20261202-110000-canal1-clock-flapping',
             '20261202-120000-canal1-clock-flapping']
    for name in names:
        (tmp_path / (name + '.ts')).write_bytes(b'x')
        (tmp_path / (name + '.idx')).write_text('')
    capture = _capture(tmp_path, Clock(), keep=2)
    capture._prune()
    kept = sorted(p.stem for p in tmp_path.glob('*.ts'))
    assert names[0] in kept and names[1] in kept
    assert sum('clock-flapping' in k for k in kept) == 2 and names[2] not in kept
