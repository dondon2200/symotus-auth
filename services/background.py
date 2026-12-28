"""把「不等結果」的非同步工作（LINE 推播等）排進主 event loop。

同步端點跑在工作執行緒裡，沒有 running loop；這裡會改由主 loop 排入，
所以要推播的端點不必為了排工作而寫成 async def（那會讓資料庫查詢卡住其他人的請求）。
"""
import asyncio

import anyio.from_thread

# 持有強引用，否則 event loop 只留弱引用，工作可能在執行前被 GC 掉
_pending: set[asyncio.Task] = set()


def spawn(fn, *args) -> bool:
    """排入 `fn(*args)`。回傳是否排入；沒有任何 event loop 可用（例如同步測試）時回 False。"""
    def start() -> None:
        task = asyncio.get_running_loop().create_task(fn(*args))
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            anyio.from_thread.run_sync(start)
        except RuntimeError:      # 不是 anyio 的工作執行緒
            return False
        return True
    start()
    return True
