"""require_perm：允許就返回，不允許就丟對應的 HTTP 錯誤。"""
import pytest
from fastapi import HTTPException

from permissions.gate import require_perm
from permissions.writes import create_org, set_member, set_ownership
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def env():
    s = make_factory()()
    org = create_org(s, "甲代理", "reseller"); set_ownership(s, CAM, org.id)
    owner = add_user(s, 1, "reseller"); set_member(s, owner, org, "reseller.manager")
    sales = add_user(s, 3, "reseller"); set_member(s, sales, org, "reseller.sales")
    stranger = add_user(s, 2, "reseller"); s.commit()
    yield dict(s=s, owner=owner, sales=sales, stranger=stranger)
    s.close()


def test_allowed_returns(env):
    assert require_perm(env["s"], env["owner"], "settings", CAM) is None


def test_stranger_gets_404(env):
    """看不到的相機回 404，不透露它存在。"""
    with pytest.raises(HTTPException) as e:
        require_perm(env["s"], env["stranger"], "view", CAM)
    assert e.value.status_code == 404


def test_visible_but_job_role_denies_gets_403(env):
    require_perm(env["s"], env["sales"], "view", CAM)
    with pytest.raises(HTTPException) as e:
        require_perm(env["s"], env["sales"], "device", CAM)
    assert e.value.status_code == 403
