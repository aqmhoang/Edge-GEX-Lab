"""Interactive Brokers live-data source (optional, read-only market data only).

Fork addition (see AGENT_HANDOVER.md). Enabled with DATA_PROVIDER=ibkr. It talks
to a locally running TWS or IB Gateway through the ib_async client (the
maintained successor of ib_insync) and supplies the same Chain shape the
Alpaca/Schwab sources supply, so the engine, heat views and guidance are
unchanged.

Hard rules, enforced in code:
  * The API session is opened read-only (connectAsync(readonly=True)) and with
    StartupFetch(0), so no positions, orders, executions or account updates are
    even requested at connect time.
  * This module contains no order-placement code path and never calls an
    order, account or portfolio endpoint. It is decision support only.
  * No credentials exist here: TWS/Gateway holds the login; this module only
    knows host/port/clientId from the environment or .env.

Method, mirroring the existing sources:
  * Spot, option bid/ask and today's option volume come from IBKR snapshots
    (generic ticks 100/101/106 add option volume, open interest and IBKR's
    implied volatility). Snapshots are requested in rotating batches bounded
    by IBKR_MAX_LINES so a chain never holds more market-data lines than the
    configured budget, and every subscription is cancelled after its batch.
  * IV is solved from the bid/ask mid exactly like the OPRA path; IBKR's model
    IV is only a fallback when the mid is unusable, and is labeled ibkr_model.
  * Open interest stays OCC prior-session (sources/occ.py), joined by OCC
    symbol; IBKR's own open interest is the labeled fallback when OCC is
    unavailable. Live quotes do not make open interest intraday-live.
  * The 0-7 day window and +-20% strike band match the other sources. When
    the candidate chain exceeds IBKR_MAX_CONTRACTS, contracts are selected
    round-robin by expiry, nearest strikes first, and the chain is marked
    incomplete with a warning (never silently truncated).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time as _time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from dotenv import dotenv_values

from gexlab import config
from gexlab.engine.calendar import NY, UTC, Session, TradingCalendar, ny_today, time_to_expiry, valuation_time
from gexlab.engine.gex import iv_ok
from gexlab.engine.iv import implied_volatility
from gexlab.models import Chain, Contract, Spot
from gexlab.sources.base import SourceError

log = logging.getLogger("gexlab.ibkr")

PROJECT_ENV = config.ROOT / ".env"
GENERIC_TICKS = "100,101,106"   # option volume, option open interest, implied volatility
INDEX_EXCHANGE = {"SPX": "CBOE", "NDX": "NASDAQ"}
# Roots the map understands for the indexes (AM monthlies, PM weeklies), matching config.CBOE_ROOTS.
INDEX_ROOTS = {t: tuple(roots) for t, roots in config.CBOE_ROOTS.items()}

_STATE: dict = {"last_error": None, "last_ok": None}
_FAILS: dict[str, dict] = {}
_LOCK = threading.Lock()          # one IBKR fetch at a time: market-data lines are a shared budget
_CHAIN_CACHE: dict = {}           # ticker -> (fetched_at, expirations, strikes by trading class)


# ---------------------------------------------------------------- settings

@dataclass(frozen=True)
class IbkrSettings:
    host: str = "127.0.0.1"
    port: int = 7497              # TWS paper. TWS live 7496, Gateway paper 4002, Gateway live 4001.
    client_id: int = 17           # must be unique among API clients on the same TWS/Gateway
    market_data_type: int = 1     # 1 live, 2 frozen, 3 delayed, 4 delayed-frozen (IBKR reqMarketDataType)
    max_lines: int = 90           # concurrent snapshot subscriptions per batch (account line budget)
    max_contracts: int = 600      # contracts quoted per chain refresh; nearest strikes/expiries first
    strike_band: float = config.FETCH_STRIKE_BAND
    window_days: int = config.WINDOW_DAYS
    snapshot_wait_s: float = 2.0  # time for a snapshot batch to fill before it is read and cancelled
    connect_timeout_s: float = 10.0
    request_timeout_s: float = 60.0
    readonly: bool = True         # always True; see load_settings

    def __repr__(self) -> str:    # no secrets exist, but keep the shape of the other sources
        return (f"IbkrSettings(host={self.host!r}, port={self.port}, client_id={self.client_id}, "
                f"market_data_type={self.market_data_type}, max_lines={self.max_lines}, "
                f"max_contracts={self.max_contracts}, readonly=True)")


def _raw_env() -> dict:
    """Environment first, then this project's .env (read into a dict, never into os.environ)."""
    own = dotenv_values(PROJECT_ENV) if PROJECT_ENV.is_file() else {}
    keys = ("IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID", "IBKR_MARKET_DATA_TYPE", "IBKR_MAX_LINES",
            "IBKR_MAX_CONTRACTS", "IBKR_STRIKE_BAND", "IBKR_WINDOW_DAYS", "IBKR_SNAPSHOT_WAIT_S",
            "IBKR_CONNECT_TIMEOUT_S", "IBKR_REQUEST_TIMEOUT_S", "IBKR_READONLY")
    return {k: str(os.getenv(k) or own.get(k) or "").strip() for k in keys}


def load_settings(env: dict | None = None) -> IbkrSettings:
    """Settings from IBKR_* variables with safe defaults. Raises SourceError on a malformed value.

    IBKR_READONLY exists only so a misconfiguration is loud: any value other than a true value is
    refused, because this fork never opens a writable API session."""
    e = _raw_env() if env is None else {k: str(v).strip() for k, v in env.items()}

    def _int(name, default, lo, hi):
        v = e.get(name) or ""
        if not v:
            return default
        try:
            n = int(v)
        except ValueError:
            raise SourceError(f"{name} must be a whole number, got {v!r}") from None
        if not lo <= n <= hi:
            raise SourceError(f"{name} must be between {lo} and {hi}, got {n}")
        return n

    def _float(name, default, lo, hi):
        v = e.get(name) or ""
        if not v:
            return default
        try:
            n = float(v)
        except ValueError:
            raise SourceError(f"{name} must be a number, got {v!r}") from None
        if not lo <= n <= hi:
            raise SourceError(f"{name} must be between {lo} and {hi}, got {n}")
        return n

    ro = (e.get("IBKR_READONLY") or "1").lower()
    if ro not in ("1", "true", "yes", "on"):
        raise SourceError("IBKR_READONLY must stay on: this fork only ever opens a read-only IBKR session")
    return IbkrSettings(
        host=e.get("IBKR_HOST") or "127.0.0.1",
        port=_int("IBKR_PORT", 7497, 1, 65535),
        client_id=_int("IBKR_CLIENT_ID", 17, 0, 999999),
        market_data_type=_int("IBKR_MARKET_DATA_TYPE", 1, 1, 4),
        max_lines=_int("IBKR_MAX_LINES", 90, 1, 1000),
        max_contracts=_int("IBKR_MAX_CONTRACTS", 600, 10, 10000),
        strike_band=_float("IBKR_STRIKE_BAND", config.FETCH_STRIKE_BAND, 0.01, 1.0),
        window_days=_int("IBKR_WINDOW_DAYS", config.WINDOW_DAYS, 0, 60),
        snapshot_wait_s=_float("IBKR_SNAPSHOT_WAIT_S", 2.0, 0.1, 30.0),
        connect_timeout_s=_float("IBKR_CONNECT_TIMEOUT_S", 10.0, 1.0, 120.0),
        request_timeout_s=_float("IBKR_REQUEST_TIMEOUT_S", 60.0, 5.0, 600.0),
        readonly=True,
    )


def installed() -> bool:
    try:
        import ib_async  # noqa: F401
    except ImportError:
        return False
    return True


def status() -> dict:
    """State for the Data sources panel. Never connects to TWS/Gateway."""
    try:
        s = load_settings()
        detail = (f"Read-only market data from TWS/IB Gateway at {s.host}:{s.port} "
                  f"(client {s.client_id}). Start Gateway/TWS and enable the API to use it.")
        state = "configured"
    except SourceError as e:
        detail, state = str(e), "error"
    if not installed():
        state, detail = "not_installed", "The ib_async package is missing: run setup again."
    elif config.data_provider() != "ibkr":
        state = "standby"
        detail = "Optional. Set DATA_PROVIDER=ibkr to take live quotes from your IBKR session instead of Alpaca."
    elif _STATE["last_error"]:
        state, detail = "error", f"{_STATE['last_error']} Check TWS/IB Gateway is running with the API enabled."
    elif _STATE["last_ok"]:
        state = "connected"
    return {"id": "ibkr", "name": "Interactive Brokers", "required": False, "state": state,
            "tickers": ["SPY", "QQQ", "SPX", "NDX", "stocks"], "delay": "real time (your IBKR subscriptions)",
            "detail": detail, "last_error": _STATE["last_error"], "last_ok": _STATE["last_ok"]}


def _fail(scope: str, msg: str) -> None:
    st = _FAILS.setdefault(scope.upper(), {"failed_at": 0.0, "fails": 0, "last_error": None})
    st["failed_at"], st["last_error"] = _time.time(), msg
    st["fails"] += 1
    _STATE["last_error"] = f"{scope.upper()}: {msg}"


def _ok(scope: str, as_of: datetime) -> None:
    _FAILS.pop(scope.upper(), None)
    _STATE["last_ok"] = as_of.isoformat()
    if not _FAILS:
        _STATE["last_error"] = None


def cooldown_s(scope: str) -> float:
    n = max((_FAILS.get(scope.upper()) or {}).get("fails", 0), 1)
    return min(30.0 * 2 ** (n - 1), 900.0)


def cooling_down(scope: str, now: float | None = None) -> bool:
    st = _FAILS.get(scope.upper())
    return bool(st and st["failed_at"] and (now or _time.time()) - st["failed_at"] < cooldown_s(scope))


# ---------------------------------------------------------------- pure helpers (unit tested)

@dataclass(frozen=True)
class OptionSpec:
    """One option contract to quote, before it becomes a models.Contract."""
    root: str
    expiry: date
    strike: float
    right: str                    # C | P
    trading_class: str
    exchange: str
    multiplier: int = 100

    @property
    def symbol(self) -> str:
        return occ_symbol(self.root, self.expiry, self.right, self.strike)

    @property
    def type(self) -> str:
        return "call" if self.right == "C" else "put"

    @property
    def settlement(self) -> str:
        return config.ROOT_SETTLEMENT.get(self.root, "PM")


def occ_symbol(root: str, expiry: date, right: str, strike: float) -> str:
    """OCC-style symbol, the join key for OCC open interest (SPXW261229C07000000)."""
    return f"{root}{expiry:%y%m%d}{right}{round(strike * 1000):08d}"


def _num(v) -> float | None:
    """A usable IBKR number, or None. IBKR marks missing values with nan / -1 / huge sentinels."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f) or f < 0 or f >= 1e308:
        return None
    return f


def _pos(v) -> float | None:
    f = _num(v)
    return f if f is not None and f > 0 else None


def clean_quote(bid, ask) -> tuple[float | None, float | None]:
    """Sanitise a snapshot quote for IV solving: zero/negative/crossed sides become None.

    A one-sided quote keeps its good side for display; mid_usable() decides solvability."""
    b, a = _pos(bid), _pos(ask)
    if b is not None and a is not None and a < b:
        return None, None         # crossed snapshot: neither side can be trusted as a mid input
    return b, a


def select_contracts(specs: list[OptionSpec], spot: float, max_contracts: int) -> tuple[list[OptionSpec], int]:
    """Deterministic line-budget selection: round-robin by expiry, nearest strikes first within each.

    Round-robin (rather than nearest-expiry-first) keeps every expiry represented when the budget
    truncates, so the map's expiry picker never loses a whole expiry to the nearest one. Returns
    (selected, dropped)."""
    if len(specs) <= max_contracts:
        return sorted(specs, key=_spec_key), 0
    by_expiry: dict[date, list[OptionSpec]] = {}
    for s in specs:
        by_expiry.setdefault(s.expiry, []).append(s)
    queues = []
    for expiry in sorted(by_expiry):
        queues.append(sorted(by_expiry[expiry],
                             key=lambda s: (abs(s.strike - spot), s.strike, s.right, s.root)))
    picked: list[OptionSpec] = []
    while len(picked) < max_contracts and any(queues):
        for q in queues:
            if q and len(picked) < max_contracts:
                picked.append(q.pop(0))
    return sorted(picked, key=_spec_key), len(specs) - len(picked)


def _spec_key(s: OptionSpec):
    return (s.expiry, s.strike, s.right, s.root)


def batches(items: list, size: int):
    """Rotating snapshot batches: at most `size` concurrent market-data lines at a time."""
    for i in range(0, len(items), max(1, size)):
        yield items[i:i + max(1, size)]


def parse_liquid_hours(text: str | None, tz_name: str | None = None) -> dict[date, Session]:
    """Sessions from IBKR contractDetails liquidHours/tradingHours.

    Format: '20261221:0930-1600;20261222:0930-1600;20261225:CLOSED' with a separate
    timeZoneId such as 'America/New_York'. Only the regular (liquid) session is kept;
    split sessions keep the widest span. Times are stored as New York wall times, the
    calendar's convention, converting when IBKR reports another zone."""
    from zoneinfo import ZoneInfo
    sessions: dict[date, Session] = {}
    if not text:
        return sessions
    src_tz = NY
    if tz_name:
        try:
            src_tz = ZoneInfo(tz_name)
        except Exception:  # noqa: BLE001 - unknown zone: fall back to New York rather than fail
            src_tz = NY
    for part in str(text).split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        day_s, _, spans = part.partition(":")
        try:
            d = date(int(day_s[:4]), int(day_s[4:6]), int(day_s[6:8]))
        except (ValueError, IndexError):
            continue
        if spans.strip().upper() == "CLOSED":
            continue
        opens, closes = [], []
        for span in spans.split(","):
            if "-" not in span:
                continue
            a, _, b = span.partition("-")
            try:
                o = time(int(a[:2]), int(a[2:4]))
                c = time(23, 59) if b.strip() == "2400" else time(int(b[:2]), int(b[2:4]))
            except (ValueError, IndexError):
                continue
            if src_tz is not NY:
                o = datetime.combine(d, o, src_tz).astimezone(NY).time()
                c = datetime.combine(d, c, src_tz).astimezone(NY).time()
            opens.append(o)
            closes.append(c)
        if opens and closes:
            sessions[d] = Session(d, min(opens), max(closes))
    return sessions


def calendar_from_liquid_hours(text: str | None, tz_name: str | None, around: date) -> TradingCalendar:
    """Exchange calendar: IBKR liquid hours where known, weekdays elsewhere (labeled in provenance).

    IBKR only publishes a short forward window, so past sessions (the OI date, last close) come
    from the weekday fallback merged underneath; IBKR's own sessions win where they overlap."""
    base = TradingCalendar.weekdays(around - timedelta(days=120), around + timedelta(days=30))
    known = parse_liquid_hours(text, tz_name)
    if not known:
        return base
    sessions = {**base.sessions, **known}
    # A CLOSED day inside the IBKR window is a holiday the weekday fallback would invent: drop it.
    if text:
        for part in str(text).split(";"):
            day_s, _, spans = part.strip().partition(":")
            if spans.strip().upper() == "CLOSED" and len(day_s) == 8 and day_s.isdigit():
                sessions.pop(date(int(day_s[:4]), int(day_s[4:6]), int(day_s[6:8])), None)
    cal = TradingCalendar(sessions, "ibkr", (around - timedelta(days=120), around + timedelta(days=30)))
    return cal


# ---------------------------------------------------------------- client (ib_async, dedicated loop thread)

class _Loop:
    """One asyncio loop on its own thread: ib_async is async, the API is sync/threaded."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="gexlab-ibkr", daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout)


_LOOP: _Loop | None = None
_IB = None
_IB_SETTINGS: IbkrSettings | None = None


def _loop() -> _Loop:
    global _LOOP
    if _LOOP is None:
        _LOOP = _Loop()
    return _LOOP


async def _connect(settings: IbkrSettings):
    """Connect (or reuse) the read-only session. Reconnects after a Gateway restart/drop."""
    global _IB, _IB_SETTINGS
    from ib_async import IB, StartupFetch
    if _IB is not None and _IB_SETTINGS == settings and _IB.isConnected():
        return _IB
    if _IB is not None:
        try:
            _IB.disconnect()
        except Exception:  # noqa: BLE001
            pass
        _IB = None
    ib = IB()
    # readonly=True + StartupFetch(0): no orders, positions, executions or account data are requested.
    await ib.connectAsync(settings.host, settings.port, clientId=settings.client_id,
                          timeout=settings.connect_timeout_s, readonly=True,
                          fetchFields=StartupFetch(0))
    ib.reqMarketDataType(settings.market_data_type)
    _IB, _IB_SETTINGS = ib, settings
    return ib


def _drop_connection() -> None:
    global _IB, _IB_SETTINGS
    if _IB is not None:
        try:
            _IB.disconnect()
        except Exception:  # noqa: BLE001
            pass
    _IB, _IB_SETTINGS = None, None


def _underlying_contract(ticker: str):
    from ib_async import Index, Stock
    ticker = ticker.upper()
    if ticker in INDEX_EXCHANGE:
        return Index(ticker, INDEX_EXCHANGE[ticker], "USD")
    return Stock(ticker, "SMART", "USD")


def _option_contract(spec: OptionSpec):
    from ib_async import Option
    return Option(_underlying_symbol(spec), spec.expiry.strftime("%Y%m%d"), spec.strike, spec.right,
                  spec.exchange, str(spec.multiplier), "USD", tradingClass=spec.trading_class)


def _underlying_symbol(spec: OptionSpec) -> str:
    # SPX/SPXW and NDX/NDXP options carry the index symbol with the root as trading class;
    # equity/ETF options carry the stock symbol, which equals the root for standard series.
    for index, roots in INDEX_ROOTS.items():
        if spec.root in roots:
            return index
    return spec.root


def _ticker_snapshot(t, received: datetime) -> dict:
    """Normalise an ib_async Ticker into plain numbers (the shape tests and mapping use)."""
    greeks = getattr(t, "modelGreeks", None)
    model_iv = _pos(getattr(greeks, "impliedVol", None)) or _pos(getattr(t, "impliedVolatility", None))
    contract = getattr(t, "contract", None)
    right = getattr(contract, "right", "") or ""
    volume = _num(getattr(t, "callVolume" if right == "C" else "putVolume", None))
    if volume is None:
        volume = _num(getattr(t, "volume", None))
    oi = _num(getattr(t, "callOpenInterest" if right == "C" else "putOpenInterest", None))
    if oi is None:
        oi = _num(getattr(t, "openInterest", None))
    qts = getattr(t, "time", None) or getattr(t, "lastTimestamp", None)
    if qts is not None and qts.tzinfo is None:
        qts = qts.replace(tzinfo=UTC)
    mdt = getattr(t, "marketDataType", None)
    return {"bid": _pos(getattr(t, "bid", None)), "ask": _pos(getattr(t, "ask", None)),
            "last": _pos(getattr(t, "last", None)), "close": _pos(getattr(t, "close", None)),
            "volume": int(volume) if volume is not None else None,
            "open_interest": int(oi) if oi is not None else None,
            "model_iv": model_iv, "quote_ts": qts, "received": received,
            "market_data_type": int(mdt) if mdt is not None else None}


async def _snapshots(ib, contracts: list, settings: IbkrSettings) -> list[dict]:
    """One rotating batch: subscribe, let it fill, read, cancel every line."""
    tickers = [ib.reqMktData(c, GENERIC_TICKS, snapshot=True) for c in contracts]
    try:
        await asyncio.sleep(settings.snapshot_wait_s)
        received = datetime.now(UTC)
        return [_ticker_snapshot(t, received) for t in tickers]
    finally:
        for c in contracts:
            try:
                ib.cancelMktData(c)
            except Exception:  # noqa: BLE001 - cancelling is best-effort; the snapshot already ended
                pass


async def _fetch_chain_async(ticker: str, as_of: datetime, cal: TradingCalendar | None,
                             settings: IbkrSettings, client=None) -> Chain:
    """The async core. `client` is a test double with the same small surface as the real session:
    connect/underlying/sec_def_params/snapshots/historical. Production passes None."""
    if client is not None:
        return await _fetch_with_client(ticker, as_of, cal, settings, client)
    ib = await _connect(settings)
    return await _fetch_with_client(ticker, as_of, cal, settings, _RealClient(ib, settings))


class _RealClient:
    """Thin async adapter over ib_async; the only place ib_async objects are touched."""

    def __init__(self, ib, settings: IbkrSettings):
        self.ib, self.settings = ib, settings
        self.requests = 0

    async def underlying(self, ticker: str):
        contract = _underlying_contract(ticker)
        qualified = await self.ib.qualifyContractsAsync(contract)
        self.requests += 1
        if not qualified or qualified[0] is None:
            raise SourceError(f"IBKR does not know the underlying {ticker}")
        return qualified[0]

    async def sec_def_params(self, ticker: str, underlying) -> list[dict]:
        sec_type = "IND" if ticker in INDEX_EXCHANGE else "STK"
        rows = await self.ib.reqSecDefOptParamsAsync(ticker, "", sec_type, underlying.conId)
        self.requests += 1
        return [{"exchange": r.exchange, "trading_class": r.tradingClass, "multiplier": r.multiplier,
                 "expirations": sorted(r.expirations), "strikes": sorted(r.strikes)} for r in rows]

    async def snapshots(self, specs: list[OptionSpec]) -> list[dict]:
        out: list[dict] = []
        for batch in batches(specs, self.settings.max_lines):
            contracts = [_option_contract(s) for s in batch]
            out.extend(await _snapshots(self.ib, contracts, self.settings))
            self.requests += len(batch)
        return out

    async def underlying_snapshot(self, underlying) -> dict:
        rows = await _snapshots(self.ib, [underlying], self.settings)
        self.requests += 1
        return rows[0]

    async def historical(self, ticker: str, duration: str, bar_size: str, what: str,
                         end: datetime | None = None) -> list[dict]:
        underlying = await self.underlying(ticker)
        bars = await self.ib.reqHistoricalDataAsync(
            underlying, end, duration, bar_size, what, True, formatDate=1,
            timeout=self.settings.request_timeout_s)
        self.requests += 1
        return [_bar_row(b) for b in bars]

    async def contract_details(self, ticker: str) -> dict:
        underlying = await self.underlying(ticker)
        rows = await self.ib.reqContractDetailsAsync(underlying)
        self.requests += 1
        if not rows:
            raise SourceError(f"IBKR returned no contract details for {ticker}")
        d = rows[0]
        return {"liquid_hours": getattr(d, "liquidHours", None),
                "trading_hours": getattr(d, "tradingHours", None),
                "time_zone": getattr(d, "timeZoneId", None)}

    async def search(self, query: str) -> list[dict]:
        rows = await self.ib.reqMatchingSymbolsAsync(query)
        self.requests += 1
        out = []
        for r in rows or []:
            c = getattr(r, "contract", None)
            if c is not None and getattr(c, "secType", "") in ("STK", "IND"):
                out.append({"symbol": c.symbol, "name": getattr(r, "description", "") or "",
                            "source": "ibkr"})
        return out


def _bar_row(b) -> dict:
    d = getattr(b, "date", None)
    if isinstance(d, datetime):
        ts = d if d.tzinfo else d.replace(tzinfo=UTC)
        t = ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        t = f"{d}T04:00:00Z" if d else None
    return {"t": t, "o": _pos(getattr(b, "open", None)), "h": _pos(getattr(b, "high", None)),
            "l": _pos(getattr(b, "low", None)), "c": _pos(getattr(b, "close", None)),
            "v": _num(getattr(b, "volume", None)), "vw": _pos(getattr(b, "average", None))}


def _candidate_specs(ticker: str, params: list[dict], spot: float, today: date,
                     settings: IbkrSettings) -> list[OptionSpec]:
    """Every listed contract in the window/band, from reqSecDefOptParams output."""
    last = today + timedelta(days=settings.window_days)
    lo, hi = spot * (1 - settings.strike_band), spot * (1 + settings.strike_band)
    allowed_roots = INDEX_ROOTS.get(ticker)
    # Prefer SMART for equities and the home exchange for indexes when a class is listed twice.
    pref = {"SMART": 0, INDEX_EXCHANGE.get(ticker, ""): 0}
    best: dict[str, dict] = {}
    for row in params:
        root = str(row.get("trading_class") or "").upper()
        if not root:
            continue
        if allowed_roots is not None and root not in allowed_roots:
            continue
        if allowed_roots is None and root != ticker:
            continue                      # adjusted/non-standard series are skipped, as in Schwab
        rank = pref.get(str(row.get("exchange") or "").upper(), 1)
        if root not in best or rank < best[root][0]:
            best[root] = (rank, row)
    specs: list[OptionSpec] = []
    for root, (_, row) in sorted(best.items()):
        try:
            multiplier = int(float(row.get("multiplier") or 100))
        except (TypeError, ValueError):
            multiplier = 100
        if multiplier != 100:
            continue                      # mini/adjusted multipliers would break the GEX units
        exchange = str(row.get("exchange") or "SMART").upper()
        expiries = []
        for e in row.get("expirations") or []:
            try:
                d = datetime.strptime(str(e)[:8], "%Y%m%d").date()
            except ValueError:
                continue
            if today <= d <= last:
                expiries.append(d)
        strikes = [float(k) for k in (row.get("strikes") or []) if lo <= float(k) <= hi]
        for expiry in expiries:
            for strike in strikes:
                for right in ("C", "P"):
                    specs.append(OptionSpec(root, expiry, strike, right, root, exchange, multiplier))
    return specs


async def _fetch_with_client(ticker: str, as_of: datetime, cal: TradingCalendar | None,
                             settings: IbkrSettings, client) -> Chain:
    from gexlab.sources.alpaca import mid_usable, pair_iv_from_otm

    ticker = ticker.upper()
    warnings: list[str] = []
    in_session = bool(cal is None or cal.market_open(as_of))
    underlying = await client.underlying(ticker)
    snap = await client.underlying_snapshot(underlying)
    spot, spot_basis = _spot_from_snapshot(snap, as_of, cal, in_session)
    if spot is None and not in_session:
        # Closed market and no close in the snapshot: last daily bar close (never extended hours).
        bars = await client.historical(ticker, "5 D", "1 day", "TRADES", end=as_of)
        closes = [b for b in bars if b.get("c")]
        if closes:
            close_dt = cal.last_close(as_of) if cal is not None else as_of
            spot, spot_basis = Spot(closes[-1]["c"], close_dt, "ibkr", basis="regular_close"), "regular_close"
    if spot is None:
        raise SourceError(f"IBKR returned no {ticker} spot price (check market-data subscriptions)")
    if snap.get("market_data_type") not in (None, 1):
        warnings.append(f"IBKR market data type is {snap['market_data_type']} (not live): "
                        "check your IBKR market-data subscriptions.")
    params = await client.sec_def_params(ticker, underlying)
    today = ny_today(as_of)
    specs = _candidate_specs(ticker, params, spot.price, today, settings)
    if not specs:
        raise SourceError(f"IBKR lists no {ticker} options in the 0 to {settings.window_days} day window "
                          f"within {settings.strike_band:.0%} of spot")
    selected, dropped = select_contracts(specs, spot.price, settings.max_contracts)
    if dropped:
        warnings.append(f"IBKR line budget: quoted {len(selected)} of {len(specs)} contracts "
                        f"(nearest strikes per expiry); raise IBKR_MAX_CONTRACTS for the full chain.")
    quotes = await client.snapshots(selected)
    if len(quotes) != len(selected):
        raise SourceError("IBKR snapshot batch returned a different contract count than requested")
    t_ref = valuation_time(cal, as_of, spot.ts if in_session else None)
    contracts: list[Contract] = []
    n_model = n_unknown_time = 0
    for spec, q in zip(selected, quotes):
        bid, ask = clean_quote(q.get("bid"), q.get("ask"))
        qts = q.get("quote_ts") or q.get("received")
        if q.get("quote_ts") is None:
            n_unknown_time += 1
        c = Contract(symbol=spec.symbol, root=spec.root, expiry=spec.expiry, settlement=spec.settlement,
                     strike=spec.strike, type=spec.type, multiplier=spec.multiplier,
                     oi=q.get("open_interest"), oi_source="ibkr" if q.get("open_interest") is not None else None,
                     bid=bid, ask=ask, quote_ts=qts, volume=q.get("volume"))
        _solve_iv(c, q, spot, t_ref, cal, in_session)
        if c.iv_source == "ibkr_model":
            n_model += 1
        c.iv_own, c.iv_own_source = c.iv, c.iv_source
        c.iv_ts = qts if c.iv is not None else None
        contracts.append(c)
    pair_iv_from_otm(contracts, spot.price)
    if n_model:
        warnings.append(f"{n_model} contracts use IBKR model IV because their bid/ask mid was unusable.")
    if n_unknown_time:
        warnings.append(f"{n_unknown_time} contracts carry no IBKR quote timestamp; the snapshot receipt "
                        "time is used as their quote time.")
    oi_info = apply_occ_oi(ticker, contracts, as_of, cal)
    if oi_info.get("fallback_reason"):
        warnings.append(f"{oi_info['label']}: OCC open interest not used ({oi_info['fallback_reason']}).")
    oi_dates = Counter(c.oi_date for c in contracts if c.oi_date)
    raw = json.dumps({"spot": spot.price, "quotes": [
        {"s": s.symbol, "b": q.get("bid"), "a": q.get("ask"), "v": q.get("volume"),
         "oi": q.get("open_interest")} for s, q in zip(selected, quotes)]},
        sort_keys=True, separators=(",", ":")).encode()
    return Chain(ticker=ticker, as_of=as_of, spot=spot, feed="ibkr", contracts=contracts,
                 oi_date=max(oi_dates) if oi_dates else None,
                 source_ts=max((c.quote_ts for c in contracts if c.quote_ts), default=spot.ts),
                 complete=dropped == 0, raw_hash=hashlib.sha256(raw).hexdigest(),
                 warnings=warnings, requests=getattr(client, "requests", 0),
                 valuation_ts=t_ref, oi_source=oi_info.get("source"), oi_info=oi_info)


def _spot_from_snapshot(snap: dict, as_of: datetime, cal: TradingCalendar | None,
                        in_session: bool) -> tuple[Spot | None, str | None]:
    if in_session:
        price = snap.get("last")
        if price is None and snap.get("bid") and snap.get("ask"):
            price = 0.5 * (snap["bid"] + snap["ask"])
        if price:
            return Spot(price, snap.get("quote_ts") or snap.get("received") or as_of, "ibkr"), "last_trade"
        return None, None
    price = snap.get("close") or snap.get("last")
    if price:
        close_dt = cal.last_close(as_of) if cal is not None else as_of
        return Spot(price, close_dt, "ibkr", basis="regular_close"), "regular_close"
    return None, None


def _solve_iv(c: Contract, q: dict, spot: Spot, t_ref: datetime, cal: TradingCalendar | None,
              in_session: bool) -> None:
    """IV policy identical to the OPRA path: solve from the mid, vendor IV only as fallback.

    A quote stamped far from the spot (or after receipt) is never solved against that spot."""
    from gexlab.sources.alpaca import mid_usable
    received = q.get("received")
    qts = c.quote_ts
    aligned = True
    if qts is not None and spot.ts is not None:
        lag = (qts - spot.ts).total_seconds()
        after = config.QUOTE_SPOT_MAX_SKEW_S if in_session else config.CLOSED_QUOTE_AFTER_CLOSE_S
        aligned = -config.QUOTE_SPOT_MAX_SKEW_S <= lag <= after
    if received is not None and qts is not None and (qts - received).total_seconds() > config.CLOCK_SKEW_S:
        aligned = False
    if mid_usable(c.bid, c.ask) and aligned:
        T = time_to_expiry(min(qts or t_ref, t_ref) if in_session else t_ref, c.expiry, c.settlement, cal)
        iv = implied_volatility(0.5 * (c.bid + c.ask), spot.price, c.strike, T, 0.0, c.type)
        if iv_ok(iv):
            c.iv, c.iv_source, c.invalid_reason = iv, "solved_mid", None
            return
        c.invalid_reason = "iv_solve_failed"
    elif not mid_usable(c.bid, c.ask):
        c.invalid_reason = "mid_unusable" if (c.bid or c.ask) else "no_quote"
    else:
        c.invalid_reason = "quote_spot_misaligned"
    model_iv = q.get("model_iv")
    if model_iv is not None and iv_ok(model_iv):
        c.iv, c.iv_source, c.invalid_reason = float(model_iv), "ibkr_model", None


def apply_occ_oi(ticker: str, contracts: list[Contract], as_of: datetime,
                 cal: TradingCalendar | None, fetch=None) -> dict:
    """OCC prior-session open interest over IBKR quotes, joined by OCC symbol.

    Same source and methodology as the Alpaca path (sources/occ.py); only the fallback
    provenance differs (IBKR's own open interest instead of Alpaca's). Never raises."""
    from gexlab.sources import occ as occ_mod
    from gexlab.sources.cboe import _fmt_day

    def _ibkr_info(reason: str | None) -> dict:
        dates = [c.oi_date for c in contracts if c.oi is not None and c.oi_date]
        d = max(dates) if dates else None
        for c in contracts:
            if c.oi is not None:
                c.oi_source = "ibkr"
        return {"source": "ibkr", "basis": "reported", "label": f"OI: IBKR ({_fmt_day(d)})",
                "oi_date": d, "alpaca_oi_date": None, "fallback_reason": reason,
                "matched": 0, "total": len(contracts), "differ_frac": None, "payload_ts": None,
                "mixed": False, "oi_date_min": min(dates) if dates else None, "oi_dates": {}}

    # Date IBKR's own OI as the prior session (it is not intraday-live either).
    inferred = None
    if cal is not None:
        try:
            inferred = cal.prev_session(cal.latest_session_on_or_before(ny_today(as_of))).isoformat()
        except (ValueError, KeyError, IndexError):
            inferred = None
    for c in contracts:
        if c.oi is not None and not c.oi_date:
            c.oi_date, c.oi_basis = inferred, "reported"
    if config.OI_SOURCE != "occ":
        return _ibkr_info(None)
    try:
        text, fetched = fetch(ticker) if fetch is not None else occ_mod.fetch_series(ticker)
    except RuntimeError as e:
        return _ibkr_info(f"OCC unavailable ({e})")
    occ_oi = occ_mod.parse_series(text)
    matched = [c for c in contracts if c.symbol in occ_oi]
    held = [c for c in contracts if c.oi]
    held_matched = sum(1 for c in held if c.symbol in occ_oi)
    if not matched or (held and held_matched < config.OCC_OI_MIN_MATCH * len(held)):
        return _ibkr_info(f"OCC lists {held_matched} of the {len(held)} contracts with open interest")
    oi_date = occ_mod.oi_date_for(cal, fetched, as_of) or inferred
    for c in contracts:
        if c.symbol in occ_oi:
            c.oi, c.oi_date, c.oi_basis, c.oi_source = occ_oi[c.symbol], oi_date, "reported", "occ"
        elif c.oi is not None:
            c.oi_source = "ibkr"
    mixed = len(matched) < len(contracts)
    label = f"OI: OCC ({_fmt_day(oi_date)}, prior session)"
    if mixed:
        label += f" + IBKR on {len(contracts) - len(matched)} contracts"
    dates = [c.oi_date for c in contracts if c.oi is not None and c.oi_date]
    return {"source": "occ", "basis": "inferred", "label": label, "oi_date": oi_date,
            "alpaca_oi_date": None, "fallback_reason": None, "matched": len(matched),
            "total": len(contracts), "differ_frac": None, "payload_ts": fetched.isoformat(),
            "mixed": mixed, "oi_date_min": min(dates) if dates else None,
            "oi_dates": dict(Counter(dates))}


# ---------------------------------------------------------------- sync entry points

def _run(coro, settings: IbkrSettings, scope: str):
    """Run a coroutine on the IBKR loop with a hard timeout; failures become SourceError + cooldown."""
    if cooling_down(scope):
        raise SourceError(_FAILS[scope.upper()]["last_error"] or "IBKR is cooling down after a failure")
    try:
        return _loop().run(coro, timeout=settings.request_timeout_s + settings.connect_timeout_s + 30)
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001 - connection refused, timeout, pacing: one plain message
        _drop_connection()
        msg = (f"IBKR request failed ({type(e).__name__}): is TWS/IB Gateway running at "
               f"{settings.host}:{settings.port} with the API enabled?")
        _fail(scope, msg)
        raise SourceError(msg) from None


def fetch_chain(ticker: str, as_of: datetime, cal: TradingCalendar | None,
                settings: IbkrSettings | None = None, client=None) -> Chain:
    """One 0-7 day chain from IBKR. Serialized: market-data lines are one shared budget."""
    settings = settings or load_settings()
    if not installed() and client is None:
        raise SourceError("The ib_async package is missing: run setup again")
    with _LOCK:
        try:
            ch = _run(_fetch_chain_async(ticker, as_of, cal, settings, client), settings, ticker)
        except SourceError as e:
            _fail(ticker, str(e))
            raise
    _ok(ticker, as_of)
    return ch


def minute_bars(ticker: str, day: date, settings: IbkrSettings | None = None, client=None) -> list[dict]:
    """Today's 1-minute candles [{t, o, h, l, c}] for the heat views (regular session)."""
    settings = settings or load_settings()

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        end = datetime.combine(day + timedelta(days=1), time.min, NY).astimezone(UTC)
        rows = await c.historical(ticker.upper(), "2 D", "1 min", "TRADES", end=end)
        out = []
        for b in rows:
            t = _parse_bar_time(b.get("t"))
            vals = [b.get(k) for k in ("o", "h", "l", "c")]
            if t is not None and t.astimezone(NY).date() == day and all(v and v > 0 for v in vals):
                out.append({"t": t, "o": vals[0], "h": vals[1], "l": vals[2], "c": vals[3]})
        return out

    with _LOCK:
        return _run(_go(), settings, f"{ticker} bars")


def daily_bars(symbol: str, start: date, end: date, adjustment: str = "raw",
               settings: IbkrSettings | None = None, client=None) -> list[dict]:
    """Daily bars in Alpaca's shape ({t, o, h, l, c, v, vw}) for ADV/ATR.

    vw is IBKR's bar average (its VWAP). adjustment='split' maps to ADJUSTED_LAST, which also
    adjusts dividends (IBKR has no split-only series); the ATR difference is negligible and the
    source label says ibkr_daily."""
    settings = settings or load_settings()
    what = "ADJUSTED_LAST" if adjustment == "split" else "TRADES"
    days = max((end - start).days + 2, 7)
    duration = f"{days} D" if days <= 365 else f"{math.ceil(days / 365)} Y"

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        end_dt = datetime.combine(end + timedelta(days=1), time.min, NY).astimezone(UTC)
        rows = await c.historical(symbol.upper(), duration, "1 day", what, end=end_dt)
        return [b for b in rows if b.get("t") and start.isoformat() <= str(b["t"])[:10] <= end.isoformat()]

    with _LOCK:
        return _run(_go(), settings, f"{symbol} daily")


def calendar(around: date | None = None, settings: IbkrSettings | None = None,
             client=None) -> TradingCalendar:
    """Exchange calendar from IBKR liquid hours for SPY (merged over the weekday fallback)."""
    settings = settings or load_settings()
    around = around or date.today()

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        return await c.contract_details("SPY")

    with _LOCK:
        details = _run(_go(), settings, "calendar")
    cal = calendar_from_liquid_hours(details.get("liquid_hours") or details.get("trading_hours"),
                                     details.get("time_zone"), around)
    cal.fetched_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return cal


def latest_trade(ticker: str, settings: IbkrSettings | None = None, client=None) -> Spot:
    settings = settings or load_settings()

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        underlying = await c.underlying(ticker.upper())
        snap = await c.underlying_snapshot(underlying)
        price = snap.get("last") or (0.5 * (snap["bid"] + snap["ask"])
                                      if snap.get("bid") and snap.get("ask") else None)
        if not price:
            raise SourceError(f"IBKR returned no latest price for {ticker}")
        return Spot(price, snap.get("quote_ts") or snap.get("received") or datetime.now(UTC), "ibkr")

    with _LOCK:
        return _run(_go(), settings, ticker)


def trade_at(ticker: str, at: datetime, lookback_s: float,
             settings: IbkrSettings | None = None, client=None) -> Spot | None:
    """Last 1-minute bar close at or before `at` (Futures view ETF/index ratio pairing)."""
    settings = settings or load_settings()

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        rows = await c.historical(ticker.upper(), "1 D", "1 min", "TRADES", end=at)
        best = None
        for b in rows:
            t = _parse_bar_time(b.get("t"))
            if t is not None and b.get("c") and t <= at and (at - t).total_seconds() <= lookback_s + 60:
                best = Spot(b["c"], t, "ibkr")
        return best

    with _LOCK:
        return _run(_go(), settings, ticker)


def quarterly_quotes(index: str, expiry: date, lo: float, hi: float, as_of: datetime,
                     cal: TradingCalendar | None, settings: IbkrSettings | None = None,
                     client=None) -> tuple[Spot, dict]:
    """Futures view: index level + AM quarterly option bid/ask in Alpaca snapshot shape."""
    settings = settings or load_settings()
    root = config.FUTURES[index]["option_root"]

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        underlying = await c.underlying(index)
        snap = await c.underlying_snapshot(underlying)
        spot, _ = _spot_from_snapshot(snap, as_of, cal, bool(cal is None or cal.market_open(as_of)))
        if spot is None:
            raise SourceError(f"IBKR returned no {index} level")
        params = await c.sec_def_params(index, underlying)
        specs = []
        for row in params:
            if str(row.get("trading_class") or "").upper() != root:
                continue
            for k in row.get("strikes") or []:
                if lo <= float(k) <= hi:
                    for right in ("C", "P"):
                        specs.append(OptionSpec(root, expiry, float(k), right, root,
                                                str(row.get("exchange") or "SMART").upper(), 100))
        selected, _dropped = select_contracts(specs, spot.price, settings.max_contracts)
        quotes = await c.snapshots(selected)
        snaps = {}
        for spec, q in zip(selected, quotes):
            bid, ask = clean_quote(q.get("bid"), q.get("ask"))
            if bid is not None and ask is not None:
                snaps[spec.symbol] = {"latestQuote": {"bp": bid, "ap": ask}}
        return spot, snaps

    with _LOCK:
        return _run(_go(), settings, f"{index} futures")


def search_symbols(query: str, settings: IbkrSettings | None = None, client=None) -> list[dict]:
    settings = settings or load_settings()

    async def _go():
        c = client or _RealClient(await _connect(settings), settings)
        return await c.search(query)

    with _LOCK:
        return _run(_go(), settings, "search")


def _parse_bar_time(s) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
