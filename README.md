# Optrade: Nifty options scalper

Paper-trading scalper for Nifty weekly options. Buys the ATM CE on a bullish EMA 9/21 cross and the ATM PE on a bearish one, only when price agrees with VWAP and RSI shows momentum. Exits on target, stop, trailing stop, time stop, opposite signal or the 15:15 square-off. Every entry, exit and skipped signal is logged with its reason.

**No orders are ever sent to the broker.** Fills are simulated at the live bid/ask.

## Two ways to run

- **Simulator:** open `index.html` in a browser. It runs on a made-up price feed.
- **Live data from Upstox:** run the server in `live/`. It logs in with TOTP ([batpool/upstox-totp](https://github.com/batpool/upstox-totp)), streams Nifty, Nifty futures and ATM option quotes over the Upstox V3 market feed, and serves the same UI at http://127.0.0.1:8000.

## Live setup (Python 3.12+)

1. In Upstox, enable TOTP (My Account > Security) and copy the text secret shown under the QR code.
2. In the Upstox developer console, note the app's API key, secret and redirect URL.
3. `cp live/.env.example live/.env` and fill it in. `.env` is git-ignored; never commit it.
4. Run `live/run.sh` (macOS/Linux) or `live\run.bat` (Windows), then open http://127.0.0.1:8000.

Trades, signals and every decision go to the log database `optrade.db` (SQLite) in `DATA_DIR`.
Strategy settings changed in the page are saved to `live/settings.json`.

## Logs for analysis

Every screen logs to one SQLite database, `DATA_DIR/optrade.db` (on the Fly volume in the cloud), so nothing is lost on a restart or redeploy: today's trades and decision log are read back when the app starts. Tables: `trades`, `signals`, `decisions` (each keyed by `book`: `opt`, `us`, `in`, and `date`, with the full record as JSON in `data`) and `swing_days`.

- **Database** on each scalper page (`/api/optrade.db`) downloads a consistent copy of the whole database; open it with `sqlite3` or any SQLite tool.
- **All logs (zip)** exports every day as the familiar per-day files (`/api/logs.zip?start=YYYY-MM-DD&end=YYYY-MM-DD` narrows it); `/api/logs?book=opt|us|in` lists the saved days with trade count and net P&L.
- Per-day `logs*/YYYY-MM-DD/` folders written by earlier versions are imported into the database once at startup and left in place.

Each day in the zip holds:

- `trades.csv`: one row per paper trade with the market at entry (`f_*` columns: EMA gap, VWAP distance, RSI, option bid/ask/spread, delta, IV, time), best and worst premium while held (`mfe_pct`, `mae_pct`), minutes held, `exit_code`, and the settings in force as JSON.
- `signals.csv`: every EMA cross after warm-up, taken or skipped, with a skip `code` and the ATM option's mid price at the signal and 5, 10 and 15 minutes later. Comparing skipped rows with taken ones shows what each filter costs or saves.
- `decisions.jsonl`: the decision log; each line's `data` holds the same fields in structured form.

## Swing scanner

`/swing` (linked from the dashboard header) scans the Nifty 500 (NSE's published list, cached on the volume; the Nifty 200, then the most liquid F&O stocks, if it cannot be downloaded) on daily Upstox candles for four long-only setups (breakouts, uptrend pullbacks, new 52-week highs and Minervini trend-template breakouts; the last two exit on a close below the 50-day average) and replays the same rules over about four years to list every past trade with its result. Its Momentum tab runs a 12-1 month momentum paper portfolio (`live/momentum.py`): on the first full session of each month it holds the top 20 stocks above their 200-day average by the return from 12 months to 1 month ago, in cash while the Nifty 50 is below its 200-day average; the book (Rs 10 lakh, 0.30% costs, no orders) is kept in `momentum.json` on the data volume, with a backtest on the loaded history beside it. Today's candle is built from live quotes and refreshed every 5 minutes in market hours; after the close the day's setups and open swing trades are saved to the log database (exported as `swing_signals.csv` in the options logs zip). Rules are in `live/swing.py`.

`/practice` is a training screen (nothing is ordered): search any NSE stock, NSE or BSE index, or live future or option (Upstox's public instrument files, read once a day and cached as `DATA_DIR/instruments_<date>.json.gz`), load its chart on 1-minute to monthly candles over a chosen duration, and click candles to mark buys and sells. NSE stocks and indices come from `history.db` where it has them (daily, weekly and monthly built from daily, 1-hour, 15-minute; split-adjusted) and are topped up from Upstox; everything else is fetched from Upstox's historical-candle API with the day's login (at most 60 requests a chart, cached a few minutes). "Find the strategy" (`live/practice.py`) checks about 70 conditions in the builder's language at each mark and on all candles, lists those common at the marks but rare overall, and builds an entry rule greedily (each step adds the condition that makes the rule fire closest to the buys, within 2 candles), exits the same way from the sells (stop from the deepest dips inside the user's own trades, time limit from the longest hold); the rule is backtested on the same chart and can be opened in the Strategy builder to test on many stocks. Marks are kept in the browser's local storage.

`/data` downloads price history to the data volume (`live/datastore.py`), so studies and screens need not call Upstox or Yahoo again. NSE (Upstox, the Nifty 500 plus Nifty 50 and Bank Nifty, or every NSE equity): daily candles from 2000, 15-minute candles from January 2022 (Upstox's limit) and 1-hour candles built from them; prices are not adjusted for splits. US (Yahoo, the US screen's liquid list plus SPY and QQQ): adjusted daily for the whole history, 1-hour for 730 days and 15-minute for 60 days. Candles are kept in SQLite, `DATA_DIR/history.db` (tables symbols, candles, coverage; the view `candles_v` reads as market, sym, interval, time, open, high, low, close, volume); every run only adds what is missing, and a candle is stored once per stock, interval and time (a re-fetch overwrites it; insane candles are dropped, today's candles are kept only after the close). A daily update (default 18:30 IST on weekdays, settings on the page) brings the Nifty 500 up to date (daily, 15-minute and 1-hour candles), then every other NSE equity with daily candles only (about one request a stock; on by default, a checkbox on the page), and optionally the US list. A stopped download continues where it left off when started again with the same choices, and a stock cut off midway is fetched again in full rather than stored with only its newest months. The swing scanner reads its daily candles from this database and asks Upstox only for missing days; the strategy builder can backtest on daily, 1-hour or 15-minute candles, on all stocks, one industry or a typed basket, over a chosen date range; also on weekly or monthly candles (built from the daily ones). It also runs rank-and-hold rotations, e.g. "buy top 7 stocks by market cap crossed above 20 week sma, hold for 1 week, every week": at each rebalance it keeps the stocks passing the conditions, ranks them (market cap is not in the data, so size is average traded value, the `turnover` indicator), holds the top N with equal money, keeps those still selected and swaps the rest, and reports CAGR, worst drop and Sharpe against the Nifty 50 (spec keys `rotate` and `bars`; rotations are backtest-only, not added to the daily scan). Every builder backtest is saved in the log database (table `backtests`: rules, options, headline numbers and the full compressed result with its trades); the builder's Backtest history list reopens, stars, deletes or exports (trades CSV) any run, keeping starred runs and the latest 300 others. Each result also shows a drawdown chart against the Nifty, a risk and return table (CAGR, max drawdown with its dates and recovery, longest time below a high, current drawdown, volatility, Sharpe, Sortino, Calmar, months up, best and worst month, beta, alpha and correlation to the Nifty, money invested on average, and per-trade average win and loss, payoff, expectancy and longest losing streak) and a year-by-year table; the history list shows each run's CAGR and max drawdown (table columns `cagr_pct`, `maxdd_pct`, `sharpe`, filled in for older runs from their saved results). The page also exports any date range (one stock as CSV, several as a zip) and runs an integrity check. The job is paced for Upstox's limits (about one request a second, slower on 429), pauses while the swing scanner loads, and resumes after a restart or the next Upstox login. The page lists coverage and serves one stock as CSV, a zip of CSVs per market and interval, or a copy of the whole database. `live/dlqueue.py` (fly-power `lab` action, symbol `dlqueue`) queues a Nifty 500 download to start at the next login.

### Custom strategies in plain English

On `/swing`, **Build a strategy in plain English** reads your description with a built-in, offline phrase reader (`live/nlparse.py`; no AI service or API key) and turns it into a JSON rule spec (see `live/strategy.py`: indicators, comparisons, stops, targets, trailing and time exits). Words it can't read are listed as left out rather than guessed. The spec is validated and backtested with vectorbt on every stock, and the JSON can be edited and run by hand. Save a strategy to include it in every scan.

## US stock scalper

`/us` paper-trades US stocks intraday with the same rules as the options scalper, on the stock itself: a bullish EMA 9/21 cross on 1-minute candles goes long, a bearish one goes short (switch shorts off in the settings), only when price agrees with VWAP and RSI shows momentum. Stops, target and trail are % of the stock price; size comes from a dollar budget per trade, in whole shares or, with *Fractional shares* on, the full budget to 0.0001 of a share on longs (shorts stay whole shares). Session 09:30–16:00 New York time, last entry 15:30, square-off 15:50.

- **Universe**, re-ranked every New York morning: about 200 large, heavily traded US stocks (S&P 100, Nasdaq 100 and other high-volume names); the `US_STOCKS` (default 100) with the most 20-day dollar volume.
- **Data**: Yahoo Finance, no account or key (`live/usfeed.py`). Live prices come from Yahoo's price stream; if it goes quiet, 1-minute bars are polled. These endpoints are unofficial and can change or rate-limit without notice.
- **Fills**: at the streamed bid/ask when fresh, otherwise last price ± 2 bps. Fees: SEC fee and FINRA TAF on the sell leg, commission-free broker assumed.
- **Logs**: in the log database (book `us`); *All US logs (zip)* exports `trades.csv`, `signals.csv` (price 5/10/15 minutes after every cross, taken or skipped) and `decisions.jsonl` per day.
- It runs independently of the Upstox login. Set `US_ENABLED=0` to turn it off.

## NSE stock scalper

`/in` runs the same stock engine as `/us` (`live/usengine.py`, with the NSE market profile in `live/inengine.py`) on Indian stocks, intraday, long and short. Session 09:15–15:30 IST, last entry 15:00, square-off 15:15, ₹0.05 ticks.

- **Universe**, re-ranked on every daily Upstox login from the swing scanner's Nifty 500 daily history: the `NSE_STOCKS` (default 500) with the most 20-day turnover. Loading 500 stocks takes a few minutes after the login.
- **Data**: the options scalper's Upstox feed (full mode): last price, bid/ask, the exchange VWAP and day volume. The previous session's 1-minute candles seed EMA/RSI; today's candles so far are loaded at start.
- **Charges** are estimated for an intraday (MIS) order: brokerage 0.03% or ₹20 an order (lower), STT 0.025% on the sell, NSE transaction 0.00297%, SEBI fee, stamp duty 0.003% on the buy, 18% GST.
- **Logs**: in the log database (book `in`); *All NSE logs (zip)* on the page exports `trades.csv`, `signals.csv`, `decisions.jsonl` per day. Set `NSE_ENABLED=0` to turn it off.

## Setups and filters (options)

- **EMA 9/21 cross** (the main setup, copied by real orders): VWAP and RSI filters as before.
- **Room filter** (Settings, on by default, paper and real). It skips a CE when the next resistance above is closer than *Room needed* ATRs (1.5 by default), and a PE when the next support below is that close. Levels are the previous session's floor pivots (P, R1, R2, S1, S2), its high and low, today's high and low so far, and the last 30-bar swing high and low.
- **Pivot breakout** (Settings, on by default, **paper only**). A 5-minute candle closes through a pivot level with price on the right side of VWAP and the 5-minute EMA 9 above (or below) the 21. It is active from about 11:05, after 22 five-minute candles, and has the same room filter. Its trades use the same premium stop, target and trail, exit on an opposite 5-minute EMA cross, and have a 30-minute time stop. Trades and signals carry `setup` = `ema` or `pivot`, and the trade blotter shows totals per setup.
- **Entry cut-off** (Settings, empty by default): no new EMA entries after this time.
- The `backtest` action of the fly-power workflow (`live/bt.py`) replays recent 1-minute candles on the Fly machine and compares setups. It is read-only and places no orders.

## Strategy builder

The Builder screen (`/builder`, `live/optbuild.py`) analyses a strategy made of option, future and stock legs, on one
underlying or several (say a Nifty iron condor with a short Reliance future). It is analysis only and places no orders.

- **Adding legs:** B or S on the option chain (live prices, IV and OI from Upstox's option-chain API, or strikes only
  without the login); the future and stock buttons; 16 ready-made shapes (straddles, strangles, spreads, condors,
  butterflies, ratio spreads, jade lizard); or a search for any listed option, future or stock.
- **Payoff:** at the first expiry, on any date before it, and today, with a ±1 and 2 standard deviation band. An
  IV-change slider shifts every option's volatility. Black-Scholes at a flat 6.5% rate, with each option's IV
  solved from its price.
- **Several underlyings:** the x axis is one underlying's move, and the others move by their beta to it. Beta,
  volatility and correlation come from a year of daily closes in history.db, and any of them can be overridden. With
  two underlyings, a grid shows each moving on its own.
- **Figures:** max profit and loss (or Unlimited), breakevens, net premium, P&L now, and Greeks per leg and in total
  (delta in ₹ per 1% move). The chance of profit is from 20,000 correlated price paths. Margin comes from Upstox's
  margin API, with hedge benefit.
- **Picking an underlying:** quick buttons for the indices with options (Nifty, Bank Nifty, Sensex, Fin Nifty,
  Midcap Nifty, Bankex, Nifty Next 50) and a list of every index and NSE F&O stock with its lot size.
- **Strategy chart** (tab beside Payoff): the legs' combined price over today (3-minute bars, refreshed every minute),
  5 days, 1 month, 3 months or a year, from each contract's real Upstox candles (sells add, buys subtract, weighted by
  quantity, lots × lot size, so Nifty and Sensex legs count as they do in money; a short straddle shows call + put; beside options, futures and stocks are left out as they have no premium), or
  the same as net premium in ₹; each leg listed with its price, change, high and low; the underlyings below
  (`POST /api/builder/chart`). Indicators: the underlying chart (one underlying at a time, or all as % moves) shows each
  session's floor pivots and CPR (P, TC, BC, R1–R3, S1–S3 from the previous day's high, low and close) on the intraday
  ranges, and up to two moving averages (EMA or SMA, any period), also drawn on the combined premium; settings are kept
  in the browser. The underlying is drawn as candles with volume bars (an index has no volume, so its near-month
  future's volume is shown). The combined premium gets its own pivots and CPR from the previous session's high, low
  and close of the combined premium, so Today also shows the previous session (figures still count from today's open).
  A net debit is shown as a positive premium (what the legs cost).
- **If I had entered earlier:** replays the legs from today or a past date (up to 400 days back; 5-minute bars for today) with each contract's real
  Upstox candles (15-minute bars up to 10 days back, 1-hour up to 80, daily beyond), every leg entered at that day's
  open, at a chosen time (1-minute bars up to 3 days back, then 5, 15 or 60-minute bars) or at the close, and held until now. It shows the P&L curve, best, worst, deepest fall from a high, each leg's
  entry, range and P&L, and the underlyings' move. Only contracts still trading have prices, so all legs are entered
  on the first day they all traded (`POST /api/builder/replay`).
- **Saving:** strategies are saved on the server (`builder_strategies.json` in the data folder) with their entry
  prices, so a strategy loaded later shows how it has done since.

## Hosting on the VPS

Since December 2026 the app runs on a VPS (Ubuntu 26.04, 2 vCPU, 4 GB, 20 GB disk) at **https://63-142-245-100.sslip.io**, in Docker behind Caddy, which gets the HTTPS certificate; sslip.io maps that name to the server's IP 63.142.245.100. The server is on all the time, so there is no start/stop schedule. The Fly app and its volume were deleted on 1 January 2027 (`destroy-fly-app` in fly-deploy.yml), after the data had moved to the VPS; the Fly sections below are kept for reference only.

The Deploy workflow (fly-deploy.yml) has the server actions, run by hand:
- `vps-check`: read-only look at the server.
- `vps-setup`: once. Docker, a firewall open only for SSH, HTTP and HTTPS, key-only SSH login and automatic security updates. This VPS does not allow swap.
- `vps-deploy`: copies the branch, writes the env file from the repository secrets, and rebuilds and restarts the app.
- `vps-migrate`: copies the Fly data volume (SQLite files through the backup API).
- `vps-restore`: puts that copy back, with an integrity check.
- `vps-status` and `vps-restart`.

SSH uses the `VPS_SSH_KEY` secret. That key was made on the server, and its public half is in root's authorized_keys. The Upstox app's Redirect URL must be `https://63-142-245-100.sslip.io/callback`, and its static IP must be 63.142.245.100.

## Running costs on Fly.io

The app runs only around market hours: `.github/workflows/fly-power.yml` starts the machine at 08:15 IST and stops it at 16:15 IST, starts it again at 18:15 IST for the US session and stops it at 02:45 IST, Monday to Friday (about 80 of 168 hours a week). Opening the dashboard at any other time wakes it; the next scheduled stop puts it back to sleep. Trades and logs are in the database on the volume, so nothing is lost when it stops. Run the workflow by hand with `start` or `stop` to override. Scheduled workflows only run from the default branch, so this file must be on `main`.

The same workflow's `egress-ip` action gives the app a static outbound IP (app-scoped, kept across deploys, billed by Fly), and `egress-status` shows it and the address the app is actually seen from. A broker that requires a whitelisted IP for order APIs gets this address. `egress-release` gives the address up (done in December 2026 when the app was paused with `pause`; `resume` restarts it, and a new egress IP must then be allocated and registered with Upstox before real orders).

## Real orders (Nifty and stock options)

`live/broker.py` copies the options scalper's **Nifty and F&O stock** paper trades to the Upstox account, through the static egress IP registered with Upstox. It is **off until switched on** in the Real orders tab of the options page (with a confirmation); the switch is remembered across restarts, and a red REAL ON badge shows in the header while it is on.

- 1 lot, one real position at a time, at most 5 real trades a day; real entries stop for the day once the day's real net P&L reaches −₹500. BankNifty and Sensex are included too (they can be switched off in the Real orders tab); the NSE/US stock screens stay paper only. Lots per trade, max cost per trade, real trades a day, the daily loss limit and whether stock options are included can be changed in the Real orders tab (saved in `DATA_DIR/real.json`); one real position at a time is fixed.
- Entry: LIMIT buy at the live ask plus about 1%, cancelled if not filled in 8 seconds (no chasing). Skipped if one lot costs over ₹15,000.
- Every fill gets a protective SELL stop-loss (SL) order at the broker at the paper stop, raised as the paper trail moves. If Upstox refuses it, the position is sold at once.
- Exit: the stop order is cancelled (or, if it already filled, that is the exit), then a LIMIT sell at the bid, repriced lower every few seconds until filled. A sell is never larger than the quantity Upstox reports as held, so the app cannot go short by mistake.
- Square-off by 15:16 at the latest; an open real position recorded before a restart is closed when the app comes back. Turning the switch off also closes it.
- Real trades are kept in the log database (book `real`) and shown on the Trades tab beside the paper blotter.


## Charts

All price and equity charts use TradingView Lightweight Charts 4.2.3 (Apache-2.0), vendored as `static/lwc.js` and wrapped by `static/charts.js` (`OC.chart`), served from `/static/`. Mouse wheel or pinch zooms, drag pans, double-click or Fit shows everything, + and − zoom around the latest candle, and the legend shows the candle and indicator values under the cursor plus any trade entered or exited on it. Live charts keep the chosen zoom as candles arrive. The swing stock chart loads the stock's whole daily history (moving averages are computed in the page). The library's notice is in `static/NOTICE.txt`; each page links to tradingview.com.

## Splits and bonus issues

NSE candles are stored as traded. Splits and bonus issues are kept in `history.db` table `actions` (stock, ex-date, ratio = shares after / before, source `yahoo` or `detected`, status `applied` / `unconfirmed`, the price gap seen, a note, and the user's override `apply` / `ignore`). `Store.rows(..., adjust=True)` divides prices before each applied event by its ratio and multiplies volumes; the swing scanner, builder backtests (all timeframes), charts and exports (unless unticked) read adjusted prices. Events come from Upstox's corporate actions API (`GET /v2/fundamentals/{isin}/corporate-actions`, the ISIN taken from the instrument key), read once a week after the evening update with the day's login, paced like the downloads. Upstox lists about the last year plus announced events, and gives the ratio as text (e.g. bonus "1:1", split "10:2" or old/new face value); every reading is kept and the one matching our own price gap within 4 sessions is applied (the date moves to that gap); an announced event waits as `upcoming`, one with no matching gap stays `unconfirmed`, and stored events are never dropped when a later answer omits them. Older events come from the prices: clear split-sized gaps (1.45x or more, within 3% of a usual ratio, not undone in 5 days) are applied as `detected`, shown as "price ÷x" because with no official record they may be demergers (Upstox's own candles already come adjusted for recent events, so official ones only apply when our stored candles show the gap); 1:3 / 1:4-bonus-sized gaps are listed as `possible` for the user to check, except on noisy days (3 or more stocks gapping down 15%+, or the Nifty closing 2.5%+ lower) and next to another big gap (a run of lower circuits). Each NSE daily update re-checks the prices; a change of these rules triggers one re-check at startup. When adjustments change, the scanner re-reads its candles from the database, and the momentum paper book multiplies the shares of a held stock, only for official events or ones the user applied. The Data page lists the events and lets you switch any off or on; the swing chart marks them.
