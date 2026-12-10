import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import AsyncMock

import pytest

from app.services import probe_queue as module
from app.services.probe_queue import ProbePriority, ProbeQueue


@pytest.fixture
def configured_engine(db_session):
    """Queue tests exercise probes, so configure their mocked engine explicitly."""
    from app.repositories.settings_repository import SettingsRepository
    SettingsRepository(db_session).set_setting('ace_engine_url', 'http://engine.test:6878')


@pytest.mark.asyncio
async def test_priority_fifo_and_non_preemption():
    queue = ProbeQueue(cooldown=0)
    active = queue.enqueue(ProbePriority.BACKGROUND)
    await queue.acquire(active)
    order = []
    async def run(priority, name):
        ticket = queue.enqueue(priority)
        await queue.acquire(ticket)
        order.append(name)
        queue.release(ticket, probed=True)
    tasks = [asyncio.create_task(run(priority, name)) for priority, name in [
        (ProbePriority.BACKGROUND, 'scheduled'), (ProbePriority.MANUAL, 'manual 1'),
        (ProbePriority.PLAYBACK, 'tv 1'), (ProbePriority.MANUAL, 'manual 2'),
        (ProbePriority.PLAYBACK, 'tv 2'),
    ]]
    await asyncio.sleep(.01)
    assert order == []  # The running probe owns its cleanup, even for urgent arrivals.
    queue.release(active, probed=True)
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert order == ['tv 1', 'tv 2', 'manual 1', 'manual 2', 'scheduled']


@pytest.mark.asyncio
@pytest.mark.parametrize('outage,delay', [(False, 2), (True, 10)])
async def test_global_cooldown_allows_new_priority_arrivals(monkeypatch, outage, delay):
    clock = [100.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    queue = ProbeQueue()
    active = queue.enqueue(ProbePriority.BACKGROUND)
    await queue.acquire(active)
    queue.release(active, probed=True, engine_unavailable=outage)
    background = queue.enqueue(ProbePriority.BACKGROUND)
    waiter = asyncio.create_task(queue.acquire(background))
    await asyncio.sleep(.01)
    urgent = queue.enqueue(ProbePriority.PLAYBACK)
    urgent_waiter = asyncio.create_task(queue.acquire(urgent))
    clock[0] += delay - .01
    await asyncio.sleep(.06)
    assert not waiter.done() and not urgent_waiter.done()
    clock[0] += .01
    await asyncio.wait_for(urgent_waiter, 1)
    assert not waiter.done()
    queue.release(urgent, probed=False)
    await asyncio.wait_for(waiter, 1)
    queue.release(background, probed=False)


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_block_other_requests():
    queue = ProbeQueue(cooldown=0)
    active = queue.enqueue(ProbePriority.BACKGROUND)
    await queue.acquire(active)
    urgent = queue.enqueue(ProbePriority.PLAYBACK)
    waiter = asyncio.create_task(queue.acquire(urgent))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    queue.release(active, probed=True)
    next_ticket = queue.enqueue(ProbePriority.BACKGROUND)
    await asyncio.wait_for(queue.acquire(next_ticket), 1)
    queue.release(next_ticket, probed=False)


@pytest.mark.asyncio
async def test_queue_is_shared_across_thread_event_loops():
    queue = ProbeQueue(cooldown=0)
    active = queue.enqueue(ProbePriority.BACKGROUND)
    await queue.acquire(active)
    queued = Event()
    order = []
    def background_thread():
        async def work():
            ticket = queue.enqueue(ProbePriority.BACKGROUND)
            queued.set()
            await queue.acquire(ticket)
            order.append('scheduler')
            queue.release(ticket, probed=True)
        asyncio.run(work())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(background_thread)
        assert await asyncio.to_thread(queued.wait, 1)
        urgent = queue.enqueue(ProbePriority.MANUAL)
        queue.release(active, probed=True)
        await queue.acquire(urgent)
        order.append('http')
        queue.release(urgent, probed=True)
        await asyncio.wrap_future(future)
    assert order == ['http', 'scheduler']


@pytest.mark.asyncio
async def test_scan_skips_result_written_by_request_that_overtook_it(db_session, monkeypatch, configured_engine):
    from sqlalchemy.orm import Session
    from app.models.models import AcestreamChannel
    from app.repositories.channel_repository import ChannelRepository
    from app.services.channel_status_service import ChannelStatusService
    monkeypatch.setattr('app.services.channel_status_service.probe_queue', ProbeQueue(cooldown=0))
    channels = {key: AcestreamChannel(id=key * 40, name=key, is_online=False) for key in 'abcd'}
    db_session.add_all(channels.values())
    db_session.commit()
    started = datetime.now(timezone.utc)
    entered, release = asyncio.Event(), asyncio.Event()
    order = []
    async def probe(self, channel, **kwargs):
        if channel.name == 'a':
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
        order.append(channel.name)
        with Session(bind=db_session.get_bind()) as db:
            ChannelRepository(db).update_channel_status(channel.id, True)
        return {'status': 'online', 'is_online': True}
    monkeypatch.setattr(ChannelStatusService, '_check_channel_status', probe)
    async def check(key, priority):
        return await ChannelStatusService(db_session).check_channel_status(
            channels[key], priority=priority, scan_started_at=started,
        )
    active = asyncio.create_task(check('a', ProbePriority.BACKGROUND))
    await asyncio.wait_for(entered.wait(), 3)
    background = asyncio.create_task(check('b', ProbePriority.BACKGROUND))
    manual = asyncio.create_task(check('c', ProbePriority.MANUAL))
    playback = asyncio.create_task(check('d', ProbePriority.PLAYBACK))
    manual_b = asyncio.create_task(check('b', ProbePriority.MANUAL))
    await asyncio.sleep(.01)
    release.set()
    await asyncio.wait_for(asyncio.gather(active, background, manual, playback, manual_b), 3)
    assert order == ['a', 'd', 'c', 'b']
    assert background.result()['status'] == 'skipped'
    assert background.result()['is_online'] is True
    assert channels['b'].is_online is False  # Loaded scan inventory was stale.


@pytest.mark.asyncio
async def test_manual_request_can_recheck_old_result_but_background_uses_scan_start(db_session, monkeypatch, configured_engine):
    from app.models.models import AcestreamChannel
    from app.services.channel_status_service import ChannelStatusService
    monkeypatch.setattr('app.services.channel_status_service.probe_queue', ProbeQueue(cooldown=0))
    now = datetime.now(timezone.utc)
    channel = AcestreamChannel(id='f' * 40, name='f', is_online=True, last_checked=now - timedelta(minutes=2))
    db_session.add(channel)
    db_session.commit()
    service = ChannelStatusService(db_session)
    service._check_channel_status = AsyncMock(return_value={'status': 'online'})
    result = await service.check_channel_status(channel, priority=ProbePriority.BACKGROUND, scan_started_at=now - timedelta(minutes=5))
    assert result['status'] == 'skipped'
    service._check_channel_status.assert_not_called()
    await service.check_channel_status(channel)
    service._check_channel_status.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_active_probe_finishes_cleanup_before_next_probe(db_session, monkeypatch, configured_engine):
    from app.models.models import AcestreamChannel
    from app.services.channel_status_service import ChannelStatusService
    monkeypatch.setattr('app.services.channel_status_service.probe_queue', ProbeQueue(cooldown=0))
    entered, cleaning, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    urgent_started = asyncio.Event()
    service = ChannelStatusService(db_session)
    async def probe(channel, **kwargs):
        if channel.name == 'scheduled':
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await asyncio.wait_for(cleaned.wait(), 3)
        urgent_started.set()
        return {'status': 'online'}
    service._check_channel_status = probe
    active = asyncio.create_task(service.check_channel_status(AcestreamChannel(id='a' * 40, name='scheduled'), persist=False, priority=ProbePriority.BACKGROUND))
    await asyncio.wait_for(entered.wait(), 3)
    active.cancel()
    await asyncio.wait_for(cleaning.wait(), 3)
    urgent = asyncio.create_task(service.check_channel_status(AcestreamChannel(id='b' * 40, name='urgent'), persist=False, priority=ProbePriority.PLAYBACK))
    await asyncio.sleep(.06)
    assert not urgent_started.is_set()
    cleaned.set()
    with pytest.raises(asyncio.CancelledError):
        await active
    await asyncio.wait_for(urgent, 1)
    assert urgent_started.is_set()


def test_scheduled_task_uses_background_priority_and_counts_skips(alembic_db_session, monkeypatch):
    db_session = alembic_db_session
    from app.repositories.settings_repository import SettingsRepository
    SettingsRepository(db_session).set_setting('ace_engine_url', 'http://engine.test:6878')
    from app.models.models import AcestreamChannel
    from app.tasks import channel_status_task
    channel = AcestreamChannel(id='9' * 40, name='Scheduled', is_active=True)
    db_session.add(channel)
    db_session.commit()
    monkeypatch.setattr(channel_status_task.task_service, 'shutdown_event', Event())
    probe = AsyncMock(return_value={'status': 'skipped'})
    monkeypatch.setattr(channel_status_task.ChannelStatusService, 'check_channel_status', probe)
    result = channel_status_task.run_channel_status_task()
    assert result == {'checked': 0, 'skipped': 1, 'failed': 0, 'online': 0, 'offline': 0}
    assert probe.call_args.kwargs['priority'] == ProbePriority.BACKGROUND
    assert probe.call_args.kwargs['scan_started_at'].tzinfo is not None


@pytest.mark.asyncio
async def test_several_slots_probe_at_once_each_on_its_own_engine():
    """A checking engine answered four sessions at once without errors (fork,
    measured on the device); one slot left the pass at a source every ~27 s."""
    queue = ProbeQueue(cooldown=0, engines=['http://e1', 'http://e2'], sessions_per_engine=2)
    tickets = [queue.enqueue(ProbePriority.BACKGROUND) for _ in range(5)]
    leases = [await asyncio.wait_for(queue.acquire(t), 1) for t in tickets[:4]]
    assert sorted(leases) == ['http://e1', 'http://e1', 'http://e2', 'http://e2']
    fifth = asyncio.create_task(queue.acquire(tickets[4]))
    await asyncio.sleep(.06)
    assert not fifth.done()
    queue.release(tickets[1], probed=True)
    assert await asyncio.wait_for(fifth, 1) == leases[1]
    for ticket in tickets[:1] + tickets[2:]:
        queue.release(ticket, probed=True)


@pytest.mark.asyncio
async def test_background_takes_one_slot_while_someone_watches_and_the_rest_stay_free():
    limit = [1]
    queue = ProbeQueue(cooldown=0, engines=['http://e1'], sessions_per_engine=3,
                       background_limit=lambda: limit[0])
    first, second = queue.enqueue(ProbePriority.BACKGROUND), queue.enqueue(ProbePriority.BACKGROUND)
    await asyncio.wait_for(queue.acquire(first), 1)
    waiter = asyncio.create_task(queue.acquire(second))
    await asyncio.sleep(.06)
    assert not waiter.done()
    urgent = queue.enqueue(ProbePriority.PLAYBACK)
    await asyncio.wait_for(queue.acquire(urgent), 1)  # opening a channel is not held by the cap
    limit[0] = 3
    await asyncio.wait_for(waiter, 1)
    for ticket in (first, second, urgent):
        queue.release(ticket, probed=True)


@pytest.mark.asyncio
async def test_cooldown_is_per_slot():
    clock = [100.0]
    queue = ProbeQueue(cooldown=2, engines=['http://e1'], sessions_per_engine=2)
    import app.services.probe_queue as m
    original = m.monotonic
    m.monotonic = lambda: clock[0]
    try:
        a, b = queue.enqueue(ProbePriority.BACKGROUND), queue.enqueue(ProbePriority.BACKGROUND)
        await queue.acquire(a)
        await queue.acquire(b)
        queue.release(a, probed=True)
        c = queue.enqueue(ProbePriority.BACKGROUND)
        waiter = asyncio.create_task(queue.acquire(c))
        await asyncio.sleep(.06)
        assert not waiter.done()  # a's slot cools down; b's is busy
        queue.release(b, probed=False)  # b never opened a session: no cooldown
        await asyncio.wait_for(waiter, 1)
        queue.release(c, probed=False)
    finally:
        m.monotonic = original


@pytest.mark.asyncio
async def test_each_probe_uses_the_engine_of_its_slot(db_session, monkeypatch, configured_engine):
    from app.models.models import AcestreamChannel
    from app.services.channel_status_service import ChannelStatusService
    monkeypatch.setattr('app.services.channel_status_service.probe_queue',
                        ProbeQueue(cooldown=0, engines=['http://e1:6880', 'http://e2:6882']))
    both_in, seen = asyncio.Event(), []
    async def probe(self, channel, **kwargs):
        seen.append(self._get_engine_url())
        if len(seen) == 2:
            both_in.set()
        await asyncio.wait_for(both_in.wait(), 3)
        return {'status': 'online'}
    monkeypatch.setattr(ChannelStatusService, '_check_channel_status', probe)
    service = ChannelStatusService(db_session)
    await asyncio.gather(*(service.check_channel_status(
        AcestreamChannel(id=key * 40, name=key), persist=False, priority=ProbePriority.BACKGROUND) for key in 'ab'))
    assert sorted(seen) == ['http://e1:6880', 'http://e2:6882']
    assert service._get_engine_url() == 'http://engine.test:6878'  # outside a probe, the configured one


@pytest.mark.parametrize('env,slots,engines', [
    ({}, 1, [None]),
    ({'ACE_CHECK_ENGINE_URL': 'http://127.0.0.1:6880', 'CHECK_ENGINE_SESSIONS': '3'}, 3, ['http://127.0.0.1:6880'] * 3),
    ({'ACE_CHECK_ENGINE_URL': 'http://127.0.0.1:6880', 'CHECK_ENGINE_SESSIONS': '2',
      'CHECK_ENGINE_EXTRA_URLS': 'http://127.0.0.1:6882'}, 4, ['http://127.0.0.1:6880', 'http://127.0.0.1:6882'] * 2),
    ({'CHECK_ENGINE_SESSIONS': '3'}, 1, [None]),  # no dedicated checker: the playback engine keeps one
])
def test_slots_come_from_the_container(monkeypatch, env, slots, engines):
    for key in ('ACE_CHECK_ENGINE_URL', 'CHECK_ENGINE_SESSIONS', 'CHECK_ENGINE_EXTRA_URLS'):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    queue = module.queue_from_environment()
    assert queue.slots == slots and queue._slots == engines


def test_background_holds_one_slot_while_someone_watches(monkeypatch):
    from app.services import viewing
    from app.services.stream_relay import relay_registry
    monkeypatch.setattr(relay_registry, 'last_closed_at', None)
    monkeypatch.setattr(viewing, 'watching', lambda: 'tv relay')
    assert module.background_slots(4) == 1
    monkeypatch.setattr(viewing, 'watching', lambda: None)
    assert module.background_slots(4) == 4


def test_slots_while_watching_come_from_the_container(monkeypatch):
    from app.services import viewing
    monkeypatch.setenv('ACE_CHECK_ENGINE_URL', 'http://127.0.0.1:16879')
    monkeypatch.setenv('CHECK_ENGINE_SESSIONS', '3')
    monkeypatch.setattr(viewing, 'watching', lambda: 'tv relay')
    monkeypatch.delenv('CHECK_SLOTS_WHILE_WATCHING', raising=False)
    assert module.queue_from_environment()._background_limit() == 1
    monkeypatch.setenv('CHECK_SLOTS_WHILE_WATCHING', '3')
    assert module.queue_from_environment()._background_limit() == 3
    monkeypatch.setenv('CHECK_SLOTS_WHILE_WATCHING', '9')  # never more than the slots
    assert module.queue_from_environment()._background_limit() == 3


def test_background_keeps_one_slot_for_a_while_after_the_tv_lets_go(monkeypatch):
    """09-12: Kodi reopens a channel whose source fails every 20-30 s and waits
    up to 2.5 min between tries; in those gaps nobody was watching and three
    checks ran at once, in the middle of the kick-off."""
    from app.services import viewing
    from app.services.stream_relay import relay_registry
    now = {'t': 1000.0}
    monkeypatch.setattr(module.time, 'time', lambda: now['t'])
    monkeypatch.setattr(viewing, 'watching', lambda: None)
    monkeypatch.delenv('VIEWING_GRACE_SECONDS', raising=False)
    monkeypatch.setattr(relay_registry, 'last_closed_at', 1000.0 - 299)
    assert module.background_slots(3) == 1
    monkeypatch.setattr(relay_registry, 'last_closed_at', 1000.0 - 301)
    assert module.background_slots(3) == 3
    monkeypatch.setenv('VIEWING_GRACE_SECONDS', '600')
    assert module.background_slots(3) == 1


def test_the_registry_remembers_when_the_last_relay_closed(monkeypatch):
    from app.services.stream_relay import RelayRegistry, time as relay_time
    monkeypatch.setattr(relay_time, 'time', lambda: 500.0)
    registry = RelayRegistry()
    assert registry.last_closed_at is None
    info = registry._add('cid', 'kodi')
    registry.close(info.id)
    assert registry.last_closed_at == 500.0
