"""從舊資料同步到組織制的表（規格 §5）。"""
import pytest

from models import (CameraGrant, CameraInvitation, CameraOwnership, GuestGrant, Organization,
                    ResellerCustomer, User)
from permissions.sync import reconcile
from permissions.writes import set_member
from tests.perm_helpers import make_factory, add_user, add_access


@pytest.fixture()
def s():
    session = make_factory()()
    yield session
    session.close()


@pytest.fixture()
def world(s):
    """各種現況：admin、兩家 reseller、旗下 end_user、只靠連結的訪客、full 連結訪客。"""
    admin = add_user(s, 1, "symotus_admin", username="admin")
    r1 = add_user(s, 2, "reseller", username="jia", full_name="甲代理")
    r2 = add_user(s, 3, "reseller", username="yi")
    eu = add_user(s, 4, "end_user", username="builder", reseller_id=r1.id)
    guest = add_user(s, 5, "end_user", username="guest")
    vip = add_user(s, 6, "end_user", username="vip")
    add_access(s, 10, r1, r1.id, "full")                       # 甲配對 10
    add_access(s, 11, r2, r2.id, "full")                       # 乙配對 11
    add_access(s, 10, eu, r1.id, "photos_stream")              # 甲直接授權 10 給營造廠
    add_access(s, 12, eu, admin.id, "full")                    # admin 直營 12 授權給營造廠
    add_access(s, 10, guest, r1.id, "stream_only", invitation_id=501)  # 連結訪客
    add_access(s, 11, vip, r2.id, "full", invitation_id=502)  # full 連結訪客 → 降級
    return dict(admin=admin, r1=r1, r2=r2, eu=eu, guest=guest, vip=vip)


def test_users_become_org_members(s, world):
    reconcile(s)
    u = {x.username: x for x in s.query(User).all()}
    assert s.get(Organization, u["admin"].org_id).tier == "admin" and u["admin"].job_role == "admin.sysadmin"
    jia_org = s.get(Organization, u["jia"].org_id)
    assert (jia_org.tier, jia_org.name, u["jia"].job_role) == ("reseller", "甲代理", "reseller.manager")
    assert s.get(Organization, u["builder"].org_id).tier == "end_user"
    assert u["builder"].job_role == "end_user.manager"
    assert u["guest"].org_id is None and u["guest"].job_role is None
    assert u["vip"].org_id is None


def test_ownership_and_grants(s, world):
    reconcile(s)
    jia_org, yi_org = world["r1"].org_id, world["r2"].org_id
    assert s.get(CameraOwnership, 10).reseller_org_id == jia_org
    assert s.get(CameraOwnership, 11).reseller_org_id == yi_org
    assert s.get(CameraOwnership, 12).reseller_org_id is None       # 直營
    grants = {(g.camera_id, g.level) for g in s.query(CameraGrant).filter(CameraGrant.revoked_at.is_(None))}
    assert grants == {(10, "photos_stream"), (12, "full")}
    assert s.query(ResellerCustomer).filter_by(reseller_org_id=jia_org,
                                               end_user_org_id=world["eu"].org_id).count() == 1


def test_link_grants_become_guest_grants_capped(s, world):
    reconcile(s)
    guests = {(g.user_id, g.camera_id): (g.level, g.invitation_id) for g in s.query(GuestGrant)}
    assert guests[(world["guest"].id, 10)] == ("stream_only", 501)
    assert guests[(world["vip"].id, 11)] == ("photos_stream", 502)


def test_idempotent(s, world):
    reconcile(s)
    snapshot = lambda: (s.query(Organization).count(), s.query(CameraGrant).count(),
                        s.query(GuestGrant).count(), s.query(ResellerCustomer).count())
    first = snapshot()
    r = reconcile(s)
    assert snapshot() == first
    assert (r.orgs_created, r.grants_added, r.guests_added, r.grants_revoked) == (0, 0, 0, 0)
    assert (r.grants_updated, r.guests_updated, r.ownership_changed, r.members_set,
            r.invitations_tagged, r.customers_added) == (0, 0, 0, 0, 0, 0)


def test_dry_run_writes_nothing(s, world):
    r = reconcile(s, dry_run=True)
    assert r.orgs_created == 4
    assert s.query(Organization).count() == 0
    assert all(u.org_id is None for u in s.query(User).all())


def test_legacy_removal_revokes_new_grant(s, world):
    reconcile(s)
    from models import CameraAccess
    s.query(CameraAccess).filter_by(user_id=world["eu"].id, camera_id=12).delete(); s.commit()
    r = reconcile(s)
    assert r.grants_revoked == 1
    g = s.query(CameraGrant).filter_by(camera_id=12).one()
    assert g.revoked_at is not None and g.revoke_reason == "legacy_removed"


def test_new_user_after_first_sync_gets_org(s, world):
    reconcile(s)
    late = add_user(s, 20, "reseller", username="late")
    add_access(s, 30, late, late.id, "full")
    reconcile(s)
    s.refresh(late)
    assert late.org_id is not None and s.get(CameraOwnership, 30).reseller_org_id == late.org_id


def test_conflicts_are_reported_not_applied(s, world):
    add_access(s, 10, world["r2"], world["r2"].id, "full")      # 乙也宣稱擁有 10 → multiple_owners
    eu2 = add_user(s, 7, "end_user", username="owner2", reseller_id=world["r2"].id)
    add_access(s, 11, eu2, world["eu"].id, "full")              # end_user 直接再授權 → end_user_reshare
    add_access(s, 12, world["r2"], world["admin"].id, "full")   # reseller 持有別人的相機
    r = reconcile(s)
    kinds = {c.kind for c in r.conflicts}
    assert {"multiple_owners", "end_user_reshare", "reseller_holds_foreign_camera"} <= kinds
    assert s.get(CameraOwnership, 10) is None                   # 衝突的相機不寫歸屬


def test_granter_not_owner_conflict(s, world):
    add_access(s, 11, world["eu"], world["r1"].id, "full")      # 甲授權乙的相機
    r = reconcile(s)
    assert any(c.kind == "granter_not_owner" and c.camera_id == 11 for c in r.conflicts)


def test_unknown_owner_conflict(s, world):
    add_access(s, 40, world["eu"], world["r2"].id, "full")      # 乙授權 40，但乙沒有 40 的自我授權
    r = reconcile(s)
    assert any(c.kind == "unknown_owner" and c.camera_id == 40 for c in r.conflicts)


def test_override_resolves_conflict_and_is_manual(s, world):
    add_access(s, 10, world["r2"], world["r2"].id, "full")
    r = reconcile(s, overrides={10: "jia"})
    assert not any(c.kind == "multiple_owners" for c in r.conflicts)
    own = s.get(CameraOwnership, 10)
    assert own.reseller_org_id == world["r1"].org_id and own.source == "manual"
    r2 = reconcile(s)                                           # 之後的同步不覆寫
    assert s.get(CameraOwnership, 10).source == "manual"
    assert not any(c.kind == "multiple_owners" for c in r2.conflicts)


def test_override_unknown_user_reported(s, world):
    r = reconcile(s, overrides={10: "nobody"})
    assert any(c.kind == "override_unknown_user" for c in r.conflicts)


def test_owner_reseller_holding_admin_grant_is_not_conflict(s, world):
    """人工指定為負責代理商後，該 reseller 手上 admin 授予的舊列已由歸屬涵蓋，不該再報衝突。"""
    add_access(s, 12, world["r2"], world["admin"].id, "full")
    r = reconcile(s, overrides={12: "yi"})
    assert s.get(CameraOwnership, 12).reseller_org_id == world["r2"].org_id
    assert not any(c.kind == "reseller_holds_foreign_camera" and c.camera_id == 12 for c in r.conflicts)


def test_invitations_tagged_with_org(s, world):
    s.add(CameraInvitation(token="t1", inviter_id=world["r1"].id, camera_id=10,
                           permission_level="stream_only"))
    s.commit()
    reconcile(s)
    assert s.query(CameraInvitation).filter_by(token="t1").one().org_id == world["r1"].org_id


def test_role_org_mismatch_reported_and_skipped(s, world):
    reconcile(s)
    world["eu"].role = "reseller"                               # 只改角色、org 還是 end_user 組織
    s.commit()
    r = reconcile(s)                                            # 不可拋例外
    assert any(c.kind == "role_org_mismatch" and c.user_id == world["eu"].id for c in r.conflicts)
    assert s.get(CameraOwnership, 10).reseller_org_id == world["r1"].org_id
    # 凍結：不符帳號的授權不被撤銷
    for cam in (10, 12):
        g = s.query(CameraGrant).filter_by(camera_id=cam, org_id=world["eu"].org_id).one()
        assert g.revoked_at is None
    assert (r.grants_revoked, r.guests_revoked) == (0, 0)
    guests = {(g.user_id, g.camera_id): g.level for g in s.query(GuestGrant).filter(GuestGrant.revoked_at.is_(None))}
    assert guests == {(world["guest"].id, 10): "stream_only", (world["vip"].id, 11): "photos_stream"}


def test_mismatched_reseller_cameras_frozen(s, world):
    reconcile(s)
    yi_org = world["r2"].org_id
    world["r2"].role = "end_user"                               # org 仍是 reseller 組織
    s.commit()
    r = reconcile(s)
    assert any(c.kind == "role_org_mismatch" and c.user_id == world["r2"].id for c in r.conflicts)
    assert s.get(CameraOwnership, 11).reseller_org_id == yi_org
    g = s.query(GuestGrant).filter_by(camera_id=11, user_id=world["vip"].id).one()
    assert g.revoked_at is None
    assert r.guests_revoked == 0


def test_override_to_mismatched_user_does_not_crash(s, world):
    reconcile(s)
    world["eu"].role = "reseller"
    s.commit()
    r = reconcile(s, overrides={11: "builder"})
    assert any(c.kind == "override_unknown_user" and c.camera_id == 11 for c in r.conflicts)
    own = s.get(CameraOwnership, 11)
    assert own.reseller_org_id == world["r2"].org_id and own.source != "manual"


def test_end_user_self_paired_camera_kept_visible(s, world):
    eu3 = add_user(s, 8, "end_user", username="selfpair")
    add_access(s, 50, eu3, eu3.id, "full")
    r = reconcile(s)
    s.refresh(eu3)
    assert eu3.org_id is not None
    assert any(c.kind == "end_user_self_grant" for c in r.conflicts)
    assert s.get(CameraOwnership, 50).reseller_org_id is None
    admin_org = s.query(Organization).filter_by(tier="admin").one()
    g = s.query(CameraGrant).filter_by(camera_id=50, org_id=eu3.org_id).filter(CameraGrant.revoked_at.is_(None)).one()
    assert g.level == "full" and g.granted_by_org_id == admin_org.id


def test_mismatched_self_paired_end_user_grant_frozen(s, world):
    eu3 = add_user(s, 8, "end_user", username="selfpair")
    add_access(s, 50, eu3, eu3.id, "full")
    reconcile(s)
    s.refresh(eu3)
    eu3.role = "reseller"                                       # org 仍是 end_user 組織
    s.commit()
    r = reconcile(s)
    assert any(c.kind == "role_org_mismatch" and c.user_id == eu3.id for c in r.conflicts)
    g = s.query(CameraGrant).filter_by(camera_id=50, org_id=eu3.org_id).one()
    assert g.revoked_at is None


def test_reseller_id_creates_customer_link(s, world):
    eu4 = add_user(s, 9, "end_user", username="viaid", reseller_id=world["r2"].id)
    reconcile(s)
    s.refresh(eu4)
    assert s.query(ResellerCustomer).filter_by(reseller_org_id=world["r2"].org_id,
                                               end_user_org_id=eu4.org_id).count() == 1


def test_unknown_level_reported_not_crash(s, world):
    add_access(s, 13, world["eu"], world["admin"].id, "admin")
    r = reconcile(s)
    assert any(c.kind == "unknown_level" and c.camera_id == 13 for c in r.conflicts)


def test_mismatched_granter_camera_ownership_frozen(s, world):
    add_access(s, 40, world["eu"], world["r2"].id, "full")      # 乙授權 40，但乙沒有 40 的自我授權
    r = reconcile(s)
    assert any(c.kind == "unknown_owner" and c.camera_id == 40 for c in r.conflicts)
    assert s.get(CameraOwnership, 40) is None
    world["r2"].role = "end_user"
    s.commit()
    r = reconcile(s)
    assert s.get(CameraOwnership, 40) is None
    assert r.ownership_changed == 0


def test_frozen_grant_not_updated(s, world):
    reconcile(s)
    eu2 = add_user(s, 30, "end_user", username="eu2")
    set_member(s, eu2, s.get(Organization, world["eu"].org_id), "end_user.viewer")
    add_access(s, 10, eu2, world["admin"].id, "stream_only")
    s.commit()
    reconcile(s)
    world["r1"].role = "end_user"                               # org 仍是 reseller 組織
    s.commit()
    r = reconcile(s)
    g = s.query(CameraGrant).filter_by(camera_id=10, org_id=world["eu"].org_id).filter(
        CameraGrant.revoked_at.is_(None)).one()
    assert g.level == "photos_stream" and g.granted_by_org_id == world["r1"].org_id
    assert r.grants_updated == 0


def test_sync_skipped_when_lock_held(s, monkeypatch):
    import permissions.sync as sync_mod
    monkeypatch.setattr(sync_mod, "_try_sync_lock", lambda db: False)
    report = reconcile(s)
    assert [c.kind for c in report.conflicts] == ["sync_in_progress"]
    assert s.query(Organization).count() == 0


def test_sync_leaves_manual_grants_alone():
    from models import CameraGrant
    from permissions.sync import reconcile
    from permissions.writes import create_org, get_or_create_admin_org, grant_camera, revoke_grant
    s = make_factory()()
    admin_org = get_or_create_admin_org(s)
    eu = create_org(s, "客戶", "end_user"); s.commit()
    g = grant_camera(s, 77, eu.id, admin_org.id, "full", source="manual"); s.commit()
    reconcile(s, dry_run=False)
    assert s.get(CameraGrant, g.id).revoked_at is None  # 舊表沒有對應列也不撤銷
    revoke_grant(s, g, "manual_revoke"); s.commit()
    u = add_user(s, 50, "end_user"); u.org_id = eu.id; u.job_role = "end_user.manager"; s.commit()
    admin = add_user(s, 51, "symotus_admin")
    add_access(s, 77, u, admin.id, level="full")
    reconcile(s, dry_run=False)
    active = s.query(CameraGrant).filter_by(camera_id=77, org_id=eu.id, revoked_at=None).all()
    assert active == []  # 手動撤銷過的組合，同步不再補回
