---
name: auth-feature-policy
description: 權限動作與寫入路徑的對應：動作目錄、預設職務、授權等級、feature_for_write 路徑映射、功能鍵相容層、前端對應。新增權限動作、調整某動作需要的等級、或新增相機寫入路徑時使用。
---

# 權限動作與路徑對應

> 2026-12-28 起只有組織制規則。舊的「功能政策矩陣」（`feature_policies` 的管理 API、`level_allows`）與「角色政策」（`role_policies` 表）已退場。

## 判斷流程
`permissions/engine.py` 的 `can(db, user, action, camera_id)`：這個人的組織跟這台相機的關係（平台、負責的二房東、客戶、訪客）→ 職務有沒有這個動作 → 客戶與訪客再受授權等級限制 → 計費鎖機。端點只呼叫 `require_perm`。

- 動作與預設職務：`permissions/catalog.py`（`CAMERA_ACTIONS`、`ORG_ACTIONS`、`JOB_ROLES`）。每個組織的職務是從範本複製出來的一份，改範本不會改到既有組織。

## 新增一條相機寫入路徑
`policies.py` 的 `feature_for_write(path)` 把路徑對到功能鍵，`permissions/actions.py` 再對到動作。沒列到的路徑會落到 `camera.settings`（動作 `settings`）；需要別的動作就在這兩處加，並在 `tests/test_feature_keys_wiring.py` 加一題。

## 新增一個動作
1. `permissions/catalog.py` 加進目錄與預設職務，`tests/test_perm_catalog.py` 的 `SPEC_TABLE` 一起改。
2. 既有組織的職務要不要有這個動作：寫 migration 補（見 `auth-migration`）。
3. 前端 `src/lib/orgRoles.ts` 加標籤與分組，畫面用 `useCameraPermissions` 判斷。

## 功能鍵相容層
`account.create`、`project.delete` 這類鍵仍有端點與前端在用，入口是 `role_policies.py` 的 `role_allows`／`require_feature`，實際判斷在 `permissions/role_keys.py`。新程式直接用動作，不要再加鍵。
