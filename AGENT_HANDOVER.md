# Agent handover — Edge GEX Lab, IBKR fork

Read this first. It is written so a fresh agent with only this repository can take over at any
point, including mid-task. Keep it current: update the status/changelog in the same commit as
any code change.

## Purpose and origin

- Upstream: [simonro/Edge-GEX-Lab](https://github.com/simonro/Edge-GEX-Lab), MIT licensed,
  Python/FastAPI + React. A local live map of modeled option gamma exposure (GEX) by strike for
  SPY, QQQ, SPX, NDX and optionable US stocks: call/put walls, gamma flip, regime, heat views,
  trade guidance panel. Decision support / visualisation, not an execution strategy.
- Context: Martin (GitHub `aqmhoang`) found it via r/Daytrading (u/tapetoedge, "Since I posted
  my free GEX map tool here, I made a lot of improvements. The big one: heatmaps", 20 Dec 2026)
  and approved on 20 Dec 2026: "Fork it and build the IBKR adapter", plus "document everything
  so another agent can take over at any point from the fork".
- This fork adds an Interactive Brokers (IBKR) live-data provider so Martin can use his existing
  live options data subscription instead of Alpaca. Upstream behaviour is unchanged unless
  `DATA_PROVIDER=ibkr` is set.

## Guardrails (Martin's standing rules — do not break)

1. **Branch work, merged to main only on request.** Develop on `feature/ibkr-live-data` (or a
   new feature branch); merge into the fork's `main` only when Martin asks. He asked on
   2026-12-20, and `main` was fast-forwarded to the reviewed IBKR work (`b12564c`). Do not open
   a PR upstream unless Martin explicitly asks (he has not).
2. **Read-only market data. No orders, ever.** No order placement/modification/cancellation code
   paths, no account/position/execution requests. The IBKR session is opened
   `readonly=True` with `StartupFetch(0)`. `IBKR_READONLY=0` is refused in code on purpose.
3. **No secrets in the repo, chat or Drive.** IBKR needs no credentials in code: TWS/IB Gateway
   holds the login; config is host/port/clientId only. Never ask Martin for tokens/passwords in
   chat; GitHub access goes through the Muse GitHub connector/App.
4. **Signals / decision support only.** The tool maps gamma; Martin trades at his own discretion.
   Nothing here auto-trades.
5. **Deterministic behaviour, negative results stated plainly.** Truncation, delayed data,
   fallback OI/IV and stale quotes are labeled on the map and in warnings, never silently hidden.
6. **No lookahead / no invented data.** Open interest is prior-session OCC; IV is solved from
   contemporaneous mids or labeled vendor model IV.

## Current state (2026-12-20)

- Fork: `aqmhoang/Edge-GEX-Lab`; `main` = upstream 1.6.1 + IBKR work (merged 2026-12-20 at
  Martin's request).
- Original fork note: `aqmhoang/Edge-GEX-Lab` (Martin forked manually on 2026-12-20 after the Muse
  GitHub App's `fork_repository` returned `403 Resource not accessible by integration`, and
  added the fork to the App's selected repositories). Branch `feature/ibkr-live-data` in the
  fork carries this work, based on upstream `main` at `dc60924` (Edge GEX Lab 1.6.1);
  fork `main` is untouched. Pushed via the connector snapshot push (changed files only),
  so GitHub commit SHAs differ from the local build commits `16dc91a`/`1f6060d`.
- IBKR adapter implemented, unit-tested with a mocked client, and probed live against Martin's
  IB Gateway (paper, 4002) on Sunday 2026-12-20; see the review entry in the changelog for what
  the probe changed. Smoke test passed for SPY (600 of 1,208
  contracts, 510 with IV, OCC OI Dec 18, 123 s cold start) and SPX (600 of 2,230, 592 with IV,
  166 s) on a slow mobile connection with `IBKR_REQUEST_TIMEOUT_S=180`; at the default 60 s the
  cold-start listing timed out on that link. With the ±7% core band (`IBKR_CORE_BAND`, Martin
  2026-12-20): QQQ 612 of 1,152 contracts, 584 with IV, 192 s; AAPL 270 (whole ±20% band),
  254 with IV, 132 s; both OCC OI Dec 18. AAPL: 56 contracts without bid/ask and 123 on model
  IV (thin far strikes on a Sunday). Not yet run during market hours.
- Test suite: 506 passed, 1 skipped (full suite, 2026-12-20), including 27 IBKR tests.
  Web typecheck (`npx tsc --noEmit`) clean. Demo mode serves (`/api/health` ok, map 200).

### Changelog

- 2026-12-20 (review + live probe): first contact with Martin's IB Gateway (paper, port 4002,
  server version 228, a Sunday) disproved several assumptions; fixed:
  - `snapshot=True` with generic ticks is refused (error 321) -> short streaming subscriptions,
    read as soon as every line has quoted (max `IBKR_SNAPSHOT_WAIT_S`, now 4 s), then cancelled.
  - Unqualified option contracts cannot be streamed by ib_async (no conId) and sec-def strike
    lists are a union over expiries -> one contract-details request per (class, expiry), sent in
    parallel, cached 30 min; only listed contracts with conIds are quoted.
  - liquidHours is `20261221:0930-20261221:1600` (new format) -> parser reads both formats.
  - Calendar used plain weekdays outside IBKR's ~1-week window (Thanksgiving, Christmas, New Year
    counted as sessions) -> NYSE holiday/early-close rules underneath IBKR's hours; no IBKR hours
    -> SourceError, so the service uses its labeled weekday fallback instead of saving a guess.
  - IBKR sends no open interest for option contracts -> OCC only, no vendor OI fallback.
  - Closed-market spot used the ticker's last/close (last includes extended hours) -> dated RTH
    daily bar close; closed-market option quotes are frozen closing quotes stamped with the close.
  - Default market data type 2 (frozen) so a closed market still has quotes.
  - Recorder `strict` was ignored -> passed through; strict drops inferred quote times and model IV.
  - OCC download ran on the IBKR event loop -> moved to a worker thread.
  - Timed-out requests kept running; disconnect ran off the loop thread -> cancelled / moved.
  - Status stuck on "Failing" after any bars/calendar error -> every success clears its scope.
  - Search crashed (`ContractDescription.description`) -> name from the contract; USD only.
  - Bars, calendar and search no longer queue behind a chain refresh (only line users lock).
  - Timeouts name the step ("timed out while listing SPY SPY 2026-12-24 options") instead of
    "is Gateway running?"; the chain fetch allows two request timeouts on a cold start.

- 2026-12-20: fork via GitHub App blocked (403); Martin forked manually and selected the
  fork in the App; branch pushed to `aqmhoang/Edge-GEX-Lab`. Cloned upstream; built IBKR provider;
  local commit `16dc91a` on `feature/ibkr-live-data` (plus this handover update).
  (`gexlab/sources/ibkr.py`), provider selection, service/heatmap/magnitude/calendar wiring,
  Data sources panel row, smoke script, tests, README section, this handover.

## Architecture and provider interface

Upstream sources each return a `gexlab.models.Chain` (ticker, as_of, spot, feed, contracts,
oi_date/source/info, warnings, requests, valuation_ts). A `Contract` carries OCC symbol, root,
expiry, settlement (AM/PM), strike, type, multiplier, oi, bid/ask, quote_ts, iv + iv_source,
volume. The engine (`gexlab/engine/gex.py: finalize`) adds T, gamma, GEX and validity; the
service caches chains for 60 s and builds the map. IV policy everywhere: solve from the bid/ask
mid (European Black-Scholes, r=q=0); vendor IV only as labeled fallback; OTM pair IV sharing via
`alpaca.pair_iv_from_otm`.

Existing sources: `sources/alpaca.py` (REST snapshots, OPRA/indicative), `sources/schwab.py`
(optional real-time SPX/NDX), `sources/cboe.py` (delayed index fallback, currently blocked by
Cboe), `sources/occ.py` (prior-session open interest overlay, joined by OCC symbol).

Provider selection (fork addition): `config.data_provider()` returns `"ibkr"` when
`DATA_PROVIDER`/`GEXLAB_DATA_PROVIDER` (environment, then `.env`) is `ibkr`, else `"alpaca"`
(upstream default, including Schwab/Cboe routing). When IBKR is selected there is **no silent
fallback** to another vendor: failures surface as errors so Martin never unknowingly reads a
different feed.

## What the IBKR adapter does, file by file

- `gexlab/sources/ibkr.py` — the adapter. Key pieces:
  - `IbkrSettings` / `load_settings()`: env/.env config with validation; readonly enforced.
  - `_connect()`: one persistent ib_async session on a dedicated asyncio loop thread (`_Loop`),
    `connectAsync(..., readonly=True, fetchFields=StartupFetch(0))`, `reqMarketDataType(...)`.
    Reconnects when settings change or the session dropped; `_run()` converts failures to
    `SourceError` with a per-scope cooldown (30 s doubling to 15 min, like Schwab).
  - `_RealClient`: the only place ib_async objects are touched (underlying qualification,
    `reqSecDefOptParamsAsync`, snapshot batches, historical bars, contract details, symbol
    search). Tests inject a fake with the same async surface.
  - Quote batches: `reqMktData(contract, "100,101,106", snapshot=False)` (snapshots refuse
    generic ticks) in batches of `IBKR_MAX_LINES`; read once every line has bid and ask (max
    `IBKR_SNAPSHOT_WAIT_S`), then `cancelMktData` every line. Ticks used: option volume and
    model IV; tick 101 brings no option-level open interest.
  - `_option_classes()` + `_candidate_specs()`: expiries from sec-def params (0–7 day window,
    standard roots only: SPX/SPXW, NDX/NDXP; root == ticker for equities; multiplier 100), then
    the listed contracts of each (class, expiry) from one contract-details request each, sent in
    parallel and cached `LISTING_TTL_S` (30 min). Strikes within ±20% of spot; every spec has its
    conId.
  - `select_contracts()`: deterministic line-budget selection, round-robin by expiry, nearest
    strikes first; dropped count becomes a warning and `Chain.complete=False`.
  - `_solve_iv()`: mid solve with quote/spot alignment checks (60 s in session; closing-quote
    window when closed); IBKR model IV fallback labeled `ibkr_model`; crossed/zero quotes
    sanitised by `clean_quote()`.
  - `apply_occ_oi()`: OCC prior-session OI over IBKR quotes (same file/methodology as Alpaca
    path), run in a worker thread. No vendor fallback: IBKR has no option-level OI.
  - `minute_bars()`, `daily_bars()`, `calendar()`, `latest_trade()`, `trade_at()`,
    `quarterly_quotes()`, `search_symbols()`: heat-view candles, ADV/ATR daily bars (vw = IBKR
    bar average; `split` adjustment maps to `ADJUSTED_LAST`), exchange calendar from SPY
    liquidHours merged over weekday fallback, Futures-view quotes, symbol search.
  - `status()`: Data sources panel state; never connects.
- `gexlab/config.py` — `data_provider()` + `.env` reader, `ibkr` feed label.
- `gexlab/service.py` — routing: chain fetch, calendar, search, health, Data sources rows/routes,
  Futures view, vol-drift vendor separation (IBKR readings only compared with IBKR readings).
- `gexlab/heatmap.py` — candles from IBKR minute bars when selected (index tickers included).
- `gexlab/magnitude.py` — ADV/ATR daily bars from IBKR when selected; source label `ibkr_daily`.
- `gexlab/engine/calendar.py` — `ibkr` calendar source counts as exchange calendar; JSON
  round-trip preserves it.
- `web/src/api/types.ts`, `web/src/components/DataSources.tsx` — `ibkr` source/feed types,
  labels, badge attention when IBKR is required and failing.
- `tools/ibkr_smoke.py` — live smoke test (below).
- `tests/test_ibkr_source.py` — mocked-client tests. `tests/conftest.py` isolates provider env.
  `tests/test_schwab_source.py` — one expectation updated for the new IBKR panel row.
- `requirements.txt` — `ib_async>=2.0.0` (optional at runtime; only imported when IBKR is used
  or its status is checked). `.env.example` — documented IBKR variables.
- `README.md` — "Interactive Brokers (fork addition)" section + config rows + link here.

### Library choice

`ib_async` (maintained successor of `ib_insync`, async, typed) over the official `ibapi`
(callback-heavy, manual request-id bookkeeping) because the adapter needs batched snapshots,
sec-def params and historical bars with timeouts — all first-class async calls in ib_async.
The sync FastAPI app talks to it through one dedicated loop thread; fetches are serialized with
a lock because market-data lines are a single shared budget.

## Config / env vars

| Variable | Default | Meaning |
|---|---|---|
| `DATA_PROVIDER` (or `GEXLAB_DATA_PROVIDER`) | `alpaca` | `ibkr` selects IBKR for every ticker |
| `IBKR_HOST` | `127.0.0.1` | TWS/Gateway host |
| `IBKR_PORT` | `7497` | TWS paper 7497, TWS live 7496, Gateway paper 4002, Gateway live 4001 |
| `IBKR_CLIENT_ID` | `17` | Must be unique among API clients on that TWS/Gateway |
| `IBKR_MARKET_DATA_TYPE` | `2` | 2 frozen (live when open, closing quotes when closed), 1 live, 3/4 delayed |
| `IBKR_MAX_LINES` | `90` | Concurrent snapshot subscriptions per batch |
| `IBKR_MAX_CONTRACTS` | `600` | Contracts quoted per chain refresh |
| `IBKR_CORE_BAND` | `0.07` | Every strike within ±7% of spot is quoted, past the cap (Martin, 2026-12-20) |
| `IBKR_STRIKE_BAND` | `0.20` | Strike band around spot (fraction) |
| `IBKR_WINDOW_DAYS` | `7` | Expiry window in calendar days |
| `IBKR_SNAPSHOT_WAIT_S` | `4.0` | Most seconds a quote batch waits for every line's first quote |
| `IBKR_CONNECT_TIMEOUT_S` / `IBKR_REQUEST_TIMEOUT_S` | `10` / `60` | Timeouts |
| `IBKR_READONLY` | `1` | Must stay on; `0` is refused |

Environment variables win over `.env`. No credentials anywhere.

## Gateway/TWS setup and data subscriptions

1. Start TWS or IB Gateway, sign in there.
2. Enable the API (TWS: Global Configuration > API > Settings > Enable ActiveX and Socket
   Clients; Read-Only API recommended; trusted IP `127.0.0.1`). Gateway: Configure > Settings > API.
3. Set `DATA_PROVIDER=ibkr` and `IBKR_PORT` in `.env`; restart the lab.
4. Subscriptions needed (Martin's account): US equity/ETF options (OPRA) for SPY/QQQ/stocks;
   index-option data for SPX/NDX; underlying stock/index data for spot. Without them IBKR
   returns delayed/empty quotes — the map labels market data type ≠ 1 and empty chains error.
5. Paper vs live: market data follows the account's subscriptions; paper sessions may need
   data sharing enabled in Account Management. Port choice must match the running session.

## Limits: lines, pacing, cadence

- Market-data lines: account-dependent (commonly 100 base). Snapshots rotate in batches of
  `IBKR_MAX_LINES` (90) and are cancelled after each batch; one chain fetches at a time.
- Pacing: TWS API message pacing (~50 msg/s) and historical-data limits (60 requests / 10 min
  class) — the 60 s chain cache, daily ADV/ATR cache and serialized fetches keep usage low.
  A 600-contract chain at 90 lines × 2 s ≈ 14 s of snapshot waiting per refresh.
- Cadence is snapshot polling on the app's 60 s refresh, not streaming — same model as upstream.
- Open interest: OCC prior session (downloaded ≤ once per ticker per 30 min). Not intraday-live.

## How to run / demo / smoke-test

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cd web && npm ci && npm run build && cd ..
DATA_PROVIDER=ibkr IBKR_PORT=7497 .venv/bin/python tools/ibkr_smoke.py SPY   # live check first
DATA_PROVIDER=ibkr IBKR_PORT=7497 .venv/bin/python -m uvicorn gexlab.api:app --host 127.0.0.1 --port 8240
GEXLAB_DEMO=1 .venv/bin/python -m uvicorn gexlab.api:app --host 127.0.0.1 --port 8240  # synthetic demo
```

Smoke test expected output (market open): settings line, `calendar: source=ibkr ...`,
`SPY spot: ... (ibkr, last_trade)`, `SPY chain: N contracts, M with IV, feed=ibkr, OI: OCC ...`,
then `OK`. Market closed: spot basis `regular_close`. Failure prints the reason plus the
Gateway/API/port/subscription checklist and exits 1.

## Tests

```bash
.venv/bin/python -m pytest -q                 # full suite (494 passed, 1 skipped at handover)
.venv/bin/python -m pytest tests/test_ibkr_source.py -q
cd web && npx tsc --noEmit
```

`tests/test_ibkr_source.py` covers: settings validation + readonly refusal, no-order-paths grep,
provider selection, OCC symbol/quote sanitisation, round-robin selection, batch line budget,
liquid-hours calendar parsing, chain mapping (quotes/IV/volume/OCC join), model-IV fallback,
crossed quotes, truncation warning, SPXW root/settlement, no OI without OCC, listed-only quoting
and listing cache, closed-market spot/frozen quotes, strict mode, NYSE holiday rules, new
liquidHours format, streaming batch read+cancel, stage-named timeouts, daily-bar
shape, service routing + Data sources routes, status never connects. OCC network is stubbed.

## Verified vs unverified

Verified without a live session: all unit tests above; full upstream suite still green; demo
mode; web typecheck; ib_async 3.1.0 API signatures inspected locally (`connectAsync` readonly +
`StartupFetch`, `reqSecDefOptParamsAsync`, `reqMktData` generic ticks, `Ticker` fields).

**Verified live (Gateway paper, 2026-12-20, market closed):** read-only connect with
StartupFetch(0); SPY/SPX/NDX underlyings qualify (SPX on CBOE, NDX on NASDAQ); sec-def classes
SPY, SPX/SPXW (SMART and CBOE), NDXP; qualified option streaming gives bid/ask, volume and model
IV within ~2–4 s (first request after connect waits for the usopt farm); no option-level open
interest; 1-min and daily bars are timezone-aware UTC; liquidHours new format, `US/Eastern`;
symbol search shape. SPX index quotes and SPXW option quotes arrived.

**Still unverified:**
- Refresh time on a stable connection and during market hours (cold start was 2–3 min on mobile).
- SPY and SPX with the ±7% core band (their runs were cut off when the Gateway went away).
- Behaviour while the market is open (market data type 1 under the frozen setting, IV alignment).
- NDX: no index quote on this paper account (subscription or paper data sharing).
- `ADJUSTED_LAST` entitlement (one error 354 seen during the probe, origin not isolated).
- Market-data line count on his account; whether 90 concurrent lines stay within budget.

## Known issues / limitations

- Chain truncation at 600 contracts: SPY lists ~346 contracts per expiry in the ±20% band and
  ~5 expiries in 0–7 days (≈1,700), so the default keeps roughly ±2–4% of strikes per expiry.
  Far walls can be missing; the map warns and coverage reflects it. Raising the cap costs
  refresh time (~1–4 s per 90-line batch) and needs Martin's decision.
- Serialized fetches: several open tickers queue; each refresh can take ~15 s at default budget.
- Snapshot quote timestamps may be receipt-time approximations (labeled in warnings when absent).
- Futures view under IBKR reuses the quarterly-quotes shape; basis math is upstream's, untested live.
- Recorder/study paths: with `DATA_PROVIDER=ibkr` every fetch (including strict) uses IBKR;
  upstream's recorder cohort assumptions (Alpaca) no longer hold — treat captures as a new series.
- `search_symbols` depends on `reqMatchingSymbolsAsync` entitlement; failures degrade to pinned only.

## Next steps (priority order)

1. Martin runs `tools/ibkr_smoke.py SPY` (then `SPX`, `NDX`, `QQQ`) against his Gateway;
   fix whatever live reality contradicts (contract qualification, exchanges, wait times, lines).
2. Tune `IBKR_MAX_CONTRACTS` / `IBKR_MAX_LINES` / `IBKR_SNAPSHOT_WAIT_S` from smoke timings;
   consider qualifying contracts in bulk only if unqualified snapshots fail.
3. Compare IBKR map vs Alpaca/Schwab map side by side for one session (walls, flip, net GEX,
   coverage) and record the result here, like upstream's feed comparisons.
4. Optional: streaming subscriptions for the pinned tickers instead of snapshot rotation;
   per-ticker provider choice in the Data sources panel; upstream PR only if Martin asks.

## Decisions and why

- **ib_async over ibapi:** async batched requests + maintained; see Library choice.
- **Snapshot rotation over streaming:** matches upstream 60 s refresh model, bounds line usage,
  avoids holding subscriptions for chains the user is not viewing.
- **600-contract budget, round-robin by expiry:** keeps every expiry represented and refresh
  time bounded; truncation is explicit, never silent.
- **OCC OI only:** methodology continuity with upstream; IBKR sends no option-level OI.
- **Listing per expiry over sec-def strikes:** sec-def strikes are a union over expiries and
  unqualified contracts cannot stream; contract details give exactly the listed contracts + conIds.
- **NYSE rules under IBKR hours:** IBKR publishes ~1 week of hours; the past (OI date, last close)
  and the rest of the expiry window need real holidays, never plain weekdays.
- **No silent vendor fallback under `DATA_PROVIDER=ibkr`:** a wrong-feed map is worse than an error.
- **Read-only enforced, not optional:** Martin's guardrail; also protects against future edits.

## Syncing with upstream

```bash
git remote add upstream https://github.com/simonro/Edge-GEX-Lab.git   # once
git fetch upstream
git checkout main
git merge upstream/main        # resolve, rerun full tests, update this file
```

Since 2026-12-20 the fork's `main` carries the IBKR work on top of upstream, so upstream syncs are
merges into `main` (no rebases of published history). Keep fork changes minimal and
provider-shaped so those merges stay clean.
