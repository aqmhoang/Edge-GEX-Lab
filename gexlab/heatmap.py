"""Heatmap views for the Live Map: Board (strike by expiry), Session (strike by minute with candles), Profiles (GEX and
charm now and 15/30/60 minutes ago) and Price pane (candles beside the bars).

Display only. Nothing here writes to the recorder, the studies or the store: the session buffer lives in memory, with
a copy of each live minute in config.HEAT_DIR.

Positions. "oi" is the map's own model: GEX from the prior session's open interest (OCC publishes it once a day).
"oi_vol" adds today's traded volume to each contract. Volume has no side and counts closing trades too, so each side
(calls, puts) is an upper bound on today's positions; net can land on either side of the truth. The sign keeps the
map's convention (calls +, puts -). The heat views are always signed.

Charm. dDelta/dt for r = q = 0 is phi(d1) x d2 / (2 T) per year of calendar time, the same for a call and a put.
As dealer exposure it is sign x charm x positions x 100 x S, dollars of dealer delta per year, shown per hour
(/ 8,760, calendar time). It is the change in the dealers' delta with price unchanged; their hedge trade is the
opposite sign. Under an hour to settlement a same-day option's charm explodes, so T is floored at CHARM_MIN_T_H.

Session. While the market is open every live chain the map fetches is kept as one column per minute (bucketed by the
chain's valuation time, last write wins): spot, the valuation time and each contract's IV and volume. Values are
computed on request from those arrays, so live and rebuilt columns share one path. Each live minute is also written to
config.HEAT_DIR and read back after a relaunch; only the latest session's files are kept. A gap of up to HOLD_MAX_MIN minutes
after a live column repeats it at each minute's price ("held"). Longer gaps, and the minutes before the lab opened,
are rebuilt ("modeled"): today's open interest (fixed all day), today's IV smile per expiry slid with price (each
contract takes the current IV at its moneyness for that minute's spot), T from that minute, spot = the candle close.
A held column keeps the live column's volume. A rebuilt one has none (volume is known only as today's total, not by
minute), so it uses open interest in both modes, and the past marks beside bars with volume leave it out.
"""
from __future__ import annotations

import io
import math
import re
import shutil
import threading
import time as _time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from gexlab import config
from gexlab.engine import gex as G
from gexlab.engine.calendar import NY, SECONDS_PER_YEAR, TradingCalendar, iso_z, ny_today, settlement_dt
from gexlab.models import Chain, Contract
from gexlab.sources.base import atomic_write_bytes

UTC = timezone.utc
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)
HOURS_PER_YEAR = 365.0 * 24.0
POSITIONS = ("oi", "oi_vol")
VIEWS = ("board", "session", "profiles", "pane")
MAX_MINUTES = 420           # per ticker and session (390 regular minutes plus room)
MAX_TICKERS = 6             # session buffers kept (the 4 pinned tickers plus 2); the least recently updated goes
HOLD_MAX_MIN = 3            # a gap this short after a live column repeats it at each minute's price
FLIP_EVERY = 5              # the session's flip path: one sweep every 5 minutes, carried in between
COVERAGE_MIN = 0.80         # a modeled column below this share of |GEX| inside the smile's range is greyed
CHARM_MIN_T_H = 0.5         # charm floor on time to settlement, hours
CANDLE_TTL_S = 45
AGO_MIN = (15, 30, 60)


# ---------------------------------------------------------------- per-contract arrays

@dataclass
class Book:
    """Every valid contract of one chain, as arrays (float32 where precision allows). No strike is cut: the map's flip
    counts them all, and dropping those beyond 10% moved it up to 4 points on SPY (2026-12-15)."""
    K: np.ndarray
    iv: np.ndarray
    sign: np.ndarray
    oi: np.ndarray            # open interest x multiplier
    vol: np.ndarray           # today's volume x multiplier (unknown counts 0)
    settle_s: np.ndarray      # settlement instant, epoch seconds (float64)
    exp: np.ndarray           # index into expiries
    expiries: list[str]

    @classmethod
    def from_contracts(cls, contracts: list[Contract], cal: TradingCalendar | None) -> "Book":
        v = [c for c in contracts if c.valid and c.T and c.T > 0]
        expiries = sorted({c.expiry.isoformat() for c in v})
        ix = {e: i for i, e in enumerate(expiries)}
        settle: dict = {}
        for c in v:
            k = (c.expiry, c.settlement)
            if k not in settle:
                settle[k] = settlement_dt(c.expiry, c.settlement, cal).timestamp()
        f32 = np.float32
        return cls(K=np.array([c.strike for c in v], dtype=f32),
                   iv=np.array([c.iv for c in v], dtype=f32),
                   sign=np.array([1 if c.type == "call" else -1 for c in v], dtype=np.int8),
                   oi=np.array([float(c.oi) * c.multiplier for c in v], dtype=f32),
                   vol=np.array([float(c.volume or 0) * c.multiplier for c in v], dtype=f32),
                   settle_s=np.array([settle[(c.expiry, c.settlement)] for c in v], dtype=float),
                   exp=np.array([ix[c.expiry.isoformat()] for c in v], dtype=np.int16),
                   expiries=expiries)

    def __len__(self) -> int:
        return int(self.K.size)

    def subset(self, mask: np.ndarray) -> "Book":
        return replace(self, K=self.K[mask], iv=self.iv[mask], sign=self.sign[mask], oi=self.oi[mask],
                       vol=self.vol[mask], settle_s=self.settle_s[mask], exp=self.exp[mask])

    def only(self, expiries: set[str] | None) -> "Book":
        if expiries is None:
            return self
        keep = np.array([e in expiries for e in self.expiries], dtype=bool)
        if not keep.size:
            return self
        return self.subset(keep[self.exp.astype(int)])

    def positions(self, mode: str) -> np.ndarray:
        return (self.oi + self.vol) if mode == "oi_vol" else self.oi


def greeks(book: Book, spot: float, at_s: float) -> tuple[np.ndarray, np.ndarray]:
    """(gamma, charm per year) of every contract at this spot and instant (epoch seconds). Expired contracts: 0."""
    T = (book.settle_s - at_s) / SECONDS_PER_YEAR
    alive = T > 1e-9
    K = book.K.astype(float)
    iv = book.iv.astype(float)
    Ts = np.where(alive, T, 1.0)
    sst = iv * np.sqrt(Ts)
    d1 = (math.log(spot) - np.log(K) + 0.5 * iv * iv * Ts) / sst
    pdf = _INV_SQRT_2PI * np.exp(-0.5 * d1 * d1)
    gamma = np.where(alive, pdf / (spot * sst), 0.0)
    Tc = np.maximum(Ts, CHARM_MIN_T_H / HOURS_PER_YEAR)
    sstc = iv * np.sqrt(Tc)
    d1c = (math.log(spot) - np.log(K) + 0.5 * iv * iv * Tc) / sstc
    charm = np.where(alive, _INV_SQRT_2PI * np.exp(-0.5 * d1c * d1c) * (d1c - sstc) / (2.0 * Tc), 0.0)
    return gamma, charm


def values(book: Book, spot: float, at_s: float, mode: str) -> tuple[np.ndarray, np.ndarray]:
    """Per contract GEX ($ per 1% move) and charm ($ of dealer delta per hour)."""
    g, ch = greeks(book, spot, at_s)
    pos = book.positions(mode).astype(float) * book.sign
    return pos * g * spot * spot * 0.01, pos * ch * spot / HOURS_PER_YEAR


def charm_per_year(spot: float, K: float, T: float, iv: float) -> float:
    """dDelta/dt per year for r = q = 0 (call and put alike), no floor. Tests compare it with a finite difference."""
    sst = iv * math.sqrt(T)
    d1 = (math.log(spot / K) + 0.5 * iv * iv * T) / sst
    return _INV_SQRT_2PI * math.exp(-0.5 * d1 * d1) * (d1 - sst) / (2.0 * T)


def per_strike(book: Book, v: np.ndarray, strikes: list[float]) -> list[float]:
    """Sum per-contract values onto the given strike list."""
    if not strikes:
        return []
    pos = {k: i for i, k in enumerate(strikes)}
    out = np.zeros(len(strikes))
    idx = np.array([pos.get(float(k), -1) for k in book.K], dtype=int)
    ok = idx >= 0
    np.add.at(out, idx[ok], v[ok])
    return out.tolist()


def flip_of(book: Book, spot: float, at_s: float, mode: str = "oi", width: float = config.SWEEP_BAND,
            points: int = 121, grid: np.ndarray | None = None) -> float | None:
    """The zero crossing of total GEX nearest spot (the engine's crossing rule), sweeping spot +-width with T fixed
    at at_s. Pass the engine's own sweep grid to match the map exactly; the session uses a coarser one."""
    if not len(book):
        return None
    T = (book.settle_s - at_s) / SECONDS_PER_YEAR
    alive = T > 1e-9
    if not alive.any():
        return None
    grid = np.linspace(spot * (1 - width), spot * (1 + width), points) if grid is None else np.asarray(grid, float)
    K, iv, T = book.K[alive].astype(float), book.iv[alive].astype(float), T[alive]
    w = (book.positions(mode)[alive].astype(float)) * book.sign[alive]
    sst = iv * np.sqrt(T)
    S = grid[:, None]
    d1 = (np.log(S) - np.log(K) + 0.5 * iv * iv * T) / sst
    tot = ((_INV_SQRT_2PI * np.exp(-0.5 * d1 * d1) / (S * sst)) * w).sum(axis=1) * grid * grid * 0.01
    return G.nearest(G.zero_crossings(grid, tot), spot)


def walls_cp(book: Book, g: np.ndarray, spot: float) -> tuple[float | None, float | None]:
    """The map's rule: call wall = strike with the largest summed call GEX, put wall = largest summed |put GEX|,
    strikes within WALL_STRIKE_BAND of spot; ties go to the strike nearest spot, then the lower one."""
    band = (np.abs(book.K.astype(float) / spot - 1.0) <= config.WALL_STRIKE_BAND + 1e-12)
    out = []
    for side in (1, -1):
        m = band & (book.sign == side)
        if not m.any():
            out.append(None)
            continue
        ks, inv = np.unique(book.K[m].astype(float), return_inverse=True)
        tot = np.abs(np.bincount(inv, weights=g[m]))
        best = tot.max()
        if best <= 0:
            out.append(None)
            continue
        tied = ks[np.abs(tot - best) <= 1e-9 * best]
        out.append(float(min(tied, key=lambda k: (abs(k - spot), k))))
    return out[0], out[1]


# ---------------------------------------------------------------- the smile slid with price

def slide_iv(book: Book, spot_now: float, spot_then: float) -> tuple[np.ndarray, float]:
    """Each contract's IV taken from today's smile of its expiry at its moneyness for spot_then.

    The smile is the current IV against log(K / spot_now), averaged per strike, interpolated linearly and held flat
    beyond its ends. Returns (iv, share of |gamma weight| whose moneyness falls inside the smile's range)."""
    out = book.iv.astype(float).copy()
    x_now = np.log(book.K.astype(float) / spot_now)
    x_then = np.log(book.K.astype(float) / spot_then)
    inside_w, tot_w = 0.0, 0.0
    w = np.abs(book.oi.astype(float)) * np.exp(-0.5 * (x_then / 0.02) ** 2)    # weight near the money of that minute
    for e in np.unique(book.exp):
        m = book.exp == e
        xs, ys = x_now[m], book.iv[m].astype(float)
        ux, inv = np.unique(xs, return_inverse=True)
        uy = np.bincount(inv, weights=ys) / np.bincount(inv)
        out[m] = np.interp(x_then[m], ux, uy)
        inside = (x_then[m] >= ux[0]) & (x_then[m] <= ux[-1])
        inside_w += float(w[m][inside].sum())
        tot_w += float(w[m].sum())
    return out.astype(np.float32), (inside_w / tot_w if tot_w > 0 else 0.0)


# ---------------------------------------------------------------- session buffer

@dataclass
class Column:
    t: datetime               # minute start, UTC
    spot: float
    at_s: float               # valuation instant, epoch seconds
    book: Book
    kind: str                 # live | held | modeled
    coverage: float = 1.0     # modeled: share of near-the-money weight inside the smile's range
    _flip: dict = field(default_factory=dict)


@dataclass
class _Session:
    day: date
    cols: dict[datetime, Column] = field(default_factory=dict)


_SESS: "OrderedDict[str, _Session]" = OrderedDict()
_LOCK = threading.Lock()


def minute_of(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(second=0, microsecond=0)


# ---------------------------------------------------------------- today's minutes on disk

_FILE_V = 1                 # bump when the arrays change; files of another version are ignored
_ARRAYS = ("K", "iv", "sign", "oi", "vol", "settle_s", "exp")
_PRUNED: set[tuple[str, str]] = set()


def _dir(ticker: str, day: date) -> Path:
    # The prefix and "_" keep names Windows reserves or trims (CON, "A.") usable, and any name inside this folder.
    return config.HEAT_DIR / day.isoformat() / ("t_" + re.sub(r"[^A-Z0-9]", "_", ticker.upper()))


def _save(ticker: str, day: date, col: Column) -> None:
    """Write one live minute. A failure costs only that minute after a relaunch, never the map."""
    try:
        buf = io.BytesIO()
        np.savez_compressed(buf, v=_FILE_V, t=col.t.timestamp(), spot=col.spot, at_s=col.at_s,
                            expiries=np.array(col.book.expiries, dtype="U10"),
                            **{k: getattr(col.book, k) for k in _ARRAYS})
        d = _dir(ticker, day)
        d.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(d / f"{col.t:%H%M}.npz", buf.getvalue())
        _prune(day)
    except Exception:          # noqa: BLE001 - display only
        return


def _prune(day: date) -> None:
    """Drop the folders of earlier sessions, once per session."""
    key = (str(config.HEAT_DIR), day.isoformat())
    if key in _PRUNED:
        return
    _PRUNED.add(key)
    for p in config.HEAT_DIR.iterdir():
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name) and p.name < day.isoformat() and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)


def _load(ticker: str, day: date) -> dict[datetime, Column]:
    """The session's saved minutes. A damaged or foreign file is skipped."""
    out: dict[datetime, Column] = {}
    if config.is_demo():
        return out
    for p in sorted(_dir(ticker, day).glob("*.npz"))[-MAX_MINUTES:]:
        try:
            with np.load(p, allow_pickle=False) as z:
                if int(z["v"]) != _FILE_V:
                    continue
                a = {k: z[k] for k in _ARRAYS}
                expiries = [str(e) for e in z["expiries"]]
                t = datetime.fromtimestamp(float(z["t"]), UTC)
                spot, at_s = float(z["spot"]), float(z["at_s"])
            n = a["K"].size
            if not n or any(x.shape != (n,) for x in a.values()) or ny_today(t) != day or not spot > 0 \
                    or a["exp"].min() < 0 or a["exp"].max() >= len(expiries):
                continue
            out[t] = Column(t=t, spot=spot, at_s=at_s, book=Book(**a, expiries=expiries), kind="live")
        except Exception:      # noqa: BLE001 - display only
            continue
    return out


def _restore(ticker: str, day: date) -> None:
    """Bring a session back from disk when memory has none for this ticker and day (a relaunch, or a ticker the
    buffer let go). Never replaces a newer session."""
    with _LOCK:
        s = _SESS.get(ticker)
        if s is not None and s.day >= day:
            return
    cols = _load(ticker, day)
    if not cols:
        return
    with _LOCK:
        s = _SESS.get(ticker)
        if s is not None and s.day > day:
            return
        if s is not None and s.day == day:      # another request filled it meanwhile: its minutes are newer
            cols.update(s.cols)
        _SESS[ticker] = _Session(day, cols)
        _SESS.move_to_end(ticker)
        while len(_SESS) > MAX_TICKERS:
            _SESS.popitem(last=False)


def observe(chain: Chain, cal: TradingCalendar | None = None) -> None:
    """Keep a live chain as today's column for its minute (market hours only). Never raises: display aid."""
    try:
        if cal is None and not config.is_demo():
            from gexlab import service
            cal = service.get_calendar()
        if config.is_demo() or cal is None or not cal.market_open(chain.as_of):
            return
        spot = chain.spot.price
        book = Book.from_contracts(chain.contracts, cal)
        if not len(book):
            return
        col = Column(t=minute_of(chain.valuation), spot=spot, at_s=chain.valuation.timestamp(), book=book,
                     kind="live")
        day = ny_today(chain.valuation)
        _restore(chain.ticker, day)
        with _LOCK:
            s = _SESS.get(chain.ticker)
            if s is None or s.day != day:
                s = _Session(day)
            _SESS[chain.ticker] = s
            _SESS.move_to_end(chain.ticker)
            s.cols[col.t] = col
            if len(s.cols) > MAX_MINUTES:
                for k in sorted(s.cols)[:len(s.cols) - MAX_MINUTES]:
                    del s.cols[k]
            while len(_SESS) > MAX_TICKERS:
                _SESS.popitem(last=False)
        _save(chain.ticker, day, col)
    except Exception:          # noqa: BLE001 - display only, never break the map
        return


def live_columns(ticker: str, day: date) -> list[Column]:
    ticker = ticker.upper()
    _restore(ticker, day)
    with _LOCK:
        s = _SESS.get(ticker)
        return sorted(s.cols.values(), key=lambda c: c.t) if s is not None and s.day == day else []


def reset() -> None:
    with _LOCK:
        _SESS.clear()
    _CANDLES.clear()
    _BUILT.clear()


_BUILT: dict[str, tuple[tuple, list[Column]]] = {}   # ticker -> (key, columns)


def session_columns(ticker: str, day: date, candles: list[dict], now_book: Book, now_spot: float,
                    key: tuple, model: bool = True) -> list[Column]:
    """One column per candle minute: live when the lab saw it, held for a short gap after a live column, modeled
    otherwise (only when `model`: the chain belongs to that session). One cache entry per ticker."""
    live = live_columns(ticker, day)
    k = (*key, day, model, len(candles), len(live), live[-1].t if live else None)
    with _LOCK:
        hit = _BUILT.get(ticker)
    if hit is not None and hit[0] == k:
        return hit[1]
    by_t = {c.t: c for c in live}
    zeros = np.zeros_like(now_book.vol)
    out: list[Column] = []
    last_live: Column | None = None
    for b in candles:
        t = b["t"]
        c = by_t.get(t)
        if c is not None:
            out.append(c)
            last_live = c
            continue
        at_s = (t + timedelta(minutes=1)).timestamp()
        if last_live is not None and t - last_live.t <= timedelta(minutes=HOLD_MAX_MIN):
            out.append(Column(t=t, spot=b["c"], at_s=at_s, book=last_live.book, kind="held"))
            continue
        if not model:
            continue
        iv, cov = slide_iv(now_book, now_spot, b["c"])
        book = replace(now_book, iv=iv, vol=zeros)
        out.append(Column(t=t, spot=b["c"], at_s=at_s, book=book, kind="modeled", coverage=cov))
    with _LOCK:
        _BUILT[ticker] = (k, out)
        while len(_BUILT) > MAX_TICKERS:
            _BUILT.pop(next(iter(_BUILT)))
    return out


def col_mode(col: Column, mode: str) -> str:
    """The positions a column can show: a rebuilt minute has no volume of its own."""
    return "oi" if col.kind == "modeled" else mode


def col_flip(col: Column, expiries: set[str] | None, mode: str) -> float | None:
    k = (tuple(sorted(expiries)) if expiries else None, col_mode(col, mode))
    if k not in col._flip:
        col._flip[k] = flip_of(col.book.only(expiries), col.spot, col.at_s, k[1], config.SWEEP_BAND, 161)
    return col._flip[k]


# ---------------------------------------------------------------- candles

_CANDLES: dict[str, dict] = {}
_CANDLE_LOCK = threading.Lock()
_FETCHING: dict[str, threading.Lock] = {}     # one candle fetch per ticker at a time


def session_window(cal: TradingCalendar, now: datetime) -> tuple[date, datetime, datetime] | None:
    """(session day, open, close) of the session in progress, or the last one when the market is shut."""
    try:
        today = ny_today(now)
        day = cal.latest_session_on_or_before(today)
        o, c = cal.open_dt(day), cal.close_dt(day)
        if o is None:
            return None
        if now < o:                                     # before today's open: show the previous session
            day = cal.prev_session(day)
            o, c = cal.open_dt(day), cal.close_dt(day)
        return (day, o, c) if o is not None else None
    except (ValueError, KeyError, IndexError):
        return None


def _in_session(bars: list[dict], o: datetime, c: datetime) -> list[dict]:
    return [b for b in bars if o <= b["t"] < c]


def _merge(old: list[dict], new: list[dict]) -> list[dict]:
    by = {b["t"]: b for b in old}
    by.update({b["t"]: b for b in new})
    return [by[t] for t in sorted(by)]


def _demo_candles(spot: float, o: datetime, c: datetime, upto: datetime) -> list[dict]:
    rng = np.random.default_rng(7)
    n = max(0, int((min(upto, c) - o).total_seconds() // 60))
    steps = rng.normal(0, spot * 0.00035, n)
    path = np.cumsum(steps)
    path = path - path[-1] + spot if n else path               # ends at spot
    out, prev = [], (path[0] if n else spot)
    for i in range(n):
        cl = float(path[i])
        hi = max(prev, cl) + abs(rng.normal(0, spot * 0.0002))
        lo = min(prev, cl) - abs(rng.normal(0, spot * 0.0002))
        out.append({"t": o + timedelta(minutes=i), "o": float(prev), "h": float(hi), "l": float(lo), "c": cl})
        prev = cl
    return out


def candles(ticker: str, chain: Chain, cal: TradingCalendar | None, now: datetime) -> dict:
    """{bars, source, label, day, open, close} for the session; never raises (no candles -> empty bars + reason)."""
    from gexlab import service
    ticker = ticker.upper()
    if config.is_demo() or cal is None:
        d = chain.as_of.astimezone(NY).date()
        o = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY).astimezone(UTC)
        c = o + timedelta(hours=6, minutes=30)
        upto = minute_of(chain.as_of)
        bars = _demo_candles(chain.spot.price, o, c, upto if upto >= o + timedelta(minutes=30) else c)
        return {"bars": bars, "source": "demo", "label": "Demo candles (synthetic)", "day": None,
                "open": o, "close": c, "reason": None}
    win = session_window(cal, now)
    if win is None:
        return {"bars": [], "source": None, "label": None, "day": None, "open": None, "close": None,
                "reason": "No session found in the exchange calendar."}
    day, o, c = win
    end = min(now, c)
    key = ticker
    with _CANDLE_LOCK:
        gate = _FETCHING.setdefault(key, threading.Lock())
    with gate:                                          # a second tab waits here and then reads the fresh cache
        with _CANDLE_LOCK:
            hit = _CANDLES.get(key)
            if hit and hit["day"] == day and _time.time() - hit["at"] < CANDLE_TTL_S:
                return hit["out"]
        out = _fetch_candles(ticker, chain, day, o, c, end, hit if hit and hit["day"] == day else None, service)
        with _CANDLE_LOCK:
            _CANDLES[key] = {"day": day, "at": _time.time(), "out": out}
        return out


def _fetch_candles(ticker, chain, day, o, c, end, hit, service) -> dict:
    base = {"day": day, "open": o, "close": c}
    prev = hit["out"] if hit else None
    if config.data_provider() == "ibkr":
        try:
            from gexlab.sources import ibkr
            bars = _in_session(ibkr.minute_bars(ticker, day), o, c)
            if bars:
                return {**base, "bars": bars, "source": "ibkr",
                        "label": f"{ticker} price from IBKR", "reason": None}
            return {**base, "bars": [], "source": None, "label": None, "reason": "No bars yet."}
        except Exception as e:  # noqa: BLE001
            if prev and prev.get("source") == "ibkr":
                return {**prev, "reason": f"IBKR candles failed ({e}); showing the last ones."}
            return {**base, "bars": [], "source": None, "label": None,
                    "reason": f"Candles unavailable ({e})."}
    try:
        use_schwab, _ = service._use_schwab(ticker)
    except Exception:          # noqa: BLE001
        use_schwab = False
    if ticker in config.INDEX_TICKERS and use_schwab:
        try:
            from gexlab.sources import schwab
            bars = _in_session(schwab.minute_bars(ticker, day), o, c)
            if bars:
                return {**base, "bars": bars, "source": "schwab", "label": f"{ticker} price from Schwab",
                        "reason": None}
        except Exception as e:  # noqa: BLE001 - fall back below
            if prev and prev.get("source") == "schwab":
                return {**prev, "reason": f"Schwab candles failed ({e}); showing the last ones."}
    etf = {"SPX": "SPY", "NDX": "QQQ"}.get(ticker) if ticker in config.INDEX_TICKERS else ticker
    if etf is None or ticker == "NDX":
        return {**base, "bars": [], "source": None, "label": None,
                "reason": f"{ticker} candles need Schwab (no free source for the index price)."}
    try:
        from gexlab.sources.alpaca import AlpacaSource
        src = AlpacaSource(priority="low", who="api")
        old = (prev or {}).get("raw") or []
        start = (old[-1]["t"] if old else o)
        new, feed = src.minute_bars(etf, start, end)
        raw = _merge(old, _in_session(new, o, c))
    except Exception as e:     # noqa: BLE001
        if prev:
            return {**prev, "reason": f"Candles not refreshed ({e})."}
        return {**base, "bars": [], "source": None, "label": None, "reason": f"Candles unavailable ({e})."}
    if not raw:
        return {**base, "bars": [], "source": None, "label": None, "raw": raw, "reason": "No bars yet."}
    feed_txt = "IEX only, thin" if feed == "iex" else "SIP"
    if etf == ticker:
        return {**base, "bars": raw, "raw": raw, "source": f"alpaca_{feed}",
                "label": f"{ticker} price, Alpaca {feed_txt}", "reason": None}
    # SPX without Schwab: SPY scaled by SPX / SPY at the chain's spot time (the nearest bar at or before it).
    ref_t = minute_of(chain.spot.ts or chain.as_of)
    ref = next((b for b in reversed(raw) if b["t"] <= ref_t), raw[-1])
    ratio = chain.spot.price / ref["c"]
    bars = [{"t": b["t"], "o": b["o"] * ratio, "h": b["h"] * ratio, "l": b["l"] * ratio, "c": b["c"] * ratio}
            for b in raw]
    return {**base, "bars": bars, "raw": raw, "source": f"scaled_{etf.lower()}",
            "label": f"{ticker} price scaled from {etf} (x{ratio:.3f}), Alpaca {feed_txt}", "reason": None}


# ---------------------------------------------------------------- payloads

def _strikes(book: Book, spot: float, range_pct: float) -> list[float]:
    lo, hi = spot * (1 - range_pct / 100), spot * (1 + range_pct / 100)
    return sorted({float(k) for k in book.K if lo <= k <= hi}, reverse=True)


def _round(xs, nd: int = 0) -> list:
    return [None if x is None else round(float(x), nd) for x in xs]


def _bars_out(bars: list[dict]) -> list[dict]:
    return [{"t": iso_z(b["t"]), "o": round(b["o"], 2), "h": round(b["h"], 2), "l": round(b["l"], 2),
             "c": round(b["c"], 2)} for b in bars]


def build(ticker: str, view: str, positions: str, expiries: list[str] | None, range_pct: float) -> dict:
    from gexlab import service
    ticker = ticker.upper()
    if view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    if positions not in POSITIONS:
        raise ValueError("positions must be oi or oi_vol")
    chain, slot, stale = service.cached_chain(ticker)
    cal = service.get_calendar()
    now = chain.as_of if config.is_demo() else _clock()
    spot = chain.spot.price
    book = Book.from_contracts(chain.contracts, cal)
    at_s = chain.valuation.timestamp()
    has_vol = any(c.volume for c in chain.contracts if c.valid)
    exp_set = set(expiries) if expiries else None
    grid = G.sweep_grid(ticker, spot)
    requested = positions
    if positions == "oi_vol" and before_open(cal, now):
        positions = "oi"                                # a source may still carry the last session's volume
        has_vol = False
    out = {"ticker": ticker, "view": view, "positions": requested, "positions_used": positions, "as_of": iso_z(chain.as_of), "spot": spot,
           "feed": chain.feed, "stale": stale, "volume_available": has_vol, "range_pct": range_pct,
           "notes": []}
    if requested == "oi_vol" and not has_vol:
        out["notes"].append("No volume for today yet (before the open, or the source sends none), so the view "
                            "shows open interest.")
    if view == "board":
        out.update(_board(book, spot, at_s, positions, range_pct, exp_set, grid))
        return out
    cd = candles(ticker, chain, cal, now)
    out["candles"] = {"bars": _bars_out(cd["bars"]), "source": cd["source"], "label": cd["label"],
                      "reason": cd.get("reason"), "open": iso_z(cd["open"]) if cd.get("open") else None,
                      "close": iso_z(cd["close"]) if cd.get("close") else None}
    day = cd.get("day") or ny_today(now)
    model = config.is_demo() or day == ny_today(chain.valuation)
    cols = session_columns(ticker, day, cd["bars"], book, spot, (ticker, slot.fetched), model)
    past = cols
    other_day = not config.is_demo() and day != ny_today(now)
    frozen = None if other_day else after_close_column(cols, cd.get("close"), now)
    if other_day:
        # Before the next open, or on a weekend or holiday, the chain is a new day's (fresh open interest) while the
        # saved minutes belong to the last session: show the chain and leave the old session's marks out.
        past = []
        out["marks_other_session"] = True
    elif frozen is not None:
        # After the close the fresh chain can disagree with the session (2026-12-17: Schwab's after hours open
        # interest flipped 7,000 negative while every saved minute showed it positive). The bars, levels and
        # marks then all come from the last minute the lab saw live, so they compare the same data.
        i, col = frozen
        past = cols[:i + 1]
        book, spot, at_s = col.book, col.spot, col.at_s
        grid = G.sweep_grid(ticker, spot)
        out["spot"] = spot
        out["now_from"] = {"t": iso_z(col.t), "reason": "after the close"}
    sel = book.only(exp_set)
    strikes = _strikes(sel, spot, range_pct)
    out["strikes"] = strikes
    g_now, ch_now = values(sel, spot, at_s, positions)
    net_now = per_strike(sel, g_now, strikes)
    cw, pw = walls_cp(sel, g_now, spot)
    out["levels"] = {"call_wall": cw, "put_wall": pw,
                     "flip": flip_of(sel, spot, at_s, positions, grid=grid)}
    out["now"] = {"gex": _round(net_now), "charm": _round(per_strike(sel, ch_now, strikes))}
    if view == "pane" or view == "profiles" or view == "session":
        out["modeled_allowed"] = model
        if view == "session":
            out.update(_session(cols, exp_set, positions, strikes))
        else:
            out["ago"], out["ago_no_volume"] = _ago(past, exp_set, positions, strikes, view == "profiles")
    return out


def after_close_column(cols: list[Column], close: datetime | None, now: datetime) -> tuple[int, Column] | None:
    """(index, column) of the last live minute when the session is over, else None. Demo mode and a session the
    lab never saw live keep the current chain."""
    if config.is_demo() or close is None or now < close:
        return None
    for i in range(len(cols) - 1, -1, -1):
        if cols[i].kind == "live":
            return i, cols[i]
    return None


def _clock() -> datetime:
    return datetime.now(UTC)


def before_open(cal: TradingCalendar | None, now: datetime) -> bool:
    """True on a session day before its open (volume fields may still hold the last session)."""
    if cal is None or config.is_demo():
        return False
    try:
        o = cal.open_dt(ny_today(now))
    except (ValueError, KeyError, IndexError, AttributeError):
        return False
    return o is not None and now < o


def _board(book: Book, spot: float, at_s: float, mode: str, range_pct: float, exp_set: set[str] | None,
           grid: np.ndarray) -> dict:
    """Cells cover every expiry in the window; the wall and flip labels follow the selected expiries, like the map."""
    strikes = _strikes(book, spot, range_pct)
    g, _ = values(book, spot, at_s, mode)
    calls, puts = g * (book.sign > 0), g * (book.sign < 0)
    cols = []
    for i, e in enumerate(book.expiries):
        m = book.exp == i
        sub = book.subset(m)
        cols.append({"expiry": e,
                     "call": _round(per_strike(sub, calls[m], strikes)),
                     "put": _round(per_strike(sub, puts[m], strikes))})
    sel = book.only(exp_set)
    gs, _ = values(sel, spot, at_s, mode)
    cw, pw = walls_cp(sel, gs, spot)
    return {"strikes": strikes, "expiries": cols,
            "levels": {"call_wall": cw, "put_wall": pw, "flip": flip_of(sel, spot, at_s, mode, grid=grid)}}


def _session(cols: list[Column], exp_set, mode: str, strikes: list[float]) -> dict:
    grid, kinds, spots, cws, pws, flips, cov = [], [], [], [], [], [], []
    flip, basis = None, None
    for i, col in enumerate(cols):
        b = col.book.only(exp_set)
        m = col_mode(col, mode)
        g, _ = values(b, col.spot, col.at_s, m)
        grid.append(_round(per_strike(b, g, strikes)))
        cw, pw = walls_cp(b, g, col.spot)
        if i % FLIP_EVERY == 0 or m != basis:          # never carry a flip from one kind of positions to the other
            flip, basis = col_flip(col, exp_set, mode), m
        kinds.append(col.kind)
        spots.append(round(col.spot, 2))
        cws.append(cw)
        pws.append(pw)
        flips.append(round(flip, 2) if flip is not None else None)
        cov.append(round(col.coverage, 3))
    return {"session": {"times": [iso_z(c.t) for c in cols], "kind": kinds, "spot": spots, "net": grid,
                        "call_wall": cws, "put_wall": pws, "flip": flips, "coverage": cov,
                        "coverage_min": COVERAGE_MIN}}


def _ago(cols: list[Column], exp_set, mode: str, strikes: list[float], charm: bool) -> tuple[dict, list[int]]:
    """(past snapshots, the minutes left out because the lab has no volume from then). A rebuilt minute counts open
    interest only, so beside bars with volume it would read as growth that never happened (2026-12-16 live)."""
    out: dict = {}
    no_volume: list[int] = []
    if not cols:
        return out, no_volume
    last = cols[-1].t
    for mins in AGO_MIN if charm else (15,):
        target = last - timedelta(minutes=mins)
        col = next((c for c in reversed(cols) if c.t <= target), None)
        if col is None:
            out[str(mins)] = None
            continue
        if col_mode(col, mode) != mode:
            out[str(mins)] = None
            no_volume.append(mins)
            continue
        b = col.book.only(exp_set)
        g, ch = values(b, col.spot, col.at_s, mode)
        out[str(mins)] = {"t": iso_z(col.t), "kind": col.kind, "gex": _round(per_strike(b, g, strikes)),
                          "charm": _round(per_strike(b, ch, strikes)) if charm else None}
    return out, no_volume
