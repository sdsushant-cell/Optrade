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

Trades go to `live/logs/<date>/trades.csv`; every decision to `live/logs/<date>/decisions.jsonl`.
Strategy settings changed in the page are saved to `live/settings.json`.

## Logs for analysis

Each trading day gets a folder under `DATA_DIR/logs/YYYY-MM-DD/` (the Fly volume in the cloud). On the dashboard, **All logs (zip)** downloads every day (`/api/logs.zip?start=YYYY-MM-DD&end=YYYY-MM-DD` narrows it), and `/api/logs` lists the saved days.

- `trades.csv`: one row per paper trade with the market at entry (`f_*` columns: EMA gap, VWAP distance, RSI, option bid/ask/spread, delta, IV, time), best and worst premium while held (`mfe_pct`, `mae_pct`), minutes held, `exit_code`, and the settings in force as JSON.
- `signals.csv`: every EMA cross after warm-up, taken or skipped, with a skip `code` and the ATM option's mid price at the signal and 5, 10 and 15 minutes later. Comparing skipped rows with taken ones shows what each filter costs or saves.
- `decisions.jsonl`: the decision log; each line's `data` holds the same fields in structured form.

## Swing scanner

`/swing` (linked from the dashboard header) scans the Nifty 200 (NSE's published list, cached on the volume; the 200 most liquid F&O stocks if it cannot be downloaded) on daily Upstox candles for two long-only setups, breakouts and uptrend pullbacks, and replays the same rules over about two years to list every past trade with its result. Today's candle is built from live quotes and refreshed every 5 minutes in market hours; after the close the day's setups are saved to `logs/YYYY-MM-DD/swing_signals.csv`. Rules are in `live/swing.py`.

### Custom strategies in plain English

On `/swing`, **Build a strategy in plain English** sends your description to Claude (`claude-opus-5-5`, structured output), which writes it as a JSON rule spec (see `live/strategy.py`: indicators, comparisons, stops, targets, trailing and time exits). The spec is validated and backtested with vectorbt on every stock; nothing Claude writes is executed as code. Save a strategy to include it in every scan. Needs `ANTHROPIC_API_KEY` as a GitHub secret (imported to Fly on deploy); without it the JSON rules can still be edited and run by hand.
