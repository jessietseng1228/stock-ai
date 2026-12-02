# SDS v21.4.2｜候選清單可靠性與掃描狀態

本版以 main 的 acdcec2（v21.4.1）為開發基準，對應 [GitHub Issue #10](https://github.com/jessietseng1228/stock-ai/issues/10)。

## 正式環境證據與根因

Render 應用日誌顯示 2026-12-02 台北 17:30:31 的正式路由及 21:25:35 的預覽路由均回 HTTP 200。預覽零候選與 Universe TimeoutError 由 Issue 的 JSON 證據確認。舊路由以 200 回報資料不足，成功的 HTTP 回應無法證明寫入完成。17:30 呼叫的回應內容未保存在可取得的日誌中，因此當次未寫入的直接原因仍待確認。

v21.4.1 將 TWSE、TPEx 串在同一個 Future，外層只等待 7 秒。Requests 的單一 3 秒參數分別用於連線、讀取等階段，非整個 HTTP 操作的牆鐘時間。兩個來源依序等待、讀取及解析的總時間可以超過 7 秒。Future 逾時會使已完成的來源也無法回傳，既有 fallback 直接裝入兩個 unavailable。個別 HTTP 例外本來也被丟棄。用同一版程式注入「TWSE 先成功、TPEx 在 7.15 秒後逾時」，於 7.016 秒重現原始故障特徵：零候選、insufficient_data、Universe TimeoutError、兩來源 unavailable。此次可證實的是應用層逾時與結果全丟的路徑。正式 Render 哪一個來源或網路階段觸發該預算仍無逐來源遙測可追溯。

## 功能規格

| 項目 | 設計與驗收條件 |
| --- | --- |
| P01–P02 | TWSE、TPEx 使用獨立且各有兩個工作槽的執行池。兩個來源同步啟動，外層最多等待 8 秒。已完成的市場結果照常保留。按來源附上每次嘗試的狀態、耗時、HTTP 狀態或例外類型，以及回覆日期。對無法在期限內完成的請求明確標示 deadline_exceeded。 |
| P03–P04 | 正式掃描在兩市場通過日期和欄位驗證時，依行情交易日 upsert 完整候選清單。保存兩市場日期、完整性、擷取時間及每個市場最多 150 檔。讀取基準為不晚於預期交易日的最近有效清單。七個曆日後失效。預覽可在即時候選之後補入缺失市場的已快取代號，標示 universe_origin、universe_trade_date 和失效日。快取成交金額和股數不參與預覽計算。入選計算依然需要通過 v21.4.1 驗證的行情；正式發布必須由兩個市場提供當期清單且行情完整。 |
| P05 | 正式 HTTP 路由寫入獨立的 top5_scan_runs。記錄 UUID、掃描日、開始與結束、狀態、理由、預期行情日、毫秒耗時和來源。其狀態可從 /top5_status 的 execution 或 Render 的 TOP5_RUN 日誌讀取。預覽可讀候選 cache，所有持久化寫入仍關閉。若紀錄初始化失敗，正式路由明確回報 503，避免執行未被記錄的正式掃描。 |
| P06 | LINE 保留已發布快照與完整零入選標記。沒有當日快照時查掃描紀錄，區分尚未執行、執行中、已執行但資料不足、快照寫入失敗及執行失敗。若既有快照已發布而之後強制重算失敗，LINE 繼續顯示可用快照，/top5_status 同時保留最近一次執行狀態。 |
| P07 | 每來源最多兩次，只有暫時性傳輸錯誤或選定 429／5xx 重試一次。連線上限 2 秒，讀取上限 3 秒，兩者都會依剩餘預算收縮。沿用原掃描讀取 27 秒及個股取數預算。正式日期鎖防止同日同時重掃。可選 Idempotency-Key 使用 UUID，在相同掃描日及 force 模式重送時重用執行狀態。不同參數回 409。無 Header 的既有 Cron 可在終止失敗後重新觸發，尚在執行時共用同一次執行。掉線的執行紀錄五分鐘後視為失敗，可由下一次請求回收。未增加排程或推播。 |
| P08 | 唯讀 Render 日誌路徑確認 Python 3.14。以下本機實測兩組版本都可讀取真實行情及跑完整套測試。Pandas4Warning 可重現於兩版本且仍回傳行情，與 Universe Future 聚合失敗的重現路徑無關。本版沿用既有 runtime 設定與套件固定版本。 |

既有 v21.4.1 原子快照、force Header 授權、行情日期來源、Decision Engine、AI 分數、學習權重、篩選數值與 Cron 保留。

## 驗證結果

2026-12-02 台北收盤後，直接唯讀查詢三個公開來源。下表的 TWSE／TPEx 為普通股原始解析筆數，Yahoo 為三檔批次的 DataFrame 維度。

| 本機環境 | TWSE | TPEx | Yahoo |
| --- | --- | --- | --- |
| Python 3.11.9／pandas 3.1.2／yfinance 0.2.66 | 1,088 筆，0.157 秒 | 886 筆，1.797 秒 | 62 × 18，2.563 秒 |
| Python 3.14.6／pandas 3.1.2／yfinance 0.2.66 | 1,088 筆，0.334 秒 | 886 筆，1.961 秒 | 62 × 18，1.335 秒 |

另以 Python 3.14.6 從本機呼叫 v21.4.2 預覽路由，預期交易日 2026-12-02，兩個即時候選來源各一次成功。TWSE 0.157 秒、TPEx 0.709 秒，30 檔均取得日行情，24 檔通過評分前過濾，整體 2.388 秒。測試以空學習歷史隔離 Supabase。

兩個 Python 版本均通過 61 項 unittest。涵蓋雙來源逾時、部分成功、兩次重試上限、快取期限及欄位清理、preview 無寫入、完整零入選、快照寫入失敗、冪等、LINE 狀態和 v21.4.1 回歸。本機 PostgreSQL 相容測試執行隔離 bootstrap、新 migration 與回滾型 SQL 驗收，檢查權限、日期鎖、重送及租約回收。Render 上線後端到端行為仍待核對。

## Migration 與回復

在隔離空白 Supabase 先用 [v21.4.1 bootstrap](../sql/v21_4_1_staging_bootstrap.sql)，再套 [v21.4.2 migration](../supabase/migrations/20261202132910_scan_universe_reliability.sql)。使用 [SQL 驗收](../sql/tests/v21_4_2_scan_state.sql) 核對角色、快取及執行紀錄。兩張新表啟用 RLS，只授權 service_role 所需 SELECT、INSERT、UPDATE。啟動 RPC 採 security invoker 並撤銷 PUBLIC、anon、authenticated。正式環境須由審查後的操作人員先套 migration 再上 v21.4.2。

回復時先將應用還原到 v21.4.1。兩張獨立表及 RPC 可以保留以供追蹤，舊版不會使用它們。若之後確定要移除，先匯出資料，再於核准維護窗口依序移除 start_top5_scan_run(uuid,date,boolean)、top5_scan_runs、top5_universe_cache。既有快照表、歷史表與原子快照 RPC 沿用。

## Render 驗收順序

1. 經審查先以隔離 Render 和 Supabase 執行本機 SQL 驗收，再測 /health。記錄實際 Python、pandas、yfinance 版本。
2. 盤中與收盤後各跑一輪預覽。記錄來源逐次時間、HTTP／例外結果、候選日期與數量。模擬兩來源逾時及單源故障，驗證期限內保留即時部分和合法備援，且快取日期可見。
3. 以隔離服務呼叫現有 Cron 路徑，依次驗證執行中、資料不足、寫入失敗、完整零入選及成功快照。核對 /top5_status、LINE、TOP5_RUN 日誌及資料庫。使用相同 UUID 測重送，檢查授權 force 及原快照保護。確認預覽前後兩張新表、正式快照與 AI 歷史均無變更。
4. 核對既有 Cron 設定與 LINE 推播，並抽驗歷史與 Day1／Day5。正式驗收由維運人員審查與批准後執行。
