"""services/background.spawn：async 端點、同步端點（工作執行緒）都排得進主 event loop。"""
import asyncio

from fastapi.concurrency import run_in_threadpool

from services import background


def test_在_event_loop_與工作執行緒都會執行():
    seen = []

    async def job(x):
        seen.append(x)

    async def main():
        assert background.spawn(job, "loop") is True
        assert await run_in_threadpool(background.spawn, job, "thread") is True
        await asyncio.gather(*list(background._pending))

    asyncio.run(main())
    assert sorted(seen) == ["loop", "thread"]


def test_沒有_event_loop_時回_False():
    async def job():
        raise AssertionError("不該執行")

    assert background.spawn(job) is False
