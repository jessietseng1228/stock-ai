# 股票 AI 助理 v21.4.2

本版改善台股行情取數及隔夜市場風險觀測。開發基準為 main 的 v21.3.1。需求與驗收條件見 [Issue #8](https://github.com/jessietseng1228/stock-ai/issues/8)，取數規則、實測數據與 Render 驗證步驟見 [SDS 變更補充](docs/SDS-v21.4.1.md)。

v21.4.2 追加雙市場獨立取數、候選備援與正式掃描紀錄。請參閱 [v21.4.2 SDS](docs/SDS-v21.4.2.md) 的測試與回復順序。

## 行情與 Top5

- 台股日行情依序使用 yfinance 0.2.66、Yahoo Chart、TWSE／TPEx 官方月歷史。自選清單、個股分析和今日早報的 LINE 文字與 Flex 皆顯示行情交易日和來源。
- 台北時間 13:30 前及休市日使用最近已完成的台股收盤。當日收盤後，來源仍停在前一交易日會標為資料延遲。只有日期及 OHLCV 通過檢查的歷史才可進入 AI 分析與 Top5。
- /scan_top5 提供唯讀預覽。/scan_top5_cron 的正式掃描以既有候選池執行同一套補抓流程。回應的 status 為 insufficient_data 時，既有 Top5 與 AI 歷史快照留存。完整掃描零入選時仍寫入既有完成標記。
- /overnight_risk_status 提供 TAIFEX TX、FRED 與美股備援的交易日、數值、來源和錯誤資訊。

## 隔離環境建置

**初始化 SQL 僅供全新、空白的隔離 Supabase 測試專案使用。請勿在正式 Supabase 執行。**

1. **Supabase**：在測試專案的 SQL Editor 一次執行 [隔離環境初始化 SQL](sql/v21_4_1_staging_bootstrap.sql)。檔案依序建立自選與操作狀態、Top5 快照、AI 推薦歷史與 Day1／Day5 績效欄位，再套用學習欄位與快照 RPC 權限。此檔已包含 v21.4.1 編號 SQL。接著套用 [v21.4.2 migration](supabase/migrations/20261202132910_scan_universe_reliability.sql)。快照與紀錄 RPC 僅授權 `service_role`。
2. **Render**：建立獨立的 Python Web Service，指向待審查的 `codex/v21.4.2-universe-reliability` 分支，手動部署待驗證的 PR commit。將 Auto-Deploy 設為 Off，無需建立 Cron Job。Build Command 用 `pip install -r requirements.txt`，Start Command 用 `gunicorn app:app`。設定以下環境變數。

   | 變數 | 設定 |
   | --- | --- |
   | `PYTHON_VERSION` | `3.11.9` |
   | `SUPABASE_URL` | 隔離 Supabase 測試專案 URL |
   | `SUPABASE_KEY` | 同一測試專案的 legacy `service_role` 金鑰 |
   | `TOP5_FORCE_SECRET` | 隔離環境專用的強制重算祕密 |
   | `LINE_CHANNEL_ACCESS_TOKEN` | 隔離 LINE 測試 Channel 的 Access Token |

3. **LINE**：使用獨立 Messaging API 測試 Channel，將 Webhook 設為隔離 Render 服務的 HTTPS `/webhook`，按 Verify 後啟用。以測試帳號驗證自選、早報與個股分析。
4. **驗證**：先確認 `/health` 回報 `v21.4.2`，再以測試專案的 `service_role` 驗證快照 RPC 可執行，並確認 `anon` 與 `authenticated` 均被拒絕。在隔離服務手動呼叫 `/scan_top5_cron` 驗證一般模式。強制重算只透過 HTTPS 的 `X-Top5-Force-Token` Header 傳入授權值，未授權應回 `403`。憑證留在後端設定與授權 Header，避免放入 URL、日誌或儲存庫。其餘案例見 [v21.4.2 SDS](docs/SDS-v21.4.2.md)。

## 測試

以 Python 3.11.9 安裝 requirements.txt，執行 python -m unittest discover -v。自動測試隔離 LINE 與 Supabase。行情來源的實際取數驗證會另外記錄。
