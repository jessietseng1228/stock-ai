# 股票 AI 助理 v21.4.1

本版改善台股行情取數及隔夜市場風險觀測。開發基準為 main 的 v21.3.1。需求與驗收條件見 [Issue #8](https://github.com/jessietseng1228/stock-ai/issues/8)，取數規則、實測數據與 Render 驗證步驟見 [SDS 變更補充](docs/SDS-v21.4.1.md)。

## 行情與 Top5

- 台股日行情依序使用 yfinance 0.2.66、Yahoo Chart、TWSE／TPEx 官方月歷史。自選清單、個股分析和今日早報的 LINE 文字與 Flex 皆顯示行情交易日和來源。
- 台北時間 13:30 前及休市日使用最近已完成的台股收盤。當日收盤後，來源仍停在前一交易日會標為資料延遲。只有日期及 OHLCV 通過檢查的歷史才可進入 AI 分析與 Top5。
- /scan_top5 提供唯讀預覽。/scan_top5_cron 的正式掃描以既有候選池執行同一套補抓流程。回應的 status 為 insufficient_data 時，既有 Top5 與 AI 歷史快照留存。完整掃描零入選時仍寫入既有完成標記。
- /overnight_risk_status 提供 TAIFEX TX、FRED 與美股備援的交易日、數值、來源和錯誤資訊。

## 正式掃描資料庫

審查後先在隔離資料庫套用 [Top5 快照 SQL](sql/261201_v21_4_1_top5_snapshot.sql)。正式掃描使用該函式在同一交易中替換快照，資料庫中既有表和歷史資料沿用。

快照 RPC 僅授權 Supabase 的服務端 service_role。確認 Render 後端的 SUPABASE_KEY 對應該角色，並在隔離專案以後端憑證驗證 RPC 成功、以 anon 和 authenticated 驗證權限拒絕。強制重算需設定後端環境變數 TOP5_FORCE_SECRET，並透過 HTTPS 的 X-Top5-Force-Token Header 傳入相同值。未設定或比對失敗會回 403，並在查庫或掃描前結束。一般 Cron 呼叫沿用原網址與排程。請將憑證留在後端與 Header，避免放入 URL 或日誌。

## 測試

以 Python 3.11.9 安裝 requirements.txt，執行 python -m unittest discover -v。自動測試隔離 LINE 與 Supabase。行情來源的實際取數驗證會另外記錄。
