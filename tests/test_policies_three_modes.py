"""分享等級對照表（policies.py）：與判斷規則一致、seed 的一次性 remap。"""
from policies import invalidate_cache


def test_display_table_matches_engine_levels():
    """前端拿 GET /policies 決定要不要藏按鈕，這張表要和真正放行的規則（LEVEL_ACTIONS）一致。
    刪除相機、換裝置、分享、通知在組織制另有規則，不在這裡比。"""
    from permissions.actions import feature_to_action
    from permissions.catalog import LEVEL_ACTIONS, LEVEL_ORDER
    for key, min_level, _ in FEATURE_DEFAULTS:
        if key in ("camera.delete", "device.replace", "camera.share", "notify.subscribe", "camera.unbind"):
            continue
        action = feature_to_action(key)
        for level, rank in LEVEL_ORDER.items():
            assert (action in LEVEL_ACTIONS[level]) == (rank >= LEVEL_ORDER[min_level]), (key, level)


# ── seed_policies 一次性 remap（I3）────────────────────────────────
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import FeaturePolicy
from policies import seed_policies, FEATURE_DEFAULTS


def _sqlite_db():
    engine = create_engine("sqlite://")
    FeaturePolicy.__table__.create(engine)
    return sessionmaker(bind=engine)()


def test_seed_remap_runs_once_only():
    """已部署過三模式（photos.download 已在表中）＝非首次啟動：
    管理端事後把 camera.delete 鎖回 owner_only（恰為 remap 的舊預設），
    重啟 seed 不得把它還原成 full。"""
    db = _sqlite_db()
    for key, level, desc in FEATURE_DEFAULTS:
        db.add(FeaturePolicy(feature_key=key, min_level=level, description=desc, enabled=True))
    db.commit()
    db.query(FeaturePolicy).filter_by(feature_key="camera.delete").one().min_level = "owner_only"
    db.commit()
    seed_policies(db)
    assert db.query(FeaturePolicy).filter_by(feature_key="camera.delete").one().min_level == "owner_only"
    invalidate_cache()
    db.close()


def test_seed_remap_fires_on_first_migration():
    """舊版資料庫（無 photos.download，各列仍為舊預設）＝首次啟動：remap 生效。"""
    db = _sqlite_db()
    legacy = {"stream.view": "stream_only", "photos.view": "photos_stream",
              "notify.subscribe": "stream_only", "camera.delete": "owner_only",
              "device.replace": "owner_only"}
    for key, level in legacy.items():
        db.add(FeaturePolicy(feature_key=key, min_level=level, description="", enabled=True))
    db.commit()
    seed_policies(db)
    got = {p.feature_key: p.min_level for p in db.query(FeaturePolicy).all()}
    assert got["stream.view"] == "photos_stream"
    assert got["photos.view"] == "stream_only"
    assert got["notify.subscribe"] == "photos_stream"
    assert got["camera.delete"] == "full"
    assert got["device.replace"] == "full"
    assert "photos.download" in got  # 缺列已補齊
    invalidate_cache()
    db.close()
