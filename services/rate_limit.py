"""記憶體限流（單一 auth 容器），擋登入／註冊／換碼爆破。

用戶端 IP 的判定：X-Forwarded-For 每經過一層代理就在**右邊**附加一筆，左邊的內容是用戶端
自己可以隨便填的。舊寫法取第一段，換一個假 IP 就等於拿到新的額度。
這裡從右往左走，跳過我們自己的代理（私有網段：Docker 網路、同機 nginx），第一個公開 IP 就是
最外層代理親眼看到的連線來源。全部都是私有位址時（內網、本機）用最左邊那個。
"""
import ipaddress
import time
from typing import Optional

from fastapi import HTTPException, Request

_rl_buckets: dict = {}   # "bucket:ip" -> [count, reset_at]
_MAX_BUCKETS = 10_000    # 超過就清掉過期的，避免大量不同 IP 讓記憶體只增不減


def _parse_ip(raw: str) -> Optional[ipaddress._BaseAddress]:
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    peer_ip = _parse_ip(peer)
    # 直接連進來的是公開 IP：前面沒有我們的代理，標頭不可信
    if peer_ip is not None and peer_ip.is_global:
        return str(peer_ip)
    leftmost = None
    for part in reversed((request.headers.get("x-forwarded-for") or "").split(",")):
        ip = _parse_ip(part)
        if ip is None:
            break            # 不是 IP：再往左都不是可信代理寫的
        if ip.is_global:
            return str(ip)
        leftmost = str(ip)
    return leftmost or peer or "unknown"


def rate_limit(request: Request, bucket: str, max_req: int, window: int = 60) -> None:
    now = time.time()
    if len(_rl_buckets) >= _MAX_BUCKETS:
        for k in [k for k, v in list(_rl_buckets.items()) if now > v[1]]:
            _rl_buckets.pop(k, None)
    key = f"{bucket}:{client_ip(request)}"
    entry = _rl_buckets.get(key)
    if not entry or now > entry[1]:
        _rl_buckets[key] = [1, now + window]
        return
    if entry[0] >= max_req:
        raise HTTPException(429, "請求過於頻繁，請稍後再試")
    entry[0] += 1
