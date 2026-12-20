"""IBKR source tests: mocked client, no Gateway, no network, no orders.

The fake client implements the same small async surface _fetch_with_client uses
(underlying / underlying_snapshot / sec_def_params / snapshots / historical), so
chain mapping, IV policy, line-budget selection and the OCC join are exercised
exactly as in production. Live verification needs Martin's Gateway: tools/ibkr_smoke.py.
"""
from __future__ import annotations

import inspect
from datetime import date, datetime, timedelta, timezone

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

    async def snapshots(self, specs):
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
        return [{"t": "2026-12-18T04:00:00Z", "o": 598, "h": 602, "l": 597, "c": 598.0,
                 "v": 50_000_000, "vw": 599.5}]


# ---------------------------------------------------------------- settings / guardrails

def test_settings_defaults_and_readonly_guard():
    s = ibkr.load_settings({})
    assert (s.host, s.port, s.client_id, s.readonly) == ("127.0.0.1", 7497, 17, True)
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
    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(max_contracts=10), client=fake)
    assert len(ch.contracts) == 10 and not ch.complete
    assert any("line budget" in w for w in ch.warnings)


def test_fetch_chain_index_roots_and_settlement():
    fake = FakeClient(spot=7000.0, trading_class="SPXW", exchange="CBOE",
                      strikes=(6300, 6650, 7000, 7350, 7700))
    ch = ibkr.fetch_chain("SPX", AS_OF, CAL, settings=settings(), client=fake)
    assert ch.contracts and all(c.root == "SPXW" and c.settlement == "PM" for c in ch.contracts)
    assert all(c.symbol.startswith("SPXW2612") for c in ch.contracts)


def test_occ_fallback_keeps_ibkr_oi():
    fake = FakeClient()

    def boom(ticker):
        raise RuntimeError("OCC down")

    ch = ibkr.fetch_chain("SPY", AS_OF, CAL, settings=settings(), client=fake)
    # default OCC path may hit the network in this sandbox; force the fallback directly instead
    info = ibkr.apply_occ_oi("SPY", ch.contracts, AS_OF, CAL, fetch=boom)
    assert info["source"] == "ibkr" and "OCC unavailable" in info["fallback_reason"]
    assert all(c.oi == 1000 and c.oi_source == "ibkr" for c in ch.contracts)


def test_daily_and_minute_bars_shapes():
    fake = FakeClient()
    rows = ibkr.daily_bars("SPY", date(2026, 12, 1), date(2026, 12, 21),
                           settings=settings(), client=fake)
    assert rows and rows[0]["vw"] == 599.5 and rows[0]["v"] == 50_000_000


# ---------------------------------------------------------------- service wiring

def test_service_routes_to_ibkr(monkeypatch):
    monkeypatch.setenv("DATA_PROVIDER", "ibkr")
    fake = FakeClient()
    monkeypatch.setattr(ibkr, "fetch_chain",
                        lambda t, now, cal: ibkr.fetch_chain.__wrapped__(t, now, cal, settings(), fake)
                        if hasattr(ibkr.fetch_chain, "__wrapped__") else _direct(t, now, cal, fake))
    ch = service.fetch_chain("SPY", now=AS_OF, cal=CAL)
    assert ch.feed == "ibkr" and ch.contracts
    assert all(c.gamma is not None or not c.valid for c in ch.contracts)   # finalized by service
    sources = service.data_sources()
    assert sources["routes"]["SPY"] == "ibkr"
    assert any(r["id"] == "ibkr" and r["required"] for r in sources["sources"])


def _direct(ticker, now, cal, fake):
    # call the real implementation with the fake client (service passes no client)
    import gexlab.sources.ibkr as mod
    return mod._run(mod._fetch_chain_async(ticker, now, cal, settings(), fake), settings(), ticker)


def test_status_never_connects(monkeypatch):
    st = ibkr.status()
    assert st["id"] == "ibkr" and st["state"] in ("standby", "configured", "not_installed", "error")
    monkeypatch.setenv("DATA_PROVIDER", "ibkr")
    assert ibkr.status()["state"] in ("configured", "connected", "error", "not_installed")
