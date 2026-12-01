# SDS 變更補充｜行情資料可靠性 v21.4.1

main 在 fbecc7b（v21.3.1）沒有 SDS 檔案。本文件記錄 [Issue #8](https://github.com/jessietseng1228/stock-ai/issues/8) 的程式規格與驗收證據。

## 根因與設計

| 項目 | 現行問題與處理方式 |
| --- | --- |
| P01 | yfinance 0.2.48 批次會吞下單檔例外並回傳空表。重現時三檔均記錄 JSONDecodeError。同期無 Cookie 的 crumb 請求回 401 Invalid Cookie，而 query1/query2 Chart 直接請求均可回 200。這些量測指向 Yahoo 的認證／回應格式路徑，尚無法確認 0.2.48 內部哪一個請求回傳非 JSON，或 Render 是否有同一根因。固定為通過相容性驗證的 0.2.66，仍保留兩層備援。診斷記錄 HTTP 狀態、例外類型及空資料類別。 |
| P02 | Yahoo 兩層都使用每日 OHLC 與 Close，yfinance 指定 auto_adjust=False，Chart 不取 Adj Close。Yahoo 歷史 Close 可按拆併股調整，官方月行情為交易所原始成交價，跨公司行動的價量口徑可能不同。每檔分析只採單一來源的整段序列。官方依所屬市場向 TWSE STOCK_DAY 或 TPEx tradingStock 查詢最多四個月，滿 34 個已完成交易日才收件。TWSE 使用成交股數，TPEx 成交張數乘以 1,000，保留官方張數精度。ETF 隨市場使用相同歷史端點，既有 Top5 候選池仍沿用原篩選。 |
| P03 | 正式與預覽共用補抓。批次的日線請求最多 4 路並行，路由等待批次最多 12 秒。缺漏、過期或無效的標的由候選排序優先補抓，單次最多 16 檔、每批最多 4 檔，每個來源單次請求逾時最多 3 秒，補抓每檔依序嘗試 Chart 與交易所。個股行情階段最多等待 24 秒，全部掃描讀取階段共用 27 秒上限。診斷含每來源、成功、失敗及未嘗試標的數。工作池設上限避免同程序累積排隊。 |
| P04 | 台北 09:00 前為開盤前，09:00 至 13:30 前為盤中，兩者採上一已完成的日線。休市則採之前最近的收盤。兩個候選池來源的日期也須吻合。快取僅保存通過驗證的序列，讀取時再次比對預期交易日。LINE 以同一份取數結果產生文字與 Flex。 |
| P05 | OHLCV 依時間戳轉成台北交易日期，再逐列驗證。拒絕時間戳錯誤、重複／缺漏交易日、欄數不符、缺值、非有限值、不合理 OHLC 或非整數股數。排除已知休市日上符合沿用前收且零量的 Yahoo 紀錄。至少 34 根有效日線才計算技術指標。指數狀態亦依已完成日期及既有 60 日窗口取數。 |
| P06 | TAIFEX 驗證夜盤時段、歸屬日期、最近月單式 TX、有效 OHLC 與交易量，以最後成交價減漲跌點數還原開盤參考價，驗算來源漲跌幅。FRED 沿用 SP500／NASDAQCOM 正規收盤口徑，延遲或失敗則分別嘗試 Cboe SPX 與 Nasdaq COMP 每日現貨指數收盤。兩個價格都必須來自同一來源，且分別對上預期及前一個美股交易日。美東時區與提早收盤依公告判定。失敗時保留不足與原始診斷，已知重大風險仍會顯示。 |

日曆以 [TWSE 年度開休市](https://www.twse.com.tw/zh/trading/holiday.html)、[NYSE 交易日曆](https://www.nyse.com/trade/hours-calendars)及 [Nasdaq 交易時段](https://www.nasdaq.com/holiday-trading-hours)核對。已補 2026-07-10、2026-10-23 台股臨時停市與 2027-01-01 美股休市。台股臨時休市仍需依公告維護。[7 月停市公告報導](https://www.cna.com.tw/news/afe/202607090360.aspx) [10 月停市公告報導](https://www.cna.com.tw/news/afe/202610220388.aspx)

## 回應與保存規則

- 台股行情欄位為 trade_date、expected_trade_date、source、session、valid、reason 與 history_count。掃描 diagnostics.quote_attempts 按標的保留來源嘗試與原因，quote_sources 保留有效來源統計，universe.source_trade_dates 保留候選池日期。
- 候選池來源和候選歷史全部有效，才可發布正式快照並寫入 AI 推薦歷史。任何來源不足或正式掃描仍在盤中時，回 insufficient_data。預覽仍提供有效子集合與排除原因。原有每日鎖定、完整零入選紀錄、歷史資料和 Day1/Day5 資料結構照常使用。
- 讀取時限涵蓋行情和掃描前置讀取。正式快照由新 RPC 在單一 PostgreSQL 交易中替換同一日期，插入失敗會回滾並保留舊快照。日期鎖保護同時執行的常規掃描，force 可觸發有意的重算。只有成功發布快照的執行會沿用既有 AI 歷史寫入流程。AI 歷史寫入仍可能獨立失敗，回應會保留 history_error／history_warning。
- 盤中個股可用最後完整收盤產生分析並顯示行情日期。資料不足時保留實際可辨識的日期及來源，不進行進場判斷。

## 實際行情驗證｜2026-12-01 台北

測試使用真實網路和 Python 3.11.9 驗證新版。表中為驗收紀錄，資料由各來源即時查詢取得。

| 標的與交易日 | 來源 | 收盤 | 成交股數 | 有效日數 | 耗時 |
| --- | --- | ---: | ---: | ---: | ---: |
| 2330.TW 2026-12-01 | TWSE | 2,280 | 40,249,937 | 41 | 0.422 秒 |
| 0050.TW 2026-12-01 | TWSE | 97.90 | 158,046,454 | 41 | 0.422 秒 |
| 5274.TWO 2026-12-01 | TPEx | 11,190 | 665,000 | 41 | 0.703 秒 |
| 00679B.TWO 2026-12-01 | TPEx | 26.23 | 13,043,000 | 41 | 0.750 秒 |
| 2330.TW 2026-12-01 | Yahoo Chart | 2,280 | 39,590,498 | 61 | 0.407 秒 |
| 0050.TW 2026-12-01 | Yahoo Chart | 97.90 | 157,611,244 | 61 | 0.266 秒 |
| 5274.TWO 2026-12-01 | Yahoo Chart | 11,190 | 665,152 | 61 | 0.328 秒 |
| 00679B.TWO 2026-12-01 | Yahoo Chart | 26.23 | 13,038,593 | 61 | 0.390 秒 |

同一 Python 3.11.9 環境的 yfinance 0.2.48 三檔為 0 列，28.391 秒，三檔均記錄 JSONDecodeError。yfinance 0.2.66 的 2330.TW、0050.TW、5274.TWO 三檔批次於 2.078 秒回傳三組價格，剔除休市佔位 K 線後各有 61 日，收盤與 Yahoo Chart 一致。

| 交易日與來源 | 收盤 / 參考值 | 漲跌幅 | 耗時 |
| --- | ---: | ---: | ---: |
| 2026-12-01 台北 05:00，TAIFEX TX202612 | 41,130 / 41,250 | -0.29%（-120 點） | 1.125 秒 |
| 2026-11-30 美東 16:00，FRED SP500／NASDAQCOM | 7,344.73 / 24,479.21，前收 7,297.49 / 24,129.50 | +0.647% / +1.449% | 0.297 秒 |
| 2026-11-30 美東 16:00，Cboe SPX | 7,344.73 / 7,297.49 | +0.647% | 1.156 秒 |
| 2026-11-30 美東 16:00，Nasdaq COMP | 24,479.21 / 24,129.50 | +1.449% | 1.454 秒 |

前一個美股交易日為 11-27 美東 13:00（提早收盤）。Nasdaq 窄日期查詢另一次只回到 11-27，當期會被拒絕，請求已改用較寬日期區間並驗證指定兩日。實際驗證時 FRED 可用，延遲後的自動切換由測試重現。
[TAIFEX 盤後表](https://www.taifex.com.tw/cht/3/futDailyMarketExcel?marketCode=1) [FRED SP500](https://fred.stlouisfed.org/series/SP500) [FRED NASDAQCOM](https://fred.stlouisfed.org/series/NASDAQCOM) [Cboe SPX 日收盤](https://cdn.cboe.com/api/global/us_indices/daily_prices/SPX_History.csv) [Nasdaq COMP 歷史](https://www.nasdaq.com/market-activity/index/comp/historical)。

實際候選池收盤後預覽採用 2026-12-01 的 TWSE／TPEx 行情及 Yahoo 日線。5 檔 1.203 秒、60 檔 4.766 秒，均完整評分且零入選。60 檔行情階段 4.047 秒。預覽以空的學習歷史隔離 Supabase，所以評分不代表 Render 的正式結果。

## 自動驗收

Python 3.11.9 執行 unittest discover 共 55 項通過。涵蓋批次全空與部分缺漏、正式及預覽補抓、來源全失敗、整列 OHLCV、過期快取、LINE 文字／Flex、隔夜風險、Top5 鎖定、AI 歷史與 Day1／Day5。以 PGlite 執行 PostgreSQL SQL，驗證首次建立、同日鎖定、插入失敗回滾、完整零入選標記、強制重算及不同日期隔離。權限測試先重建舊版授權再重套 SQL，即使測試角色具有快照表的寫入權限，anon、authenticated 與未授權角色仍收到 42501。service_role 通過首次寫入、日鎖、強制重算與失敗回滾。HTTP 測試驗證 GET／POST 未授權皆為 403，且在資料庫查詢及掃描前返回。

## Render 審查後驗證

快照 RPC 僅授權 Supabase 的服務端 service_role。確認 Render 後端的 SUPABASE_KEY 對應該角色，並在隔離專案以後端憑證驗證 RPC 成功、以 anon 和 authenticated 驗證權限拒絕。強制重算需設定後端環境變數 TOP5_FORCE_SECRET，並透過 HTTPS 的 X-Top5-Force-Token Header 傳入相同值。未設定或比對失敗會回 403，並在查庫或掃描前結束。一般 Cron 呼叫沿用原網址與排程。請將憑證留在後端與 Header，避免放入 URL 或日誌。

1. 使用 PR 分支與隔離的 Supabase、LINE 帳號或測試憑證啟動預覽服務。先套用 [Top5 快照 SQL](../sql/261201_v21_4_1_top5_snapshot.sql)，以既有服務 API 角色驗證 RPC 權限，再請求 /health 確認 v21.4.1。使用實際 Render 服務記錄端到端耗時，包含啟動、資料庫和 HTTP 回應。
2. 在台北盤前、盤中與收盤後各執行 /scan_top5?limit=5，再跑 /scan_top5?limit=60。比對 expected_trade_date、universe.source_trade_dates、quote_attempts、quote_sources 及 batch／fallback 統計。一併在週末或已公告休市日驗證。
3. 以隔離服務模擬 Yahoo 失敗，檢查 TWSE／TPEx 取數。以不完整行情重跑 /scan_top5_cron?force=1，核對原有快照與 AI 歷史。再以完整零入選跑正式路由兩次，確認完成標記與每日鎖定。
4. 執行 /overnight_risk_status，核對夜盤歸屬、TX 合約、原始點數和夜盤漲跌幅。核對美股兩日收盤及美東時間。驗證 FRED 延遲和美股備援也失敗時的早報提示。
5. 透過隔離 LINE 聊天檢查自選、個股、早報、Top5、AI 歷史和績效的文字與 Flex。用測試樣本驗證 Day1／Day5 落在相應的實際交易日。
