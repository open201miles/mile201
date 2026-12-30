"""Model-turn admission across the HTTP event loop and worker threads."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as TurnTimeout
from types import SimpleNamespace

import pytest

from mile201.model_turns import ModelTurns


async def wait_queued(gate, generation):
    for _ in range(500):
        if gate.phase(generation) == {"model_phase": "waiting"}:
            return
        await asyncio.sleep(0.002)
    raise AssertionError("worker did not join the queue")


@pytest.mark.parametrize("legacy", [False, True])
def test_foreground_is_fifo_and_a_waiting_worker_gets_the_fourth_turn(legacy):
    chat = SimpleNamespace() if legacy else pytest.importorskip("miles201_chat")
    target = SimpleNamespace(module=chat)
    other = SimpleNamespace(module=chat)
    assert legacy or callable(chat.select_next_ticket)
    gate, events = ModelTurns(), []

    async def request(number):
        async with gate.foreground(other) as waited:
            assert waited
            events.append(number)
            await asyncio.sleep(0)
            events.append(-number)

    def work():
        with gate.worker(target, "assigned", 5) as ready:
            assert ready
            gate.confirm("assigned")
            assert gate.phase("assigned") == {"model_phase": "resumed"}
            events.append("worker")

    async def schedule():
        with ThreadPoolExecutor(1) as pool:
            async with gate.foreground(target) as waited:
                assert not waited
                background = pool.submit(work)
                await wait_queued(gate, "assigned")
                pending = [asyncio.create_task(request(i)) for i in range(1, 6)]
                await asyncio.sleep(0)
                assert not events
            await asyncio.gather(*pending)
            await asyncio.wrap_future(background)
        assert not gate.phase("assigned")

    asyncio.run(asyncio.wait_for(schedule(), 10))
    expected = [1, -1, 2, -2, 3, -3, 4, -4, 5, -5]
    expected.insert(0 if legacy else 6, "worker")
    assert events == expected


@pytest.mark.parametrize("cancel_when_granted", [False, True])
def test_cancel_before_or_during_grant_never_strands_the_next_request(cancel_when_granted):
    gate = ModelTurns()
    active = SimpleNamespace(module=SimpleNamespace())

    async def pending():
        async with gate.foreground(active):
            raise AssertionError("a cancelled turn started")

    async def probe():
        async with gate.foreground(active):
            task = asyncio.create_task(pending())
            await asyncio.sleep(0)
            if not cancel_when_granted:
                task.cancel()
                await asyncio.sleep(0)
        if cancel_when_granted:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with gate.foreground(active) as waited:
            assert not waited

    asyncio.run(asyncio.wait_for(probe(), 3))


def test_stop_and_timeout_do_not_release_the_running_turn():
    active = SimpleNamespace(module=SimpleNamespace())
    gate = ModelTurns()

    def queued():
        with gate.worker(active, "waiting", 5) as granted:
            return granted

    async def probe():
        async with gate.foreground(active):
            with ThreadPoolExecutor(1) as pool:
                stopped = pool.submit(queued)
                await wait_queued(gate, "waiting")
                gate.withdraw("other")
                assert not stopped.done()
                gate.withdraw("waiting")
                assert not await asyncio.wrap_future(stopped)
                assert not gate.phase("waiting")
                with pytest.raises(TurnTimeout):
                    with gate.worker(active, "expired", 0):
                        pytest.fail("overlap")
                assert not gate.phase("expired")
        with gate.worker(active, "fresh", 0) as granted:
            assert granted and not gate.phase("fresh")

    asyncio.run(probe())


def test_unavailable_policy_releases_waiters_and_does_not_replace_a_completed_reply():
    active = SimpleNamespace(module=SimpleNamespace())
    gate = ModelTurns()

    def fail(*args, **kwargs):
        raise ValueError("invalid binding")

    async def pending():
        async with gate.foreground(active):
            pytest.fail("no policy grant")

    async def probe():
        async with gate.foreground(active):
            task = asyncio.create_task(pending())
            await asyncio.sleep(0)
            active.module = SimpleNamespace(QueueTicket=fail, select_next_ticket=fail)
        with pytest.raises(RuntimeError, match="model_turn_unavailable"):
            await task
        active.module = SimpleNamespace()
        async with gate.foreground(active) as waited:
            assert not waited

    asyncio.run(asyncio.wait_for(probe(), 3))

@pytest.mark.parametrize("legacy", [False, True])
def test_user_orders_precede_schedules_then_background_at_a_safe_boundary(legacy):
    chat = SimpleNamespace() if legacy else pytest.importorskip("miles201_chat")
    target = SimpleNamespace(module=chat)
    gate, events = ModelTurns(), []

    async def interactive():
        async with gate.foreground(target):
            events.append("chat")

    def work(name, category):
        with gate.worker(target, name, 5, category=category) as ready:
            assert ready
            gate.confirm(name)
            events.append(name)

    async def schedule():
        with ThreadPoolExecutor(4) as pool:
            jobs = []
            async with gate.foreground(target):
                for name, category in [("background", "background"), ("schedule", "scheduled"),
                                       ("one", "request"), ("two", "request")]:
                    jobs.append(pool.submit(work, name, category))
                    await asyncio.sleep(0)
                    if jobs[-1].done():
                        jobs[-1].result()
                    await wait_queued(gate, name)
                incoming = asyncio.create_task(interactive())
                await asyncio.sleep(0)
                assert not events
            await incoming
            await asyncio.gather(*(asyncio.wrap_future(job) for job in jobs))

    asyncio.run(asyncio.wait_for(schedule(), 10))
    if legacy:
        assert events == ["background", "schedule", "one", "two", "chat"]
    else:
        assert events == ["chat", "one", "two", "schedule", "background"]
