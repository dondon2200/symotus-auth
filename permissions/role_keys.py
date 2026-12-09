"""角色政策功能鍵 → 新規則（規格 §7.3，S7）。new 模式下 role_policies.role_allows 改查這裡。

清理階段刪掉 role_policies 表後，判斷只剩這張對應表。"""
from permissions.engine import can, can_org, check_user_and_org, member_actions, visible_camera_ids

ROLE_KEYS = (
    "camera.create", "project.create", "project.delete", "camera.delete.own", "camera.share.own",
    "account.invite", "account.invite_reseller", "account.create", "account.grant_access",
    "invitation.revoke_any", "jobs.view_all", "support.grant",
)
# 舊功能鍵 → 職務權限動作
_ACTION_KEYS = {
    "camera.delete.own": "device", "camera.share.own": "link", "account.grant_access": "grant",
    "account.invite": "members", "account.create": "members", "support.grant": "members",
}
_ADMIN_ONLY = {"account.invite_reseller", "invitation.revoke_any"}


def role_key_allows(db, key: str, user) -> bool:
    # 帳號旗標不依賴組織，先看
    if key == "jobs.view_all" and bool(getattr(user, "jobs_view_all", False)):
        return True
    org, problem = check_user_and_org(db, user)
    if problem or org is None:
        return False
    is_platform = org.tier == "admin"
    if key == "camera.create":
        return can_org(db, user, "pair").allowed
    if key in _ACTION_KEYS:
        return _ACTION_KEYS[key] in (member_actions(db, user, org) or frozenset())
    if key in _ADMIN_ONLY:
        return is_platform
    if key == "jobs.view_all":
        return is_platform
    if key in ("project.create", "project.delete"):
        if is_platform:
            return True
        ids = visible_camera_ids(db, user) or set()
        return any(can(db, user, "settings", c).allowed for c in ids)
    return False
