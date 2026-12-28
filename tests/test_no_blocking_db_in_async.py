"""async 端點裡不可以直接做同步的資料庫操作：那會卡住整個 event loop，拖慢所有人的請求。

要嘛寫成一般的 `def`（FastAPI 會放到工作執行緒），要嘛用 `await run_in_threadpool(...)`。
這裡用語法樹掃 routers／permissions／services：async 函式本體（不含巢狀的同步函式）若出現
`db.xxx(...)` 或把 `db` 傳給沒有 await 的函式就算違規。
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 刻意保留的例外：(檔案, 函式)
ALLOWED = {
    # 下載進度每隔一批寫一次；持有 progress_lock 時不可 await（曾讓進度凍結），見該處註解
    ("services/gdrive_pipeline.py", "fetch_one"),
    # 關機流程，這時已不再處理請求
    ("services/gdrive_pipeline.py", "shutdown_gdrive_jobs"),
}


def _own_nodes(fn):
    """走訪函式本體，不進入巢狀函式與 lambda（它們另外檢查或在執行緒裡跑）。"""
    stack = list(fn.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def _is_db(node):
    return isinstance(node, ast.Name) and node.id == "db"


def find_blocking_calls(source: str):
    out = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        nodes = list(_own_nodes(fn))
        awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
        for n in nodes:
            if not isinstance(n, ast.Call) or id(n) in awaited:
                continue
            on_db = isinstance(n.func, ast.Attribute) and _is_db(n.func.value)
            if on_db or any(_is_db(a) for a in [*n.args, *(k.value for k in n.keywords)]):
                out.append((fn.name, n.lineno))
    return out


def test_掃描器抓得到違規():
    bad = "async def f(db):\n    db.commit()\n    g(db)\n    await h(db)\n    def k():\n        db.commit()\n"
    assert sorted(find_blocking_calls(bad)) == [("f", 2), ("f", 3)]


def test_async_函式沒有同步的資料庫操作():
    found = []
    for folder in ("routers", "permissions", "services"):
        for path in sorted((ROOT / folder).glob("*.py")):
            rel = f"{folder}/{path.name}"
            found += [f"{rel}:{line} {name}" for name, line in find_blocking_calls(path.read_text(encoding="utf-8"))
                      if (rel, name) not in ALLOWED]
    assert not found, "async 函式裡有同步的資料庫操作：\n" + "\n".join(found)
