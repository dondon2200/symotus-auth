"""舊的功能鍵與 proxy 路徑 → 組織制的動作代號（影子比對用）。"""
from policies import feature_for_write

_FEATURE_TO_ACTION = {
    "camera.rename": "settings",
    "camera.settings": "settings",
    "camera.control": "control",
    "device.replace": "device",
    "timelapse.create": "timelapse",
    "photos.view": "view",
    "photos.download": "download",
    "stream.view": "stream",
}


def feature_to_action(feature: str) -> str:
    return _FEATURE_TO_ACTION[feature]


def action_for_proxy(method: str, path: str) -> str:
    """通用 proxy 的請求對應到哪個動作。讀取一律 view，例外兩條：
    縮時任務清單（含下載連結）算 download；即時影像通行證（live-ticket）算 stream。"""
    if method in ("GET", "HEAD"):
        first = (path or "").split("/")[0].lower()
        if first == "live-ticket":
            return "stream"
        return "download" if first.startswith("timelapse-jobs") else "view"
    return feature_to_action(feature_for_write(path))
