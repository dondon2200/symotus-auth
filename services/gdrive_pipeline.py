"""Google Drive 匯入流程：列檔、下載到 NAS、送 Spark，以及中斷後的回收與續傳。"""
import asyncio
import logging
import os
import re
import struct
import time
from datetime import datetime
from typing import Optional

import httpx
from fastapi.concurrency import run_in_threadpool
from fastapi import HTTPException
from sqlalchemy.orm import Session

from auth import create_gdrive_callback_ticket
from config import settings
from models import GDriveJob
from services import google_oauth, spark_jobs

logger = logging.getLogger(__name__)

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
# 並發路數。sem 同時夾住下載與寫檔，所以它也是「同時有幾張圖佔著記憶體」的上限。
#
# 實測基準（job 41 完整一輪，65541 張縮圖）：
#   48 路 → 11.9 張/s、11.7 MB/s，記憶體峰值 ~433 MiB
# 同一台 NFS 在 12 路搭 11 MB 原檔時跑到 42.8 MB/s，可見瓶頸不是頻寬而是
# 每檔的往返與 NFS metadata 開銷——那是靠並發數而非頻寬去攤平的，所以加倍。
#
# 記憶體成本：96 x ~1 MB ≈ 100 MB 在途緩衝，容器上限 2 GiB，有充裕餘裕。
# 縮圖走簽名 URL，不吃 Drive API 配額也不爭用 token 鎖，拉高是安全的。
# 若出現大量 429 或記憶體逼近上限，用 GDRIVE_DOWNLOAD_CONCURRENCY 調回 48。
DOWNLOAD_CONCURRENCY = int(os.getenv("GDRIVE_DOWNLOAD_CONCURRENCY", "96"))

# 縮圖下載：Drive 的 thumbnailLink 由 Google 端縮好，省掉傳輸用不到的像素。
# 實測 6000x4000（10.7 MB）的來源：=s2560 得 2560x1707（940 KB）、=s4096 得
# 4096x2731（1884 KB）。輸出 1080p/4K 都仍是「降採樣」，不損畫質。
THUMBNAIL_SIZES = {1920: 2560, 3840: 4096}   # 輸出寬 -> 要求的縮圖最長邊
THUMBNAIL_MIN_BYTES = 1024                   # 小於此視為錯誤頁而非圖片

# 每下載幾張回寫一次進度。commit 是同步的（持鎖時不能 await），間隔太小會頻繁
# 阻塞 event loop：71789 張以 25 為間隔要 2871 次。
PROGRESS_COMMIT_EVERY = 200

# Spark 單一資料夾的張數上限（超過回 422）。送件前一律抽樣到這個數以下，否則
# 會像 job 41 那樣下載完 65541 張、花掉一小時才被擋下來。
SPARK_MAX_IMAGES = int(os.getenv("SPARK_MAX_IMAGES", "50000"))

# 下載階段（本服務進程自己擁有）的狀態：進程一沒，這些 job 就是孤兒，必須回收成 interrupted。
# submitted/processing 不列入——那時工作已交給 Spark，重啟不影響它。
GDRIVE_OWNED_STATUSES = ("pending", "listing", "downloading")

# 正在跑的下載任務：job_id -> asyncio.Task。
# 兩個用途：(1) 關機時知道有哪些 job 要標成 interrupted；(2) 持有 Task 強引用，避免
# asyncio.create_task 的回傳值被 GC 回收導致任務中途消失。
_RUNNING_GDRIVE_TASKS: dict[int, asyncio.Task] = {}


async def _list_drive_images(token_mgr: "google_oauth._TokenManager", folder_id: str,
                             max_images: Optional[int] = None,
                             _seen: Optional[set] = None, _depth: int = 0) -> list[dict]:
    """用消費者授權遞迴列出資料夾內所有圖片（drive.readonly scope）。

    遞迴展開子資料夾（最深 8 層），含 Shared Drive，以 file id 去重避免捷徑重複計算。
    """
    if _depth > 8:
        return []
    if _seen is None:
        _seen = set()

    images: list[dict] = []
    limit = max_images or 100_000
    FOLDER_MIME = "application/vnd.google-apps.folder"
    base_params = {
        "q": f"'{folder_id}' in parents and trashed=false",
        "fields": ("nextPageToken,files(id,name,mimeType,size,thumbnailLink,"
                   "shortcutDetails)"),
        "pageSize": "1000",
        "orderBy": "name",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }

    page_token = None
    async with httpx.AsyncClient(timeout=30) as client:
        while len(images) < limit:
            access = await token_mgr.get()
            params = {**base_params}
            if page_token:
                params["pageToken"] = page_token

            resp = await client.get(GDRIVE_FILES_URL, params=params,
                                    headers={"Authorization": f"Bearer {access}"})
            if resp.status_code == 401:
                await token_mgr.force_refresh()
                continue
            if resp.status_code != 200:
                raise HTTPException(400, f"無法列出資料夾內容（{resp.status_code}）：{resp.text[:200]}")

            data = resp.json()
            for f in data.get("files", []):
                mime = f.get("mimeType", "")
                fid = f["id"]

                # 展開捷徑：取真實目標 id／mimeType
                if mime == "application/vnd.google-apps.shortcut":
                    sd = f.get("shortcutDetails", {})
                    fid = sd.get("targetId", fid)
                    mime = sd.get("targetMimeType", "")

                if fid in _seen:
                    continue
                _seen.add(fid)

                if mime == FOLDER_MIME:
                    sub = await _list_drive_images(token_mgr, fid, limit - len(images), _seen, _depth + 1)
                    images.extend(sub)
                elif mime.startswith("image/"):
                    images.append({"id": fid, "name": f["name"], "mimeType": mime,
                                   "thumbnailLink": f.get("thumbnailLink")})

            page_token = data.get("nextPageToken")
            if not page_token:
                break

    return images[:limit]


def _thumbnail_size_for(resolution: Optional[str]) -> Optional[int]:
    """依輸出解析度決定要跟 Google 要多大的縮圖；無法判斷就回 None（走原檔）。

    只有「縮圖尺寸 ≥ 輸出尺寸」才會啟用——否則等於拿上採樣的圖去生成影片，畫質會軟。
    """
    if not resolution:
        return None
    m = re.match(r"\s*(\d+)\s*[xX×]\s*(\d+)", resolution)
    if not m:
        return None
    return THUMBNAIL_SIZES.get(int(m.group(1)))


def _rewrite_thumbnail_url(link: str, size: int) -> str:
    """把 thumbnailLink 尾端的 =s220 之類改寫成要求的尺寸。"""
    if "=" in link.rsplit("/", 1)[-1]:
        return re.sub(r"=[^/]*$", f"=s{size}", link)
    return f"{link}=s{size}"


def _jpeg_width(data: bytes) -> Optional[int]:
    """從 JPEG 的 SOF 標頭讀出寬度，用來確認縮圖真的有要求的尺寸。

    Google 對某些檔案可能給不到要求的大小（例如來源本身就小），那時必須退回原檔，
    否則會拿上採樣的圖去輸出而使用者看不出原因。
    """
    try:
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                return struct.unpack(">H", data[i + 5:i + 7])[0]
            i += seg_len
    except Exception:
        pass
    return None


async def _fresh_thumbnail_link(session: httpx.AsyncClient, token_mgr: "google_oauth._TokenManager",
                                file_id: str) -> Optional[str]:
    """重新取得單一檔案的 thumbnailLink。

    thumbnailLink 是短效簽名 URL，列檔到下載完可能跨數十分鐘，過期後整批會 403。
    與其猜它的壽命再分批 re-list，不如在失敗當下換一條新的——自癒且不必知道壽命。
    """
    try:
        access = await token_mgr.get()
        r = await session.get(f"{GDRIVE_FILES_URL}/{file_id}",
                              params={"fields": "thumbnailLink", "supportsAllDrives": "true"},
                              headers={"Authorization": f"Bearer {access}"})
        if r.status_code == 200:
            return r.json().get("thumbnailLink")
    except Exception:
        pass
    return None


async def _download_thumbnail(session: httpx.AsyncClient, token_mgr: "google_oauth._TokenManager",
                              item: dict, size: int, min_width: int) -> Optional[bytes]:
    """下載指定尺寸的縮圖；任何不確定的情況都回 None 讓呼叫端退回原檔。

    縮圖是簽名 URL，不需要（也不該）帶 Authorization——省掉 token 鎖的爭用，
    這正是能把並發拉到數十路的原因。
    """
    link = item.get("thumbnailLink")
    for attempt in range(2):
        if not link:
            link = await _fresh_thumbnail_link(session, token_mgr, item["id"])
            if not link:
                return None
        try:
            resp = await session.get(_rewrite_thumbnail_url(link, size), follow_redirects=True)
        except Exception:
            link = None
            continue
        if resp.status_code == 200 and len(resp.content) >= THUMBNAIL_MIN_BYTES:
            width = _jpeg_width(resp.content)
            if width is not None and width < min_width:
                return None      # 尺寸不足：退回原檔，不能拿上採樣的圖充數
            item["thumbnailLink"] = link
            return resp.content
        # 403/404/410 多半是簽名過期 → 換一條新的再試一次
        link = None
    return None


async def _fetch_and_store(session: httpx.AsyncClient, token_mgr: "google_oauth._TokenManager",
                           sem: asyncio.Semaphore, item: dict, dest_path: str,
                           thumb_size: Optional[int], out_width: int, stats: dict) -> None:
    """抓一張圖並寫進 NAS。下載與寫檔都在 sem 之內。

    sem 是「同時有幾張圖佔著記憶體」的唯一上限，所以寫檔不能移到 sem 之外——那樣
    下載（快、數十路）會遠遠超前 NFS 寫入，每張未寫出的圖都以 bytes 留在 RAM。
    """
    async with sem:
        data = None
        if thumb_size:
            data = await _download_thumbnail(session, token_mgr, item, thumb_size, out_width)
        if data is not None:
            stats["thumb"] = stats.get("thumb", 0) + 1
        else:
            data = await _download_file_api(session, token_mgr, item["id"])
            if data is not None:
                stats["orig"] = stats.get("orig", 0) + 1
        if data:
            stats["bytes"] = stats.get("bytes", 0) + len(data)
            await asyncio.to_thread(_write_file, dest_path, data)


def _write_file(path: str, data: bytes):
    with open(path, "wb") as fp:
        fp.write(data)


def _existing_sizes(nas_path: str) -> dict[str, int]:
    """列出目錄內既有檔案的 name -> size，供續傳時跳過已下載的照片。

    只認 size > 0 的檔案；大小為 0 的殘檔（上次被砍在寫入當下）會被重新下載覆蓋。
    NFS 上 7 萬筆 scandir 約數秒，只在下載開始前做一次。
    """
    sizes: dict[str, int] = {}
    try:
        with os.scandir(nas_path) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_file():
                        sizes[e.name] = e.stat().st_size
                except OSError:
                    continue
    except FileNotFoundError:
        pass
    return sizes


async def _download_file_api(session: httpx.AsyncClient, token_mgr: "google_oauth._TokenManager", file_id: str) -> Optional[bytes]:
    """用消費者權限 + Drive API v3 files.get?alt=media 下載單張圖片（高配額、不限速、不跳病毒掃描頁）。"""
    url = f"{GDRIVE_FILES_URL}/{file_id}"
    params = {"alt": "media", "supportsAllDrives": "true"}
    for attempt in range(4):
        try:
            access = await token_mgr.get()
            resp = await session.get(url, params=params,
                                     headers={"Authorization": f"Bearer {access}"},
                                     follow_redirects=True, timeout=120)
            if resp.status_code == 200 and len(resp.content) > 0:
                return resp.content
            if resp.status_code == 401:
                await token_mgr.force_refresh()
                continue
            if resp.status_code in (403, 429, 500, 502, 503) and attempt < 3:
                await asyncio.sleep(2 ** attempt)  # 1s, 2s, 4s 退避
                continue
            return None
        except Exception:
            if attempt < 3:
                await asyncio.sleep(2 ** attempt)
    return None




def _sample_by_day(nas_path: str, frames_needed: int):
    """下載完之後，按天平均抽取照片，確保每天都有幀出現在影片中。
    抽完的照片保留，其餘從 NAS 刪除，再送 Spark。

    frames_needed 是目標張數（時長 x fps，或 Spark 的硬上限）。已經不多於目標時
    直接返回，所以重複呼叫是安全的（續傳會用到這個性質）。
    """
    from collections import defaultdict

    all_files = sorted([
        f for f in os.listdir(nas_path)
        if not f.startswith(".") and os.path.isfile(os.path.join(nas_path, f))
    ])
    total = len(all_files)

    if total <= frames_needed:
        return  # 不需要抽取

    # 嘗試從檔名解析日期（YYYYMMDD 或 YYYY-MM-DD 或 YYYY_MM_DD）
    date_pattern = re.compile(r'(\d{4})[_\-]?(\d{2})[_\-]?(\d{2})')
    by_day = defaultdict(list)
    no_date = []
    for f in all_files:
        m = date_pattern.search(f)
        if m:
            by_day[f"{m.group(1)}{m.group(2)}{m.group(3)}"].append(f)
        else:
            no_date.append(f)

    if not by_day:
        # 沒找到日期 → 全局等間距抽取
        step = total / frames_needed
        keep = set(all_files[int(i * step)] for i in range(frames_needed))
    else:
        days = sorted(by_day.keys())
        frames_per_day = max(1, frames_needed // len(days))
        keep = set()
        for day in days:
            day_files = sorted(by_day[day])
            n = len(day_files)
            if n <= frames_per_day:
                keep.update(day_files)
            else:
                step = n / frames_per_day
                keep.update(day_files[int(i * step)] for i in range(frames_per_day))

    # 按天分配保證「每天都有」，但不保證總數：天數比目標張數多時，每天各留一張
    # 就已經超出目標。這裡再等間距壓一次，讓「不超過 frames_needed」成為硬保證——
    # Spark 的張數上限靠這個函式把關，超出就是 422 白跑一趟。
    if len(keep) > frames_needed:
        ordered = sorted(keep)
        step = len(ordered) / frames_needed
        keep = set(ordered[int(i * step)] for i in range(frames_needed))

    # 刪除不在 keep 集合裡的檔案
    for f in all_files:
        if f not in keep:
            try:
                os.remove(os.path.join(nas_path, f))
            except Exception:
                pass


def _count_photos(nas_path: str) -> int:
    return sum(1 for x in os.listdir(nas_path) if not x.startswith("."))


def _mark_failed(db, job_id: int, message: str) -> None:
    job = db.query(GDriveJob).filter(GDriveJob.id == job_id).first()
    if job:
        job.status = "failed"
        job.error_message = message
        db.commit()


async def _run_gdrive_nas_pipeline(job_id: int, folder_ids: list[str], picked_files: list[dict],
                                   refresh_token: Optional[str],
                                   body_fps: int, body_resolution, rain_fog: bool, darkness: bool,
                                   max_images=None, initial_access_token: Optional[str] = None,
                                   initial_expires_in: int = 0, duration_seconds: Optional[int] = None,
                                   image_recovery: bool = False, stabilization: bool = False,
                                   style: Optional[dict] = None):
    """背景任務：用消費者自己的 Drive 授權並發下載 → NAS → Spark /jobs/nas。

    下載清單 = 個別選取的照片（picked_files）+ 各選取資料夾遞迴展開的照片（drive.readonly，含
    子資料夾、Shared Drive、捷徑，依 id 去重）。
    走 Drive API v3 files.get?alt=media（per-user 配額、不限速），並發 DOWNLOAD_CONCURRENCY 路；
    token 到期用 refresh token 自動續期。NAS→Spark 段沿用。
    """
    from database import SessionLocal
    db = SessionLocal()
    nas_folder = f"gdrive_{job_id}"
    nas_path = f"/homes/firmness/{nas_folder}"
    sampled_marker = os.path.join(nas_path, ".sampled")
    token_mgr = google_oauth._TokenManager(refresh_token, initial_access_token, initial_expires_in)
    try:
        import shutil
        job = await run_in_threadpool(lambda: db.query(GDriveJob).filter(GDriveJob.id == job_id).first())
        if not job: return

        # 續傳：保留既有目錄，已下載的檔案在下面逐一比對後跳過。
        # （舊行為是先 rmtree 整個目錄，任何中斷都要從 0 重來——7 萬張／790 GB 的任務
        #   在一次部署面前必然歸零，這正是 job 40 卡住的根因。）
        os.makedirs(nas_path, exist_ok=True)

        # 1. 建下載清單：個別照片 + 各資料夾列出的照片（依 id 去重）
        job.status = "listing"; await run_in_threadpool(db.commit)
        download: list[dict] = []
        seen: set[str] = set()
        for it in picked_files:
            if it.get("id") and it["id"] not in seen:
                # Picker 選的個別照片沒有 thumbnailLink，下載時再現取
                seen.add(it["id"]); download.append({"id": it["id"], "name": it.get("name") or it["id"],
                                                     "thumbnailLink": None})
        try:
            for folder_id in folder_ids:
                for f in await _list_drive_images(token_mgr, folder_id, max_images):
                    if f["id"] not in seen:
                        seen.add(f["id"]); download.append({"id": f["id"], "name": f["name"],
                                                            "thumbnailLink": f.get("thumbnailLink")})
        except Exception as e:
            # 列檔失敗多半是暫時性的（Google 503／網路），已下載的檔案要留著給續傳用
            job.status = "interrupted"; job.error_message = f"無法讀取資料夾：{e}"; await run_in_threadpool(db.commit)
            return
        if not download:
            job.status = "failed"; job.error_message = "選取的項目中沒有找到圖片"; await run_in_threadpool(db.commit)
            await asyncio.to_thread(shutil.rmtree, nas_path, ignore_errors=True); return
        job.total_images = len(download); await run_in_threadpool(db.commit)

        # 2. 並發下載到 NAS（Drive API alt=media）。檔名加序號前綴：保序＋避免同名覆蓋。
        #    續傳：同名且非空的檔案直接跳過，只補齊缺的部分。
        job.status = "downloading"; await run_in_threadpool(db.commit)
        existing = await asyncio.to_thread(_existing_sizes, nas_path)
        sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        progress = {"done": 0}
        progress_lock = asyncio.Lock()

        def _dest_name(idx: int, item: dict) -> str:
            safe = str(item["name"]).replace("/", "_").replace("\\", "_")
            return f"{idx:06d}_{safe}"

        # 已抽樣過的目錄不能再依清單補檔——被抽掉的照片是「刻意刪除」，不是「還沒下載」。
        if os.path.exists(sampled_marker):
            todo = []
            logger.info("gdrive job %s 續傳：已完成下載與抽樣，直接重送 Spark", job_id)
        else:
            todo = [(i, it) for i, it in enumerate(download) if existing.get(_dest_name(i, it), 0) <= 0]
        skipped = len(download) - len(todo)
        progress["done"] = skipped
        job.downloaded_count = skipped; await run_in_threadpool(db.commit)
        if skipped:
            logger.info("gdrive job %s 續傳：已有 %s 張，尚需下載 %s 張", job_id, skipped, len(todo))

        # 縮圖尺寸：只在「縮圖 ≥ 輸出」時啟用。AI 影像修復是生成式增強，輸入像素越多
        # 越好，4K 搭配它時不冒這個險，一律走原檔。
        thumb_size = _thumbnail_size_for(body_resolution)
        _m = re.match(r"\s*(\d+)", body_resolution or "")
        out_width = int(_m.group(1)) if _m else 0
        if thumb_size and image_recovery and out_width >= 3840:
            thumb_size = None
            logger.info("gdrive job %s：4K + AI 影像修復 → 停用縮圖下載，改走原檔", job_id)
        if thumb_size:
            logger.info("gdrive job %s：啟用縮圖下載 =s%s（輸出 %s）", job_id, thumb_size, body_resolution)
        stats = {"thumb": 0, "orig": 0, "bytes": 0}

        limits = httpx.Limits(max_connections=DOWNLOAD_CONCURRENCY * 2,
                              max_keepalive_connections=DOWNLOAD_CONCURRENCY * 2)
        async with httpx.AsyncClient(timeout=120, limits=limits) as session:
            async def fetch_one(idx: int, item: dict):
                await _fetch_and_store(session, token_mgr, sem, item,
                                       os.path.join(nas_path, _dest_name(idx, item)),
                                       thumb_size, out_width, stats)
                async with progress_lock:
                    progress["done"] += 1
                    if progress["done"] % PROGRESS_COMMIT_EVERY == 0:
                        job.downloaded_count = progress["done"]
                        # 同步 commit：持鎖時不可 await。先前用 asyncio.to_thread 讓這裡
                        # 排到共用執行緒池的寫檔佇列後面，進度因此凍結在 6550 不動。
                        db.commit()
            t0 = time.monotonic()
            await asyncio.gather(*[fetch_one(i, it) for i, it in todo])
            elapsed = max(time.monotonic() - t0, 0.001)
            logger.info("gdrive job %s 下載完成：縮圖 %s／原檔 %s，%.1f GB，%.0fs（%.1f MB/s）",
                        job_id, stats["thumb"], stats["orig"], stats["bytes"] / 1e9,
                        elapsed, stats["bytes"] / 1e6 / elapsed)

        saved = await asyncio.to_thread(_count_photos, nas_path)
        job.downloaded_count = saved; await run_in_threadpool(db.commit)
        if saved < 10:
            job.status = "failed"; job.error_message = f"只下載到 {saved} 張"; await run_in_threadpool(db.commit)
            await asyncio.to_thread(shutil.rmtree, nas_path, ignore_errors=True); return

        # 2.5 按天抽取照片。目標張數取兩個來源的較小值：
        #   - 使用者指定的時長（duration_seconds x fps）
        #   - Spark 的硬上限：超過就是 422，白下載一場（job 41 下載完 65541 張才被擋）
        # 抽樣是破壞性的（刪檔），所以做完留下 marker：續傳時下載階段要靠它判斷
        # 「檔案少是因為抽過」而不是「還沒下載完」，否則會把抽掉的照片全部重抓。
        target = duration_seconds * body_fps if (duration_seconds and duration_seconds > 0) else None
        if saved > SPARK_MAX_IMAGES:
            target = min(target, SPARK_MAX_IMAGES) if target else SPARK_MAX_IMAGES
            logger.info("gdrive job %s：%s 張超過 Spark 上限 %s，抽樣至 %s 張",
                        job_id, saved, SPARK_MAX_IMAGES, target)
        if target:
            await asyncio.to_thread(_sample_by_day, nas_path, target)
            await asyncio.to_thread(_write_file, sampled_marker, b"")
            saved = await asyncio.to_thread(_count_photos, nas_path)
            job.downloaded_count = saved; await run_in_threadpool(db.commit)

        # 3. Spark 從 NAS 讀（無大小限制）
        job.status = "submitted"; job.downloaded_at = datetime.utcnow(); await run_in_threadpool(db.commit)
        callback_url = (f"{settings.PUBLIC_BASE_URL}/jobs/gdrive/callback/{job_id}"
                        f"?t={create_gdrive_callback_ticket(job_id)}")
        async with httpx.AsyncClient(timeout=30) as client:
            sr = await client.post(f"{spark_jobs.SPARK_API_URL}/jobs/nas",
                headers={"x-api-key": spark_jobs.SPARK_API_KEY},
                json={"nas_path": nas_folder, "callback_url": callback_url,
                      "fps": body_fps, "resolution": body_resolution,
                      "rain_fog_detection": rain_fog, "darkness_detection": darkness,
                      "image_recovery": image_recovery, "stabilization": stabilization,
                      # 影片風格：只帶有設定的欄位，名稱照 Spark
                      **_style_payload(style or {})})
        if sr.status_code not in (200, 202):
            # 照片一律留在 NAS：重下載可能是數十 GB／數小時，不能因為送件失敗就丟掉。
            # 但狀態要分流——4xx 是請求本身不合法（例如 422 張數超上限），原封重送
            # 只會再失敗一次；把它標成 interrupted 等於請使用者按一個註定無效的按鈕。
            transient = sr.status_code == 429 or sr.status_code >= 500
            job.status = "interrupted" if transient else "failed"
            job.error_message = f"Spark 錯誤（{sr.status_code}）：{sr.text[:200]}"
            await run_in_threadpool(db.commit)
            return
        job.spark_job_id = str(sr.json().get("job_id", ""))
        job.status = "processing"; await run_in_threadpool(db.commit)
    except Exception as e:
        try:
            await run_in_threadpool(_mark_failed, db, job_id, str(e)[:300])
        except Exception: pass
    finally:
        await run_in_threadpool(db.close)


# ── 下載任務的生命週期管理（P0-b：孤兒回收 + 優雅關閉）──────────────────────────

def _launch_gdrive_pipeline(job_id: int, **kwargs) -> None:
    """啟動下載任務並登記到 _RUNNING_GDRIVE_TASKS。

    一定要透過這個函式啟動，不要直接 asyncio.create_task：登記表同時負責持有 Task
    的強引用（否則 event loop 只保留弱引用，任務可能被 GC 掉）與關機時的回收。
    """
    task = asyncio.create_task(_run_gdrive_nas_pipeline(job_id, **kwargs))
    _RUNNING_GDRIVE_TASKS[job_id] = task
    task.add_done_callback(lambda _t, jid=job_id: _RUNNING_GDRIVE_TASKS.pop(jid, None))


def _mark_interrupted(db: Session, job_ids: Optional[list[int]] = None) -> int:
    """把仍由本進程負責的下載階段 job 標成 interrupted（可續傳）。

    job_ids 為 None 代表「這個 DB 裡所有處於下載階段的 job」——啟動時用，因為新進程
    不可能擁有任何舊任務，它們必然是上一個進程留下的孤兒。
    """
    q = db.query(GDriveJob).filter(GDriveJob.status.in_(GDRIVE_OWNED_STATUSES))
    if job_ids is not None:
        if not job_ids:
            return 0
        q = q.filter(GDriveJob.id.in_(job_ids))
    jobs = q.all()
    for job in jobs:
        job.status = "interrupted"
        job.error_message = "服務重啟導致下載中斷，已下載的照片仍保留，可直接續傳"
    if jobs:
        db.commit()
    return len(jobs)


def reap_orphaned_gdrive_jobs() -> int:
    """啟動時呼叫：回收上一個進程留下的孤兒下載任務。

    下載任務是 asyncio.create_task 跑在 uvicorn 進程內、沒有佇列也沒有持久化的，
    進程一被換掉（部署／SIGKILL）就無聲消失，job 會永遠停在 downloading。這裡把它們
    收斂成 interrupted，使用者才看得到並能續傳。
    """
    from database import SessionLocal
    db = SessionLocal()
    try:
        n = _mark_interrupted(db)
        if n:
            logger.warning("回收 %s 個上次未完成的 GDrive 下載任務（標記為 interrupted）", n)
        return n
    except Exception:
        logger.exception("回收孤兒 GDrive 任務失敗")
        return 0
    finally:
        db.close()


async def shutdown_gdrive_jobs() -> None:
    """關機時呼叫：先把進行中的下載標成 interrupted 再讓進程結束。

    Docker SIGTERM 預設有 10 秒寬限，寫一筆 DB 綽綽有餘。這是「正常關機」的快樂路徑；
    SIGKILL 或斷電走不到這裡，由 reap_orphaned_gdrive_jobs() 在下次啟動時兜底。
    """
    job_ids = list(_RUNNING_GDRIVE_TASKS.keys())
    if not job_ids:
        return
    from database import SessionLocal
    db = SessionLocal()
    try:
        n = await asyncio.to_thread(_mark_interrupted, db, job_ids)
        logger.warning("關機：已將 %s 個進行中的 GDrive 下載標記為 interrupted", n)
    except Exception:
        logger.exception("關機標記 GDrive 任務失敗")
    finally:
        db.close()
    for jid in job_ids:
        task = _RUNNING_GDRIVE_TASKS.get(jid)
        if task and not task.done():
            task.cancel()


# ── 影片風格參數（Spark 2026-10-29：固定時段抽樣、去閃爍、疊化）────────────────
# 欄位名與範圍照 Spark POST /jobs/nas。全部選填，沒設的不送 Spark，行為與以前相同。
# 在這裡先驗：Google Drive 任務要先下載數 GB 才送 Spark，等 Spark 回 422 就太晚了。
STYLE_FIELDS = (
    "daily_pick_times", "daily_pick_every_days", "daily_pick_window_min",
    "deflicker_window", "dissolve_hold_sec", "dissolve_fade_sec",
)


def _style_payload(src: dict) -> dict:
    """從 job_params／請求挑出有設定的風格欄位（None 不送）。"""
    return {k: src[k] for k in STYLE_FIELDS if src.get(k) is not None}
