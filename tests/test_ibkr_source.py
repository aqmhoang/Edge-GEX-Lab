"""IBKR source tests: mocked client, no Gateway, no network, no orders.

The fake client implements the same small async surface _fetch_with_client uses
(underlying / underlying_snapshot / sec_def_params / listed_options / snapshots / historical), so
chain mapping, IV policy, line-budget selection and the OCC join are exercised
exactly as in production. Live verification needs Martin's Gateway: tools/ibkr_smoke.py.
"""
from __future__ import annotations

import inspect
from datetime import date, datetime, time, timedelta, timezone

import pytest

from gexlab import config, service
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.sources import ibkr
from gexlab.sources.base import SourceError
from tests.conftest import exchange_cal

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _no_occ_network(monkeypatch):
    """OCC downloads are stubbed out; tests that exercise the join inject their own fetch."""
    from gexlab.sources import occ
    def _boom(ticker, client=None, now=None):
        raise RuntimeError("OCC stubbed in tests")
    monkeypatch.setattr(occ, "fetch_series", _boom)
    monkeypatch.setattr(config, "OI_SOURCE", "occ")   # conftest defaults tests to the Cboe overlay
AS_OF = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)      # Mon 10:00 ET, market open
CAL = exchange_cal(date(2026, 11, 1), date(2027, 1, 31))


def settings(**kw):
    base = dict(host="127.0.0.1", port=7497, client_id=17, market_data_type=1, max_lines=3,
                max_contracts=600, strike_band=0.20, window_days=7, snapshot_wait_s=0.1,
                connect_timeout_s=5.0, request_timeout_s=30.0, readonly=True)
    return ibkr.IbkrSettings(**{**base, **kw})


class FakeClient:
    """Deterministic IBKR double. Quotes are priced off a flat 20% vol Black-Scholes-ish mid
    so IV solving succeeds; specific strikes can be overridden to test fallbacks."""

    def __init__(self, spot=600.0, overrides=None, expirations=("20261221", "20261223", "20261228"),
                 strikes=(540, 570, 590, 600, 610, 630, 660), trading_class="SPY", exchange="SMART"):
        self.spot, self.overrides = spot, overrides or {}
        self.expirations, self.strikes = expirations, strikes
        self.trading_class, self.exchange = trading_class, exchange
        self.requests = 0
        self.snapshot_batches = []
        self.listed_calls = []
        self.unlisted = set()
        self.daily_close = 598.0

    async def underlying(self, ticker):
        self.requests += 1
        return object()

    async def underlying_snapshot(self, underlying):
        self.requests += 1
        return {"bid": self.spot - 0.01, "ask": self.spot + 0.01, "last": self.spot,
                "close": self.spot - 2, "volume": 1_000_000, "open_interest": None,
                "model_iv": None, "quote_ts": AS_OF, "received": AS_OF, "market_data_type": 1}

    async def sec_def_params(self, ticker, underlying):
        self.requests += 1
        return [{"exchange": self.exchange, "trading_class": self.trading_class, "multiplier": "100",
                 "expirations": list(self.expirations), "strikes": list(self.strikes)}]

    async def listed_options(self, symbol, trading_class, exchange, expiry):
        self.requests += 1
        self.listed_calls.append((symbol, trading_class, exchange, expiry))
        if expiry.strftime("%Y%m%d") not in self.expirations or trading_class != self.trading_class:
            return []
        return [{"strike": float(k), "right": r, "con_id": 1000 + i, "multiplier": "100",
                 "expiry": expiry.strftime("%Y%m%d")}
                for i, (k, r) in enumerate((k, r) for k in self.strikes for r in ("C", "P"))
                if (expiry, float(k)) not in self.unlisted]

    async def snapshots(self, specs):
        assert all(s.con_id for s in specs), "every quoted contract carries its conId"
        self.snapshot_batches.append(len(specs))
        self.requests += len(specs)
        out = []
        for spec in specs:
            q = {"bid": 5.0, "ask": 5.2, "last": 5.1, "close": 5.0, "volume": 123,
                 "open_interest": 1000, "model_iv": 0.21, "quote_ts": AS_OF, "received": AS_OF,
                 "market_data_type": 1}
            q.update(self.overrides.get(spec.symbol, {}))
            out.append(q)
        return out

    async def historical(self, ticker, duration, bar_size, what, end=None):
        self.requests += 1
        return [{"t": "2026-12-17T04:00:00Z", "o": 590, "h": 595, "l": 589, "c": 591.0,
                 "v": 40_000_000, "vw": 592.0},
                {"t": "2026-12-18T04:00:00Z", "o": 598, "h": 602, "l": 597, "c": self.daily_close,
                 "v": 50_000_000, "vw": 599.5}]


# ---------------------------------------------------------------- settings / guardrails

def test_settings_defaults_and_readonly_guard():
    s = ibkr.load_settings({})
    assert (s.host, s.port, s.client_id, s.readonly) == ("127.0.0.1", 7497, 17, True)
    assert s.market_data_type == 2          # frozen: live when open, closing quotes when closed
    s = ibkr.load_settings({"IBKR_PORT": "4001", "IBKR_MAX_LINES": "50"})
    assert (s.port, s.max_lines) == (4001, 50)
    with pytest.raises(SourceError):
        ibkr.load_settings({"IBKR_READONLY": "0"})
    with pytest.raises(SourceError):
        ibkr.load_settings({"IBKR_PORT": "not-a-port"})
    with pytest.raises(SourceError):
        ibkr.load_settings({"IBKR_MARKET_DATA_TYPE": "9"})


def test_module_has_no_order_paths():
    src = inspect.getsource(ibkr)
    for banned in ("placeOrder", "place_order", "reqGlobalCancel", "cancelOrder",
                   "reqAccountUpdates", "reqPositions", "reqExecutions", "bracketOrder"):
        assert banned not in src, banned
    assert "readonly=True" in src and "StartupFetch(0)" in src


def test_provider_selection(monkeypatch):
    assert config.data_provider() == "alpaca"
    monkeypatch.setenv("DATA_PROVIDER", "ibkr")
    assert config.data_provider() == "ibkr"
    monkeypatch.setenv("DATA_PROVIDER", "something-else")
    assert config.data_provider() == "alpaca"


# ---------------------------------------------------------------- pure helpers

def test_occ_symbol_and_clean_quote():
    assert ibkr.occ_symbol("SPXW", date(2026, 12, 29), "C", 7000) == "SPXW261229C07000000"
    assert ibkr.occ_symbol("SPY", date(2026, 12, 21), "P", 612.5) == "SPY261221P00612500"
    assert ibkr.clean_quote(0, 1.0) == (None, 1.0)
    assert ibkr.clean_quote(-1, float("nan")) == (None, None)
    assert ibkr.clean_quote(2.0, 1.0) == (None, None)        # crossed
    assert ibkr.clean_quote(1.0, 1.2) == (1.0, 1.2)


def test_select_contracts_round_robin_by_expiry():
    specs = []
    for expiry in (date(2026, 12, 21), date(2026, 12, 23), date(2026, 12, 28)):
        for strike in (500, 550, 600, 650, 700):
            for right in ("C", "P"):
                specs.append(ibkr.OptionSpec("SPY", expiry, strike, right, "SPY", "SMART"))
    picked, dropped = ibkr.select_contracts(specs, spot=600, max_contracts=12)
    assert dropped == len(specs) - 12
    per_expiry = {}
    for s in picked:
        per_expiry[s.expiry] = per_expiry.get(s.expiry, 0) + 1
    assert per_expiry == {date(2026, 12, 21): 4, date(2026, 12, 23): 4, date(2026, 12, 28): 4}
    assert {s.strike for s in picked} == {600, 550}          # nearest strikes first (600, then 550/650 tie -> 550)
    all_picked, dropped = ibkr.select_contracts(specs, spot=600, max_contracts=10_000)
    assert dropped == 0 and len(all_picked) == len(specs)


def test_batches_respect_line_budget():
    assert [len(b) for b in ibkr.batches(list(range(10)), 3)] == [3, 3, 3, 1]
    assert [len(b) for b in ibkr.batches([], 90)] == []


def test_parse_liquid_hours_new_format_seen_live():
    # Exactly what IB Gateway (server version 228) returned on 2026-12-20.
    text = ("20261220:CLOSED;20261221:0930-20261221:1600;20261222:0930-20261222:1600;"
            "20261223:0930-20261223:1600;20261224:0930-20261224:1300")
    sessions = ibkr.parse_liquid_hours(text, "US/Eastern")
    assert sessions[date(2026, 12, 21)].close == time(16, 0)
    assert sessions[date(2026, 12, 24)].close == time(13, 0)
    assert date(2026, 12, 20) not in sessions
    # an overnight span is not a regular session
    assert not ibkr.parse_liquid_hours("20261221:2000-20261222:0350", "US/Eastern")


def test_nyse_rules_holidays_and_early_closes():
    holidays, early = ibkr.nyse_rules(2026)
    assert {date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
            date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
            date(2026, 12, 25)} == holidays
    assert early == {date(2026, 11, 27): time(13, 0), date(2026, 12, 24): time(13, 0)}
    h27, _ = ibkr.nyse_rules(2027)
    assert date(2027, 3, 26) in h27 and date(2027, 12, 24) in h27     # Good Friday; Christmas on Saturday
    assert date(2027, 12, 31) not in h27                              # Saturday New Year 2028 is not observed


def test_calendar_without_ibkr_hours_is_degraded():
    cal = ibkr.calendar_from_liquid_hours("", None, date(2026, 12, 21))
    assert cal.source == "weekday_fallback" and not cal.exchange


def test_parse_liquid_hours_and_calendar():
    text = "20261221:0930-1600;20261222:0930-1600;20261224:0930-1300;20261225:CLOSED"
    sessions = ibkr.parse_liquid_hours(text, "America/New_York")
    assert sessions[date(2026, 12, 24)].close.hour == 13
    assert date(2026, 12, 25) not in sessions
    cal = ibkr.calendar_from_liquid_hours(text, "America/New_York", date(2026, 12, 21))
    assert cal.source == "ibkr" and cal.exchange
    assert not cal.is_session(date(2026, 12, 25))            # holiday dropped from weekday fallback
    assert cal.is_session(date(2026, 12, 18))                # past weekday still known (OI date)
    assert cal.prev_session(date(2026, 12, 21)) == date(2026, 12, 18)
    assert not cal.is_session(date(2026, 11, 26))            # Thanksgiving, outside IBKR's window
    assert cal.close_time(date(2026, 11, 27)) == time(13, 0)
    assert not cal.is_session(date(2027, 1, 1))              # New Year, beyond IBKR's week


# ---------------------------------------------------------------- chain mapping

def test_fetch_chain_maps_quotes_iv_and_occ(monkeypatch):
    occ_text = "\n".join(
        f"SPY 2026 12 {d} {k} 0 C P 111 222 0"
        for d in (21, 23, 28) for k in (540, 570, 590, 600, 610, 630, 660))
    real_apply = ibkr.apply_occ_oi
    monkeypatch.setattr(ibkr, "apply_occ_oi",
                        lambda t, cs, at, cal: real_apply(t, cs, at, cal,
                                                          fetch=lambda _t: (occ_text, AS_OF)))
    fake = FakeClient()
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)
    assert ch.feed == "ibkr" and ch.spot.price == 600.0 and ch.spot.source == "ibkr"
    assert len(ch.contracts) == 3 * 7 * 2
    assert all(c.volume == 123 for c in ch.contracts)
    assert all(c.iv and c.iv_source == "solved_mid" for c in ch.contracts)
    assert ch.oi_source == "occ"
    calls = [c for c in ch.contracts if c.type == "call"]
    assert all(c.oi == 111 for c in calls)
    assert ch.complete and ch.requests > 0
    assert ch.oi_info["source"] == "occ"



def test_fetch_chain_model_iv_fallback_and_bad_quotes():
    bad = ibkr.occ_symbol("SPY", date(2026, 12, 21), "C", 600)
    crossed = ibkr.occ_symbol("SPY", date(2026, 12, 21), "P", 600)
    fake = FakeClient(overrides={
        bad: {"bid": 0, "ask": 0, "model_iv": 0.25},          # no mid -> IBKR model IV
        crossed: {"bid": 9.0, "ask": 1.0, "model_iv": None},  # crossed, no model IV -> invalid
    })
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)
    by_symbol = {c.symbol: c for c in ch.contracts}
    assert by_symbol[bad].iv_source in ("ibkr_model", "solved_mid")  # pair sharing may donate the put IV
    assert by_symbol[bad].iv_own_source == "ibkr_model"
    assert by_symbol[crossed].bid is None and by_symbol[crossed].ask is None
    assert any("model IV" in w for w in ch.warnings)


def test_fetch_chain_truncation_is_loud():
    fake = FakeClient()
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(max_contracts=10, core_band=0.0), client=fake)
    assert len(ch.contracts) == 10 and not ch.complete
    assert any("line budget" in w for w in ch.warnings)


def test_core_band_is_always_quoted_past_the_cap():
    # spot 600, +-7% = 558..642: strikes 570, 590, 600, 610, 630 on 3 expiries, both rights = 30
    fake = FakeClient()
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(max_contracts=10, core_band=0.07), client=fake)
    assert len(ch.contracts) == 30 and not ch.complete
    assert {c.strike for c in ch.contracts} == {570, 590, 600, 610, 630}
    # with room left in the cap, outer strikes fill it nearest-first
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(max_contracts=36, core_band=0.07), client=fake)
    assert len(ch.contracts) == 36 and {c.strike for c in ch.contracts} >= {570, 630, 540}
    assert ibkr.load_settings({}).core_band == 0.07


def test_fetch_chain_index_roots_and_settlement():
    fake = FakeClient(spot=7000.0, trading_class="SPXW", exchange="CBOE",
                      strikes=(6300, 6650, 7000, 7350, 7700))
    ch = ibkr.fetch_chain("SPX", AS_OF, CAL, settings=settings(), client=fake)
    assert ch.contracts and all(c.root == "SPXW" and c.settlement == "PM" for c in ch.contracts)
    assert all(c.symbol.startswith("SPXW2612") for c in ch.contracts)


def test_occ_unavailable_means_no_open_interest():
    # IBKR sends no open interest for option contracts, so there is nothing to fall back to.
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=FakeClient())
    assert ch.oi_info["source"] is None and "OCC unavailable" in ch.oi_info["fallback_reason"]
    assert all(c.oi is None for c in ch.contracts)
    assert any("OI: unavailable" in w for w in ch.warnings)


def test_only_listed_contracts_are_quoted():
    # sec-def strikes are a union over expiries; a strike missing from one expiry is never quoted
    fake = FakeClient()
    fake.unlisted = {(date(2026, 12, 23), 610.0)}
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)
    assert len(ch.contracts) == 3 * 7 * 2 - 2
    assert not any(c.expiry == date(2026, 12, 23) and c.strike == 610 for c in ch.contracts)
    assert {(t, e) for _, t, e, _ in fake.listed_calls} == {("SPY", "SMART")}
    n = len(fake.listed_calls)
    ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)
    assert len(fake.listed_calls) == n                       # listings cached


def test_closed_market_spot_is_last_daily_close_and_quotes_are_closing():
    closed = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)      # Sunday
    fake = FakeClient()
    ch = ibkr.fetch_chain("SPY", closed, CAL, settings=settings(), client=fake)
    # spot is the dated regular-session daily close, not the ticker's last/close fields
    assert ch.spot.price == 598.0 and ch.spot.basis == "regular_close"
    close_dt = CAL.last_close(closed)
    assert ch.spot.ts == close_dt and all(c.quote_ts == close_dt for c in ch.contracts)
    assert any("frozen quotes" in w for w in ch.warnings)
    assert sum(1 for c in ch.contracts if c.iv_source == "solved_mid") > 0


def test_strict_drops_inferred_times_and_model_iv():
    closed = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    ch = ibkr.fetch_chain("SPY", closed, CAL, settings=settings(), client=FakeClient(), strict=True)
    assert all(c.iv_own is None and c.invalid_reason == "quote_time_unknown" for c in ch.contracts)
    bad = ibkr.occ_symbol("SPY", date(2026, 12, 21), "C", 600)
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), strict=True,
                          client=FakeClient(overrides={bad: {"bid": 0, "ask": 0, "model_iv": 0.25}}))
    assert {c.symbol: c for c in ch.contracts}[bad].iv_own_source is None


def test_no_option_quotes_is_an_error():
    fake = FakeClient()
    fake.overrides = {ibkr.occ_symbol("SPY", datetime.strptime(e, "%Y%m%d").date(), r, k):
                      {"bid": None, "ask": None}
                      for e in fake.expirations for k in fake.strikes for r in "CP"}
    with pytest.raises(SourceError, match="no option quotes"):
        ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)


def test_success_clears_status_error():
    ibkr._fail("SPY bars", "boom")
    assert ibkr._STATE["last_error"]
    ibkr._ok("SPY bars")
    assert ibkr._STATE["last_error"] is None


def test_streaming_batch_reads_early_and_cancels():
    import asyncio
    nan = float("nan")

    class T:
        def __init__(self, c):
            self.contract, self.bid, self.ask, self.last, self.close = c, nan, nan, nan, nan

    class IB:
        def __init__(self):
            self.req, self.cancelled = [], []

        def reqMktData(self, c, generic, snapshot):
            assert snapshot is False                         # generic ticks + snapshot = error 321
            t = T(c)
            t.bid, t.ask = 1.0, 1.1
            self.req.append(generic)
            return t

        def cancelMktData(self, c):
            self.cancelled.append(c)

    ib = IB()
    rows = asyncio.run(ibkr._snapshots(ib, ["a", "b"], settings(snapshot_wait_s=10.0)))
    assert [r["bid"] for r in rows] == [1.0, 1.0] and ib.cancelled == ["a", "b"]


def test_daily_and_minute_bars_shapes():
    fake = FakeClient()
    rows = ibkr.daily_bars("SPY", date(2026, 12, 1), date(2026, 12, 21),
                           settings=settings(), client=fake)
    assert rows and rows[-1]["vw"] == 599.5 and rows[-1]["v"] == 50_000_000


# ---------------------------------------------------------------- service wiring

def test_service_routes_to_ibkr(monkeypatch):
    monkeypatch.setenv("DATA_PROVIDER", "ibkr")
    fake = FakeClient()
    real = ibkr.fetch_chain
    monkeypatch.setattr(ibkr, "fetch_chain",
                        lambda t, now, cal, strict=False: real(t, now, cal, settings(), fake, strict=strict))
    ch = service.fetch_chain("SPY", now=AS_OF, cal=CAL)
    assert ch.feed == "ibkr" and ch.contracts
    assert all(c.gamma is not None or not c.valid for c in ch.contracts)   # finalized by service
    sources = service.data_sources()
    assert sources["routes"]["SPY"] == "ibkr"
    assert any(r["id"] == "ibkr" and r["required"] for r in sources["sources"])


def test_status_never_connects(monkeypatch):
    st = ibkr.status()
    assert st["id"] == "ibkr" and st["state"] in ("standby", "configured", "not_installed", "error")
    monkeypatch.setenv("DATA_PROVIDER", "ibkr")
    assert ibkr.status()["state"] in ("configured", "connected", "error", "not_installed")


def test_timeout_names_the_stage():
    import asyncio

    class Slow(FakeClient):
        async def listed_options(self, *a):
            raise asyncio.TimeoutError()

    with pytest.raises(SourceError, match="timed out while listing SPY SPY"):
        ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=Slow())


def test_streaming_batch_waits_while_quotes_keep_arriving():
    import asyncio
    nan = float("nan")

    class T:
        def __init__(self, c):
            self.contract, self.bid, self.ask, self.last, self.close = c, nan, nan, nan, nan

    class IB:
        def __init__(self):
            self.tickers = []

        def reqMktData(self, c, generic, snapshot):
            self.tickers.append(T(c))
            return self.tickers[-1]

        def cancelMktData(self, c):
            pass

    async def go():
        ib = IB()
        async def fill_slowly():
            for t in ib.tickers:             # one line every 0.15 s: slower than the wait in total
                await asyncio.sleep(0.15)
                t.bid, t.ask = 1.0, 1.1
        task = asyncio.ensure_future(fill_slowly())
        rows = await ibkr._snapshots(ib, list("abcdef"), settings(snapshot_wait_s=0.4))
        await task
        return rows

    rows = asyncio.run(go())
    assert all(r["bid"] == 1.0 for r in rows)                # 0.9 s total > 0.4 s wait: still all read
