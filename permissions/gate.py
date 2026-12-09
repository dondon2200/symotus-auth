"""子專案 3 的判斷入口（規格 §3）。

    with perm_gate(db, user, "settings", camera_id, path="PUT /cameras/{id}/timesnap") as g:
        if g.legacy:
            ...舊檢查...

- legacy／shadow：區塊照舊跑舊檢查；shadow 另外比對新規則（等於 shadow_gate）。
- new：進區塊前跑新規則，拒絕就丟 HTTP 錯誤；g.legacy 為 False，舊檢查跳過。
"""
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

import permissions.settings as perm_settings
from permissions.decide import decide, raise_for
from permissions.shadow import shadow_gate


@dataclass(frozen=True)
class GateCtx:
    legacy: bool


_LEGACY = GateCtx(legacy=True)
_NEW = GateCtx(legacy=False)


@contextmanager
def perm_gate(db, user, action: str, camera_id: Optional[int] = None, *,
              path: str = "", target_org_id: Optional[int] = None):
    if perm_settings.get_engine_mode() == "new":
        d = decide(db, user, action, camera_id, target_org_id)
        if not d.allowed:
            raise_for(d, camera_id)
        yield _NEW
        return
    with shadow_gate(user, action, camera_id, path=path, target_org_id=target_org_id):
        yield _LEGACY
