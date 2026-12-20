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
  * Option contracts are listed per expiry and trading class with one
    contract-details request each (so every quoted contract really exists and
    carries its conId), cached for LISTING_TTL_S.
  * Spot, option bid/ask and today's option volume come from short streaming
    subscriptions (IBKR refuses generic ticks on snapshot requests: error 321).
    Each batch is bounded by IBKR_MAX_LINES, read as soon as every line has a
    quote (at most IBKR_SNAPSHOT_WAIT_S) and cancelled, so a chain never holds
    more market-data lines than the configured budget.
  * Market data type 2 (frozen) by default: live while the market is open, the
    closing quotes when it is closed. Frozen quotes are stamped with the last
    close, the time they describe.
  * IV is solved from the bid/ask mid exactly like the OPRA path; IBKR's model
    IV is only a fallback when the mid is unusable, and is labeled ibkr_model.
  * Open interest is OCC prior-session (sources/occ.py), joined by OCC symbol.
    IBKR does not send open interest for individual option contracts (verified
    live 2026-12-20), so there is no vendor fallback: without OCC the chain
    carries no open interest and the map says so.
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
from datetime import date, datetime, time, timedelta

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

CHAIN_QUOTE_BUDGET_S = 600.0     # outer bound on quoting one chain (all batches, both passes)
BATCH_HARD_CAP_S = 30.0          # most one quote batch waits, however slow the link
LISTING_TTL_S = 1800              # listed option contracts per (class, expiry) are re-read every 30 min

_STATE: dict = {"last_error": None, "last_ok": None}
_FAILS: dict[str, dict] = {}
# Market-data lines are one shared budget: only the calls that open lines (chains, latest price,
# Futures quotes) take this lock. Historical bars, contract details and symbol search do not hold
# lines, so they never queue behind a chain refresh.
_LINES_LOCK = threading.Lock()
_LISTINGS: dict = {}              # (trading class, exchange, expiry) -> (fetched_at, [listed contract dicts])


# ---------------------------------------------------------------- settings

@dataclass(frozen=True)
class IbkrSettings:
    host: str = "127.0.0.1"
    port: int = 7497              # TWS paper. TWS live 7496, Gateway paper 4002, Gateway live 4001.
    client_id: int = 17           # must be unique among API clients on the same TWS/Gateway
    market_data_type: int = 2     # 1 live, 2 frozen (live when open, closing quotes when closed), 3/4 delayed
    max_lines: int = 90           # concurrent market-data lines per batch (account line budget)
    max_contracts: int = 600      # cap on contracts quoted per refresh; the core band below is always quoted
    core_band: float = 0.07       # every listed strike within this fraction of spot is quoted, whatever the cap
    strike_band: float = config.FETCH_STRIKE_BAND
    window_days: int = config.WINDOW_DAYS
    snapshot_wait_s: float = 4.0  # a batch ends once no new line has quoted for this long (or all have)
    connect_timeout_s: float = 10.0
    request_timeout_s: float = 60.0
    readonly: bool = True         # always True; see load_settings

    def __repr__(self) -> str:    # no secrets exist, but keep the shape of the other sources
        return (f"IbkrSettings(host={self.host!r}, port={self.port}, client_id={self.client_id}, "
                f"market_data_type={self.market_data_type}, max_lines={self.max_lines}, "
                f"max_contracts={self.max_contracts}, core_band={self.core_band}, readonly=True)")


def _raw_env() -> dict:
    """Environment first, then this project's .env (read into a dict, never into os.environ)."""
    own = dotenv_values(PROJECT_ENV) if PROJECT_ENV.is_file() else {}
    keys = ("IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID", "IBKR_MARKET_DATA_TYPE", "IBKR_MAX_LINES",
            "IBKR_MAX_CONTRACTS", "IBKR_CORE_BAND", "IBKR_STRIKE_BAND", "IBKR_WINDOW_DAYS", "IBKR_SNAPSHOT_WAIT_S",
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
        market_data_type=_int("IBKR_MARKET_DATA_TYPE", 2, 1, 4),
        max_lines=_int("IBKR_MAX_LINES", 90, 1, 1000),
        max_contracts=_int("IBKR_MAX_CONTRACTS", 600, 10, 10000),
        core_band=_float("IBKR_CORE_BAND", 0.07, 0.0, 1.0),
        strike_band=_float("IBKR_STRIKE_BAND", config.FETCH_STRIKE_BAND, 0.01, 1.0),
        window_days=_int("IBKR_WINDOW_DAYS", config.WINDOW_DAYS, 0, 60),
        snapshot_wait_s=_float("IBKR_SNAPSHOT_WAIT_S", 4.0, 0.1, 30.0),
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


def _ok(scope: str, as_of: datetime | None = None) -> None:
    """A success clears that scope's failure; the panel shows the newest failure still standing."""
    _FAILS.pop(scope.upper(), None)
    _STATE["last_ok"] = (as_of or datetime.now(UTC)).isoformat()
    if _FAILS:
        k, st = max(_FAILS.items(), key=lambda kv: kv[1]["failed_at"])
        _STATE["last_error"] = f"{k}: {st['last_error']}"
    else:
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
    con_id: int = 0               # IBKR contract id from the listing; 0 only in hand-built specs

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


def select_contracts(specs: list[OptionSpec], spot: float, max_contracts: int,
                     core_band: float = 0.0) -> tuple[list[OptionSpec], int]:
    """Deterministic line-budget selection.

    Every contract within core_band of spot is always quoted, even past max_contracts (the walls
    and flip live there). The rest of the budget goes round-robin by expiry, nearest strikes
    first, so the map's expiry picker never loses a whole expiry to the nearest one. Returns
    (selected, dropped)."""
    if len(specs) <= max_contracts:
        return sorted(specs, key=_spec_key), 0
    lo, hi = spot * (1 - core_band), spot * (1 + core_band)
    core = [s for s in specs if core_band > 0 and lo <= s.strike <= hi]
    by_expiry: dict[date, list[OptionSpec]] = {}
    for s in specs:
        if not (core_band > 0 and lo <= s.strike <= hi):
            by_expiry.setdefault(s.expiry, []).append(s)
    queues = []
    for expiry in sorted(by_expiry):
        queues.append(sorted(by_expiry[expiry],
                             key=lambda s: (abs(s.strike - spot), s.strike, s.right, s.root)))
    picked: list[OptionSpec] = list(core)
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

    Current TWS/Gateway format (API server version 970+, seen live on 2026-12-20):
    '20261221:0930-20261221:1600;20261225:CLOSED'; the older '20261221:0930-1600' is also
    read. timeZoneId (e.g. 'US/Eastern') is separate. Only the regular (liquid) session is
    kept; split sessions keep the widest span. Times are stored as New York wall times, the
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
            a, b = a.strip(), b.strip()
            if ":" in b:                   # new format: the end carries its own date
                end_day_s, _, b = b.partition(":")
                if end_day_s != day_s:
                    continue               # overnight span: not a regular session
            try:
                if len(a) != 4 or len(b) != 4:
                    raise ValueError(span)
                o = time(int(a[:2]), int(a[2:4]))
                c = time(23, 59) if b == "2400" else time(int(b[:2]), int(b[2:4]))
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


def _closed_days(text: str | None) -> set[date]:
    out = set()
    for part in str(text or "").split(";"):
        day_s, _, spans = part.strip().partition(":")
        if spans.strip().upper() == "CLOSED" and len(day_s) == 8 and day_s.isdigit():
            out.add(date(int(day_s[:4]), int(day_s[4:6]), int(day_s[6:8])))
    return out


def _easter(y: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(y, month, (h + l - 7 * m + 114) % 31 + 1)


def _nth_weekday(y: int, month: int, weekday: int, n: int) -> date:
    d = date(y, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    if n > 0:
        return d + timedelta(weeks=n - 1)
    nxt = date(y + (month == 12), month % 12 + 1, 1)          # n < 0: last such weekday
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date | None:
    """NYSE observance: Saturday -> Friday, Sunday -> Monday. A Saturday New Year is not observed."""
    if d.weekday() == 5:
        return None if (d.month, d.day) == (1, 1) else d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_rules(y: int) -> tuple[set[date], dict[date, time]]:
    """NYSE full holidays and 1:00 pm early closes for year y, from the exchange's standing rules.

    Unscheduled closures (national days of mourning, emergencies) cannot be derived; IBKR's own
    liquid hours override these rules inside the window IBKR publishes."""
    fixed = [date(y, 1, 1), date(y, 6, 19), date(y, 7, 4), date(y, 12, 25)]
    holidays = {o for o in (_observed(d) for d in fixed) if o is not None}
    holidays |= {_nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), _easter(y) - timedelta(days=2),
                 _nth_weekday(y, 5, 0, -1), _nth_weekday(y, 9, 0, 1), _nth_weekday(y, 11, 3, 4)}
    early = {_nth_weekday(y, 11, 3, 4) + timedelta(days=1): time(13, 0)}   # day after Thanksgiving
    for d in (date(y, 7, 3), date(y, 12, 24)):                            # Independence Day eve, Christmas Eve
        if d.weekday() < 5 and d not in holidays:
            early[d] = time(13, 0)
    return holidays, early


def nyse_sessions(start: date, end: date) -> dict[date, Session]:
    rules = {y: nyse_rules(y) for y in range(start.year, end.year + 1)}
    out, d = {}, start
    while d <= end:
        holidays, early = rules[d.year]
        if d.weekday() < 5 and d not in holidays:
            out[d] = Session(d, time(9, 30), early.get(d, time(16, 0)))
        d += timedelta(days=1)
    return out


def calendar_from_liquid_hours(text: str | None, tz_name: str | None, around: date) -> TradingCalendar:
    """Exchange calendar: IBKR liquid hours where IBKR publishes them, NYSE rules elsewhere.

    IBKR publishes only about a week ahead, so the rest of the range (past sessions for the OI
    date and last close; the expiry window beyond IBKR's week) comes from the NYSE holiday and
    early-close rules, never from plain weekdays. Without any IBKR session the result is the
    labeled weekday fallback, which the app treats as degraded (no exchange calendar)."""
    start, end = around - timedelta(days=120), around + timedelta(days=30)
    known = parse_liquid_hours(text, tz_name)
    if not known:
        return TradingCalendar.weekdays(start, end)
    sessions = {**nyse_sessions(start, end), **known}
    for d in _closed_days(text):
        sessions.pop(d, None)         # IBKR says closed: wins over the rules (unscheduled closures)
    return TradingCalendar(sessions, "ibkr", (start, end))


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
        try:
            return fut.result(timeout=timeout)
        except BaseException:
            fut.cancel()              # a timed-out request must not keep running (and holding lines)
            raise

    def call(self, fn) -> None:
        """Run a plain function on the loop thread (ib_async objects are not thread-safe)."""
        self.loop.call_soon_threadsafe(fn)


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
    """Forget the session; the disconnect itself runs on the loop thread that owns it."""
    global _IB, _IB_SETTINGS
    ib, _IB, _IB_SETTINGS = _IB, None, None
    if ib is not None and _LOOP is not None:
        def _close():
            try:
                ib.disconnect()
            except Exception:  # noqa: BLE001
                pass
        _LOOP.call(_close)


def _underlying_contract(ticker: str):
    from ib_async import Index, Stock
    ticker = ticker.upper()
    if ticker in INDEX_EXCHANGE:
        return Index(ticker, INDEX_EXCHANGE[ticker], "USD")
    return Stock(ticker, "SMART", "USD")


def _option_contract(spec: OptionSpec):
    from ib_async import Option
    # The conId comes from the listing; ib_async cannot track a streaming line without it.
    return Option(_underlying_symbol(spec), spec.expiry.strftime("%Y%m%d"), spec.strike, spec.right,
                  spec.exchange, str(spec.multiplier), "USD", tradingClass=spec.trading_class,
                  conId=spec.con_id)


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


def _seen(v) -> bool:
    """IBKR sent this field (a value or its -1 'none' marker); ib_async starts every field at nan."""
    try:
        return v is not None and not math.isnan(float(v))
    except (TypeError, ValueError):
        return False


def _filled(t, option: bool) -> bool:
    if option:
        return _seen(getattr(t, "bid", None)) and _seen(getattr(t, "ask", None))
    return _seen(getattr(t, "last", None)) or _seen(getattr(t, "close", None))


async def _snapshots(ib, contracts: list, settings: IbkrSettings, generic: str = GENERIC_TICKS,
                     option: bool = True) -> list[dict]:
    """One rotating batch of short streaming subscriptions: subscribe, read once every line has
    its first quote (or after snapshot_wait_s), then cancel every line.

    Streaming rather than snapshot=True because IBKR refuses generic ticks (option volume,
    model IV) on snapshot requests with error 321."""
    tickers = [ib.reqMktData(c, generic, snapshot=False) for c in contracts]
    try:
        # Idle timeout, not a fixed wait: on a slow link the first quotes can take several seconds
        # (seen live: 30 lines filled at 2.6-6.7 s), and cancelling then would lose them all.
        loop = asyncio.get_running_loop()
        start = last_progress = loop.time()
        hard_stop = start + max(BATCH_HARD_CAP_S, settings.snapshot_wait_s)
        seen = 0
        while True:
            n = sum(1 for t in tickers if _filled(t, option))
            now = loop.time()
            if n == len(tickers):
                await asyncio.sleep(0.25)    # model IV/volume ticks trail the first quote slightly
                break
            if n > seen:
                seen, last_progress = n, now
            if now >= hard_stop or (now - last_progress >= settings.snapshot_wait_s
                                    and (seen or now - start >= 3 * settings.snapshot_wait_s)):
                break
            await asyncio.sleep(0.1)
        received = datetime.now(UTC)
        return [{**_ticker_snapshot(t, received), "filled": _filled(t, option)} for t in tickers]
    finally:
        for c in contracts:
            try:
                ib.cancelMktData(c)
            except Exception:  # noqa: BLE001 - cancelling is best-effort
                pass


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

    async def listed_options(self, ticker: str, trading_class: str, exchange: str, expiry: date) -> list[dict]:
        """Every listed contract of one class and expiry (strike, right, conId): one request."""
        from ib_async import Option
        tmpl = Option(ticker, expiry.strftime("%Y%m%d"), exchange=exchange, currency="USD",
                      tradingClass=trading_class)
        rows = await asyncio.wait_for(self.ib.reqContractDetailsAsync(tmpl), self.settings.request_timeout_s)
        self.requests += 1
        out = []
        for d in rows or []:
            c = d.contract
            out.append({"strike": float(c.strike), "right": c.right, "con_id": int(c.conId),
                        "multiplier": c.multiplier, "expiry": c.lastTradeDateOrContractMonth[:8]})
        return out

    async def snapshots(self, specs: list[OptionSpec]) -> list[dict]:
        out: list[dict] = []
        for batch in batches(specs, self.settings.max_lines):
            contracts = [_option_contract(s) for s in batch]
            out.extend(await _snapshots(self.ib, contracts, self.settings))
            self.requests += len(batch)
        # One retry for lines that never quoted (a whole batch can miss while a data farm wakes up
        # on a slow link; seen live 2026-12-20).
        missed = [i for i, q in enumerate(out) if not q.get("filled")]
        for batch in batches(missed, self.settings.max_lines):
            again = await _snapshots(self.ib, [_option_contract(specs[i]) for i in batch], self.settings)
            self.requests += len(batch)
            for i, q in zip(batch, again):
                if q.get("filled"):
                    out[i] = q
        return out

    async def underlying_snapshot(self, underlying) -> dict:
        rows = await _snapshots(self.ib, [underlying], self.settings, generic="", option=False)
        self.requests += 1
        return rows[0]

    async def historical(self, ticker: str, duration: str, bar_size: str, what: str,
                         end: datetime | None = None) -> list[dict]:
        underlying = await self.underlying(ticker)
        bars = await self.ib.reqHistoricalDataAsync(
            underlying, end or "", duration, bar_size, what, True, formatDate=2,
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
            c = getattr(r, "contract", None)      # ContractDescription: the name lives on the contract
            if (c is not None and getattr(c, "secType", "") in ("STK", "IND")
                    and getattr(c, "currency", "USD") in ("USD", "")
                    and "OPT" in (getattr(r, "derivativeSecTypes", None) or ["OPT"])):
                out.append({"symbol": c.symbol, "name": getattr(c, "description", "") or "",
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


def _option_classes(ticker: str, params: list[dict], today: date,
                    settings: IbkrSettings) -> list[tuple[str, str, list[date]]]:
    """(trading class, exchange, expiries in the window) for the standard roots, from
    reqSecDefOptParams. Its strike lists are a union over every expiry, so strikes are not taken
    from here: each expiry is listed separately (listed_options)."""
    last = today + timedelta(days=settings.window_days)
    allowed_roots = INDEX_ROOTS.get(ticker)
    # SMART first, then the index's home exchange, then anything else listing the class.
    pref = {"SMART": 0, INDEX_EXCHANGE.get(ticker, "SMART"): 1}
    best: dict[str, tuple] = {}
    for row in params:
        root = str(row.get("trading_class") or "").upper()
        if not root:
            continue
        if allowed_roots is not None and root not in allowed_roots:
            continue
        if allowed_roots is None and root != ticker:
            continue                      # adjusted/non-standard series are skipped, as in Schwab
        rank = pref.get(str(row.get("exchange") or "").upper(), 2)
        if root not in best or rank < best[root][0]:
            best[root] = (rank, row)
    out = []
    for root, (_, row) in sorted(best.items()):
        try:
            multiplier = int(float(row.get("multiplier") or 100))
        except (TypeError, ValueError):
            multiplier = 100
        if multiplier != 100:
            continue                      # mini/adjusted multipliers would break the GEX units
        expiries = []
        for e in row.get("expirations") or []:
            try:
                d = datetime.strptime(str(e)[:8], "%Y%m%d").date()
            except ValueError:
                continue
            if today <= d <= last:
                expiries.append(d)
        if expiries:
            out.append((root, str(row.get("exchange") or "SMART").upper(), sorted(expiries)))
    return out


async def _stage(name: str, aw):
    """Await one IBKR step; a timeout names the step instead of blaming the Gateway."""
    try:
        return await aw
    except (asyncio.TimeoutError, TimeoutError):
        raise SourceError(f"IBKR timed out while {name}: the Gateway is up, but its link to IBKR "
                          "is slow or dropping (check the network, or retry)") from None


async def _listed(client, ticker: str, root: str, exchange: str, expiry: date) -> list[dict]:
    """Listed contracts for one class/expiry, cached LISTING_TTL_S (listings rarely change intraday)."""
    key = (root, exchange, expiry)
    hit = _LISTINGS.get(key)
    if hit and _time.time() - hit[0] < LISTING_TTL_S:
        return hit[1]
    rows = await client.listed_options(_underlying_symbol(OptionSpec(root, expiry, 0.0, "C", root, exchange)),
                                       root, exchange, expiry)
    if rows:
        _LISTINGS[key] = (_time.time(), rows)
    return rows


async def _candidate_specs(client, ticker: str, params: list[dict], spot: float, today: date,
                           settings: IbkrSettings) -> list[OptionSpec]:
    """Every listed contract in the window/band, each with its IBKR conId."""
    lo, hi = spot * (1 - settings.strike_band), spot * (1 + settings.strike_band)
    jobs = [(root, exchange, expiry) for root, exchange, expiries in _option_classes(ticker, params, today, settings)
            for expiry in expiries]
    # One contract-details request per expiry, sent together: on a slow link to IBKR each can take
    # tens of seconds, so serial listing would multiply that (seen live 2026-12-20).
    listed = await asyncio.gather(*(_stage(f"listing {ticker} {root} {e:%Y-%m-%d} options",
                                           _listed(client, ticker, root, ex, e)) for root, ex, e in jobs))
    specs: list[OptionSpec] = []
    for (root, exchange, expiry), rows in zip(jobs, listed):
        for r in rows:
            try:
                mult = int(float(r.get("multiplier") or 100))
            except (TypeError, ValueError):
                mult = 100
            k = float(r["strike"])
            if mult == 100 and lo <= k <= hi and r.get("right") in ("C", "P") and r.get("con_id"):
                specs.append(OptionSpec(root, expiry, k, r["right"], root, exchange, 100, int(r["con_id"])))
    return specs


async def _fetch_with_client(ticker: str, as_of: datetime, cal: TradingCalendar | None,
                             settings: IbkrSettings, client, strict: bool = False) -> Chain:
    from gexlab.sources.alpaca import pair_iv_from_otm

    ticker = ticker.upper()
    warnings: list[str] = []
    in_session = bool(cal is None or cal.market_open(as_of))
    underlying = await client.underlying(ticker)
    if in_session:
        snap = await client.underlying_snapshot(underlying)
        spot = _spot_from_snapshot(snap, as_of)
        mdt = snap.get("market_data_type")
        if mdt in (3, 4):
            warnings.append("IBKR sends delayed data for this symbol (market data type "
                            f"{mdt}): check your IBKR market-data subscriptions.")
        elif mdt == 2:
            warnings.append("IBKR sent frozen quotes during the session: check your IBKR "
                            "market-data subscriptions.")
    else:
        # Closed: the regular-session close from the daily bar. The ticker's 'last' includes
        # extended-hours trades (728.00 vs the 727.39 close on 2026-12-20, seen live), and its
        # 'close' is not tied to a session date, so the dated RTH bar is used.
        spot = await _stage(f"reading the {ticker} daily close",
                            _closing_spot(client, ticker, as_of, cal, warnings))
    if spot is None:
        raise SourceError(f"IBKR returned no {ticker} spot price (check market-data subscriptions)")
    params = await _stage(f"reading the {ticker} option parameters", client.sec_def_params(ticker, underlying))
    today = ny_today(as_of)
    specs = await _candidate_specs(client, ticker, params, spot.price, today, settings)
    if not specs:
        raise SourceError(f"IBKR lists no {ticker} options in the 0 to {settings.window_days} day window "
                          f"within {settings.strike_band:.0%} of spot")
    selected, dropped = select_contracts(specs, spot.price, settings.max_contracts, settings.core_band)
    if dropped:
        warnings.append(f"IBKR line budget: quoted {len(selected)} of {len(specs)} contracts (every strike "
                        f"within {settings.core_band:.0%} of spot, then nearest per expiry); strikes further "
                        f"out are missing. Raise IBKR_MAX_CONTRACTS or IBKR_CORE_BAND for more.")
    quotes = await _stage(f"quoting {len(selected)} {ticker} options", client.snapshots(selected))
    if len(quotes) != len(selected):
        raise SourceError("IBKR snapshot batch returned a different contract count than requested")
    t_ref = valuation_time(cal, as_of, spot.ts if in_session else None)
    close_dt = cal.last_close(as_of) if (cal is not None and not in_session) else None
    contracts: list[Contract] = []
    n_model = n_unknown_time = n_empty = 0
    for spec, q in zip(selected, quotes):
        bid, ask = clean_quote(q.get("bid"), q.get("ask"))
        if bid is None and ask is None:
            n_empty += 1
        if close_dt is not None:
            qts, known = close_dt, False         # frozen closing quote: describes the close, time inferred
        else:
            qts, known = q.get("quote_ts") or q.get("received"), q.get("quote_ts") is not None
        if not known:
            n_unknown_time += 1
        c = Contract(symbol=spec.symbol, root=spec.root, expiry=spec.expiry, settlement=spec.settlement,
                     strike=spec.strike, type=spec.type, multiplier=spec.multiplier,
                     bid=bid, ask=ask, quote_ts=qts, volume=q.get("volume"))
        if strict and not known:
            c.invalid_reason = "quote_time_unknown"   # recorder: never an IV without a known quote time
        else:
            _solve_iv(c, q, spot, t_ref, cal, in_session, allow_model=not strict)
        if c.iv_source == "ibkr_model":
            n_model += 1
        c.iv_own, c.iv_own_source = c.iv, c.iv_source
        c.iv_ts = qts if c.iv is not None else None
        contracts.append(c)
    if n_empty == len(contracts):
        raise SourceError(f"IBKR returned no option quotes for {ticker} (check the options market-data "
                          "subscription: OPRA for ETFs/stocks, CBOE/Nasdaq index options for SPX/NDX)")
    pair_iv_from_otm(contracts, spot.price)
    if n_model:
        warnings.append(f"{n_model} contracts use IBKR model IV because their bid/ask mid was unusable.")
    if close_dt is not None:
        warnings.append("Market closed: IBKR frozen quotes are read as the closing quotes.")
    elif n_unknown_time:
        warnings.append(f"{n_unknown_time} contracts carry no IBKR quote time; the receipt time is used.")
    if n_empty:
        warnings.append(f"{n_empty} of {len(contracts)} contracts had no IBKR bid or ask (after one retry).")
    # The OCC download is blocking network I/O: run it off the IBKR event loop.
    oi_info = await asyncio.to_thread(apply_occ_oi, ticker, contracts, as_of, cal)
    if oi_info.get("fallback_reason"):
        warnings.append(f"{oi_info['label']}: {oi_info['fallback_reason']}.")
    oi_dates = Counter(c.oi_date for c in contracts if c.oi_date)
    raw = json.dumps({"spot": spot.price, "quotes": [
        {"s": s.symbol, "b": q.get("bid"), "a": q.get("ask"), "v": q.get("volume")}
        for s, q in zip(selected, quotes)]}, sort_keys=True, separators=(",", ":")).encode()
    return Chain(ticker=ticker, as_of=as_of, spot=spot, feed="ibkr", contracts=contracts,
                 oi_date=max(oi_dates) if oi_dates else None,
                 source_ts=max((c.quote_ts for c in contracts if c.quote_ts), default=spot.ts),
                 complete=dropped == 0, raw_hash=hashlib.sha256(raw).hexdigest(),
                 warnings=warnings, requests=getattr(client, "requests", 0),
                 valuation_ts=t_ref, oi_source=oi_info.get("source"), oi_info=oi_info)


def _spot_from_snapshot(snap: dict, as_of: datetime) -> Spot | None:
    """In-session spot: last trade, else the bid/ask mid."""
    price = snap.get("last")
    if price is None and snap.get("bid") and snap.get("ask"):
        price = 0.5 * (snap["bid"] + snap["ask"])
    if price:
        return Spot(price, snap.get("quote_ts") or snap.get("received") or as_of, "ibkr")
    return None


async def _closing_spot(client, ticker: str, as_of: datetime, cal: TradingCalendar | None,
                        warnings: list[str]) -> Spot | None:
    """Closed market: the last regular-session daily close (never extended hours)."""
    bars = await client.historical(ticker, "10 D", "1 day", "TRADES", end=None)
    closes = [b for b in bars if b.get("c") and b.get("t")]
    if not closes:
        return None
    close_dt = cal.last_close(as_of) if cal is not None else as_of
    want = close_dt.astimezone(NY).date().isoformat()
    hit = [b for b in closes if str(b["t"])[:10] == want]
    bar = hit[-1] if hit else closes[-1]
    if not hit:
        warnings.append(f"IBKR has no {ticker} daily bar for {want}; the latest close "
                        f"({str(bar['t'])[:10]}) is used as spot.")
    return Spot(bar["c"], close_dt, "ibkr", basis="regular_close")


def _solve_iv(c: Contract, q: dict, spot: Spot, t_ref: datetime, cal: TradingCalendar | None,
              in_session: bool, allow_model: bool = True) -> None:
    """IV policy identical to the OPRA path: solve from the mid, vendor IV only as fallback.

    A quote stamped far from the spot (or after receipt) is never solved against that spot.
    allow_model=False (strict/recorder): IBKR's model IV carries no quote time, so it is not used."""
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
    if allow_model and model_iv is not None and iv_ok(model_iv):
        c.iv, c.iv_source, c.invalid_reason = float(model_iv), "ibkr_model", None


def apply_occ_oi(ticker: str, contracts: list[Contract], as_of: datetime,
                 cal: TradingCalendar | None, fetch=None) -> dict:
    """OCC prior-session open interest over IBKR quotes, joined by OCC symbol.

    Same source and methodology as the Alpaca path (sources/occ.py). IBKR sends no open interest
    for individual option contracts, so there is no vendor fallback: when OCC is unavailable the
    contracts carry no open interest and the returned info says why. Never raises."""
    from gexlab.sources import occ as occ_mod
    from gexlab.sources.cboe import _fmt_day

    def _none(reason: str) -> dict:
        return {"source": None, "basis": None, "label": "OI: unavailable", "oi_date": None,
                "alpaca_oi_date": None, "fallback_reason": reason, "matched": 0,
                "total": len(contracts), "differ_frac": None, "payload_ts": None, "mixed": False,
                "oi_date_min": None, "oi_dates": {}}

    if config.OI_SOURCE != "occ":
        return _none(f"OI_SOURCE is {config.OI_SOURCE!r}; the IBKR provider only uses OCC open interest")
    try:
        text, fetched = fetch(ticker) if fetch is not None else occ_mod.fetch_series(ticker)
    except RuntimeError as e:
        return _none(f"OCC unavailable ({e})")
    occ_oi = occ_mod.parse_series(text)
    matched = [c for c in contracts if c.symbol in occ_oi]
    if not matched:
        return _none(f"OCC lists none of the {len(contracts)} IBKR contracts")
    inferred = None
    if cal is not None:
        try:
            inferred = cal.prev_session(cal.latest_session_on_or_before(ny_today(as_of))).isoformat()
        except (ValueError, KeyError, IndexError):
            inferred = None
    oi_date = occ_mod.oi_date_for(cal, fetched, as_of) or inferred
    for c in matched:
        c.oi, c.oi_date, c.oi_basis, c.oi_source = occ_oi[c.symbol], oi_date, "reported", "occ"
    mixed = len(matched) < len(contracts)
    label = f"OI: OCC ({_fmt_day(oi_date)}, prior session)"
    if mixed:
        label += f"; none for {len(contracts) - len(matched)} contracts"
    dates = [c.oi_date for c in matched if c.oi_date]
    return {"source": "occ", "basis": "inferred", "label": label, "oi_date": oi_date,
            "alpaca_oi_date": None, "fallback_reason": None, "matched": len(matched),
            "total": len(contracts), "differ_frac": None, "payload_ts": fetched.isoformat(),
            "mixed": mixed, "oi_date_min": min(dates) if dates else None,
            "oi_dates": dict(Counter(dates))}


# ---------------------------------------------------------------- sync entry points

def _run(coro, settings: IbkrSettings, scope: str, timeout: float | None = None):
    """Run a coroutine on the IBKR loop with a hard timeout. Success clears the scope's failure;
    a failure becomes SourceError plus a per-scope cooldown."""
    if cooling_down(scope):
        coro.close()
        raise SourceError(_FAILS[scope.upper()]["last_error"] or "IBKR is cooling down after a failure")
    try:
        out = _loop().run(coro, timeout=timeout or settings.request_timeout_s + settings.connect_timeout_s + 30)
    except SourceError as e:
        _fail(scope, str(e))
        raise
    except Exception as e:  # noqa: BLE001 - connection refused, timeout, pacing: one plain message
        _drop_connection()
        if isinstance(e, (ConnectionError, OSError)) and not isinstance(e, TimeoutError):
            msg = (f"IBKR connection failed ({type(e).__name__}): is TWS/IB Gateway running at "
                   f"{settings.host}:{settings.port} with the API enabled?")
        else:
            msg = (f"IBKR did not answer in time ({type(e).__name__}): the Gateway at "
                   f"{settings.host}:{settings.port} or its link to IBKR is slow; retrying later")
        _fail(scope, msg)
        raise SourceError(msg) from None
    _ok(scope)
    return out


def _client(settings: IbkrSettings, client):
    async def _make():
        return client or _RealClient(await _connect(settings), settings)
    return _make()


def fetch_chain(ticker: str, as_of: datetime, cal: TradingCalendar | None,
                settings: IbkrSettings | None = None, client=None, strict: bool = False) -> Chain:
    """One 0-7 day chain from IBKR. Serialized: market-data lines are one shared budget.

    strict=True (recorder, diagnose): no IV without a known quote time, no IBKR model IV."""
    settings = settings or load_settings()
    if not installed() and client is None:
        raise SourceError("The ib_async package is missing: run setup again")

    async def _go():
        c = await _client(settings, client)
        return await _fetch_with_client(ticker, as_of, cal, settings, c, strict=strict)

    # A cold start lists every expiry first (one request timeout), then quotes in batches that are
    # each bounded by BATCH_HARD_CAP_S; the core band can be 1,000+ contracts, so the overall bound
    # allows for that rather than a fixed number of batches.
    with _LINES_LOCK:
        return _run(_go(), settings, ticker, timeout=2 * settings.request_timeout_s + settings.connect_timeout_s
                    + CHAIN_QUOTE_BUDGET_S)


def minute_bars(ticker: str, day: date, settings: IbkrSettings | None = None, client=None) -> list[dict]:
    """Today's 1-minute candles [{t, o, h, l, c}] for the heat views (regular session)."""
    settings = settings or load_settings()

    async def _go():
        c = await _client(settings, client)
        end = datetime.combine(day + timedelta(days=1), time.min, NY).astimezone(UTC)
        rows = await c.historical(ticker.upper(), "2 D", "1 min", "TRADES", end=end)
        out = []
        for b in rows:
            t = _parse_bar_time(b.get("t"))
            vals = [b.get(k) for k in ("o", "h", "l", "c")]
            if t is not None and t.astimezone(NY).date() == day and all(v and v > 0 for v in vals):
                out.append({"t": t, "o": vals[0], "h": vals[1], "l": vals[2], "c": vals[3]})
        return out

    return _run(_go(), settings, f"{ticker} bars")     # no market-data lines: no lock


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
        c = await _client(settings, client)
        end_dt = datetime.combine(end + timedelta(days=1), time.min, NY).astimezone(UTC)
        # ADJUSTED_LAST takes no end time in the TWS API (it must be "now").
        rows = await c.historical(symbol.upper(), duration, "1 day", what,
                                  end=None if what == "ADJUSTED_LAST" else end_dt)
        return [b for b in rows if b.get("t") and start.isoformat() <= str(b["t"])[:10] <= end.isoformat()]

    return _run(_go(), settings, f"{symbol} daily")


def calendar(around: date | None = None, settings: IbkrSettings | None = None,
             client=None) -> TradingCalendar:
    """Exchange calendar: IBKR liquid hours for SPY over the NYSE holiday rules.

    Raises SourceError when IBKR publishes no usable session, so the service falls back to its
    labeled weekday calendar instead of saving a guess as an exchange calendar."""
    settings = settings or load_settings()
    around = around or date.today()

    async def _go():
        c = await _client(settings, client)
        return await c.contract_details("SPY")

    details = _run(_go(), settings, "calendar")
    text = details.get("liquid_hours") or details.get("trading_hours")
    if not parse_liquid_hours(text, details.get("time_zone")):
        raise SourceError("IBKR returned no readable trading hours for SPY")
    cal = calendar_from_liquid_hours(text, details.get("time_zone"), around)
    cal.fetched_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return cal


def latest_trade(ticker: str, settings: IbkrSettings | None = None, client=None) -> Spot:
    settings = settings or load_settings()

    async def _go():
        c = await _client(settings, client)
        underlying = await c.underlying(ticker.upper())
        snap = await c.underlying_snapshot(underlying)
        spot = _spot_from_snapshot(snap, datetime.now(UTC))
        if spot is None:
            raise SourceError(f"IBKR returned no latest price for {ticker}")
        return spot

    with _LINES_LOCK:
        return _run(_go(), settings, f"{ticker} price")


def trade_at(ticker: str, at: datetime, lookback_s: float,
             settings: IbkrSettings | None = None, client=None) -> Spot | None:
    """Last 1-minute bar close at or before `at` (Futures view ETF/index ratio pairing)."""
    settings = settings or load_settings()

    async def _go():
        c = await _client(settings, client)
        rows = await c.historical(ticker.upper(), "1 D", "1 min", "TRADES", end=at)
        best = None
        for b in rows:
            t = _parse_bar_time(b.get("t"))
            if t is not None and b.get("c") and t <= at and (at - t).total_seconds() <= lookback_s + 60:
                best = Spot(b["c"], t, "ibkr")
        return best

    return _run(_go(), settings, f"{ticker} price")


def quarterly_quotes(index: str, expiry: date, lo: float, hi: float, as_of: datetime,
                     cal: TradingCalendar | None, settings: IbkrSettings | None = None,
                     client=None) -> tuple[Spot, dict]:
    """Futures view: index level + AM quarterly option bid/ask in Alpaca snapshot shape."""
    settings = settings or load_settings()
    root = config.FUTURES[index]["option_root"]

    async def _go():
        c = await _client(settings, client)
        underlying = await c.underlying(index)
        if cal is None or cal.market_open(as_of):
            spot = _spot_from_snapshot(await c.underlying_snapshot(underlying), as_of)
        else:
            spot = await _closing_spot(c, index, as_of, cal, [])
        if spot is None:
            raise SourceError(f"IBKR returned no {index} level")
        params = await c.sec_def_params(index, underlying)
        exchanges = sorted({str(r.get("exchange") or "SMART").upper() for r in params
                            if str(r.get("trading_class") or "").upper() == root},
                           key=lambda e: (e != "SMART", e))
        if not exchanges:
            raise SourceError(f"IBKR lists no {root} options")
        specs = []
        for r in await _listed(c, index, root, exchanges[0], expiry):
            k = float(r["strike"])
            if lo <= k <= hi and r.get("right") in ("C", "P") and r.get("con_id"):
                specs.append(OptionSpec(root, expiry, k, r["right"], root, exchanges[0], 100, int(r["con_id"])))
        selected, _dropped = select_contracts(specs, spot.price, settings.max_contracts)
        quotes = await c.snapshots(selected)
        snaps = {}
        for spec, q in zip(selected, quotes):
            bid, ask = clean_quote(q.get("bid"), q.get("ask"))
            if bid is not None and ask is not None:
                snaps[spec.symbol] = {"latestQuote": {"bp": bid, "ap": ask}}
        return spot, snaps

    with _LINES_LOCK:
        return _run(_go(), settings, f"{index} futures")


def search_symbols(query: str, settings: IbkrSettings | None = None, client=None) -> list[dict]:
    settings = settings or load_settings()

    async def _go():
        c = await _client(settings, client)
        return await c.search(query)

    return _run(_go(), settings, "search")


def _parse_bar_time(s) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
