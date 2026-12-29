# AniShelf 路線圖

只列已確認的 PR 階段與驗收狀態。協作規則見 [AGENTS.md](../AGENTS.md)；
未排期構想與歷史備忘保留在 [future-work.md](future-work.md)。
一個階段以一個可獨立驗收的 PR 為原則；路線圖不是執行授權。
合併與必要的 Render 部署依 `AGENTS.md` 預設由 Codex 負責，本表僅指派實作者與獨立審查員。

## 已核准的接續工作

下列順序與分工依 2026-12-28 系統審查報告（基線 `f7cf9df`，P1-3 已由 PR #80 上線故不重排）確認排入；**各階段仍須待使用者發出開工指令才可執行**。標註 `CI/CD`、`schema`、`env` 或正式資料邊界者，不適用常設發布授權，合併或套用前須另行取得明確核准。

| 階段／來源 | 基準分支／目標 | 驗收標準與依賴 | 實作者／審查員 | 風險 | 狀態 | PR／驗收證據 |
| --- | --- | --- | --- | --- | --- | --- |
| **PR-1**（P1-4） | `cloud/deployment`：CI 加入真實 MySQL 8 整合測試並修復過時的 `test_collection_mysql.py` | `.github/workflows/ci.yml` 啟用 MySQL 8 service（`STRICT_TRANS_TABLES,ONLY_FULL_GROUP_BY`）並跑通 3 支 `*_mysql.py` 與 `ensure_schema()` 冪等測試；無前置依賴 | Antigravity／本機 Codex | ⚠️ `CI/CD` 設定變更（不需部署 Render） | 待開工 | — |
| **PR-2**（P1-1＋P1-2 前半） | `cloud/deployment`：隔離未驗證／訪客／已登入限流表與資源預算、`/api/auth/config` 移出嚴格 `auth` 桶 | HTTP 對抗整合測試驗證：假 `anishelf_session` 滿容不影響合法／白名單／簽章訪客；`/api/auth/config` 不鎖死 `/auth/google`；訪客輪換不餓死已登入與白名單讀取；建議接於 PR-1 後，不依賴 V-1 | 本機 Codex／Antigravity | 網站行為異動（需部署 Render 並唯讀實測） | 待開工 | — |
| **PR-3**（P2-1＋P2-3） | `cloud/deployment`：日更分級補查告警、Discord 例外保底 JSON 摘要、青文 `paused` Step Summary；`test-email` 每日／全站上限與獨立 `concurrency.group` | `test_scheduled.py` 驗分級拋錯必告警＋exit 1、Discord 拋錯仍印 JSON 摘要；`test_notifications.py`／`test_automation.py` 驗測試信上限 429 與獨立併發組；青文是否另發提醒依 V-3 決定 | Antigravity／本機 Codex | ⚠️ `CI/CD`（`scheduled-update.yml`）＋網站端需部署 Render | 待開工 | — |
| **PR-4**（P2-2＋P3-2） | `cloud/deployment`：`ANISHELF_ADMIN_EMAILS` 可撤銷 DB `admin` 角色；`/api/health` 與 SMTP／`crawl_jobs` 日誌去敏 | `test_auth.py` 驗移除後既有 session 與重登皆降回一般權限；`/api/health` 不揭露 DB 版本與名稱、SMTP 例外不印收件者 Email；**部署前必先完成 V-2** | 本機 Codex／Antigravity | 權限變更（部署前須 V-2 防誤降權；需部署 Render） | 待開工 | — |
| **PR-5**（P2-4＋P2-5） | `cloud/deployment`：`release_checked_at` 寫入 `catalog_changes`；`reindex` 同交易連動更新；`ratings --sync`／`--preflight` 採選項 A（明確提示僅供本機版 `main` 使用、不炸 `ImportError`） | 單元與 MySQL 整合測試驗 `release_checked_at` 寫入變更流、`reindex` 同步更新 `source_hash` 與 `followed_series`、雲端版防呆提示且不動 `main` 本機同步流程；建議接於 PR-1 後 | Antigravity／本機 Codex | 中低（維持 sync hash v1 相容；視變更決定部署） | 待開工 | — |
| **條件 PR-6**（P1-2 後半） | `cloud/deployment`：Render 可信代理來源 IP 解析 | **依 V-1 實測結果決定是否開工**；若開工，須驗證偽造左側 `X-Forwarded-For` 無法繞過限流且不同真實來源不互鎖 | 本機 Codex／Antigravity | ⚠️ 若新增代理層數 `env` 屬環境變更；防 IP 偽造 | 待查證 | — |
| **條件 PR-7**（P2-6） | `cloud/deployment`：尖端 `sale_page_id` → `book_number` 別名升級、未綁商品頁補綁與 `recent_recheck` 吞吐調整 | **依 V-3／V-4 數據決定是否開工與範圍**；若開工，須補齊尖端原地升級不重複與溢出入列測試，不動私人資料 | Antigravity／本機 Codex | 中（來源識別與補查邏輯） | 待查證 | — |
| **PR-8**（P3-3＋P3-1） | `cloud/deployment`：安全標頭（HSTS／`Secure`）、CSP 破圖監聽、清理 `_legacy_do_*` 與 UTC 統一；長鴻不再更新、不修爬蟲，僅移除 `app/schema.sql:352-354` 強制重設 `enabled=TRUE`（可視需要拆兩支 PR） | 確認本機 HTTP 不受 HSTS／`Secure` 阻擋、無 CSP 違規、`_legacy_do_*` 零引用；MySQL 測試驗重跑 `ensure_schema()` 不覆寫既有 `enabled=FALSE` | Antigravity／本機 Codex | ⚠️ 動 `app/schema.sql` 屬 schema／初始化變更，需明確授權 | 待開工 | — |

狀態可標為「待查證／待開工／實作中／審查中／待裁決／已合併／已部署並實測」。
只有該階段要求部署時才標記部署狀態；沒有驗證的事項不可記為完成。

## 前置唯讀查證（不預設修改）

下列項目僅作唯讀查證，依實測證據決定後續是否修改或如何實作；不得修改正式資料或環境設定，存取正式 Render／TiDB 前須另獲明確授權。

| 編號 | 對應項目 | 查證範圍與重點 | 執行／審查 | 狀態 | 紀錄位置 |
| --- | --- | --- | --- | --- | --- |
| **V-1** | 條件 PR-6（P1-2 後半） | 查核 Render 實際轉發標頭（`X-Forwarded-For` 層數、`True-Client-IP` 等）與 `/api/resource-guards` 拒絕計數 | 本機 Codex／Antigravity | 待查證 | — |
| **V-2** | PR-4 前置（P2-2） | 核對正式 TiDB `users.role='admin'` 清單是否與現行 Render `ANISHELF_ADMIN_EMAILS` 一致，防止上線誤降權 | 本機 Codex／Antigravity | 待查證 | — |
| **V-3** | PR-3（P2-1／P2-3）、條件 PR-7 | 檢視近 14–30 天 GitHub Actions 日更日誌：`chingwin_cloud.status == "paused"` 須看時間軸與近期趨勢（因青文近期 Cloudflare 狀態反覆，避免誤判為現行故障）；另查 `rating_refresh` 錯誤、`recent_recheck` 積壓與 `ANISHELF_EMAIL_TEST_MODE` | 本機 Codex／Antigravity | 待查證 | — |
| **V-4** | P1-3 歷史清理、條件 PR-7 | 正式 TiDB 純聚合唯讀統計（不讀私人資料）：東立歷史重複列數、尖端未綁定商品頁與重複鍵比例，並一併統計各社現行書目總數供 V-5 參考 | 本機 Codex／Antigravity | 待查證 | — |
| **V-5** | 獨立支線（舊書覆蓋率） | 針對東立、尖端、青文、台灣東販（並抽查角川，長鴻略過）唯讀盤點官網舊書結構：區分一年期截斷／未跑完回填 vs 整系列多集疊在同一頁，評估後續獨立回填強化方案 | 待使用者指派 | 待查證 | — |

## 已完成的基線

| PR | 範圍 | 已驗證的里程碑 |
| --- | --- | --- |
| [#80](https://github.com/leo-0815/leo-s_ani_shelf/pull/80) | 東立預定表與商品版本防誤併、保留同步別名相容性 | 已合併（`b03e70a`）、Render 已部署、正式站唯讀抽測通過；未批次清理歷史重複書目 |
| [#81](https://github.com/leo-0815/leo-s_ani_shelf/pull/81) | 共用互審與交接規則 | 已合併（`97bde10`）；純文件，不需部署 |
| [#82](https://github.com/leo-0815/leo-s_ani_shelf/pull/82) | 路線圖與階段完成必填交接規範 | 已合併（`f0cdd65`）；純文件，不需部署 |
| [#83](https://github.com/leo-0815/leo-s_ani_shelf/pull/83) | 互審通過後的常設發布授權與兩輪分歧裁決 | 已合併（`22646f6`）；純文件，不需部署 |
