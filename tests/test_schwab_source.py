"""Optional Schwab source (2026-11-30): parsing, sign-in state, live-map routing with fallback, the sign-in guard.
Synthetic payloads only; conftest keeps the machine's real Schwab keys and sign-in out of every test."""
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from gexlab import config, service
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.models import Chain, Spot
from gexlab.sources import schwab
from gexlab.sources.base import SourceError

UTC = timezone.utc
CAL = TradingCalendar.weekdays(date(2026, 10, 1), date(2026, 12, 31))
AS_OF = datetime(2026, 11, 20, 11, 30, tzinfo=NY).astimezone(UTC)
MS = int(AS_OF.timestamp() * 1000)


def opt(sym, strike, put_call, **kw):
    o = {"symbol": sym, "strikePrice": strike, "putCall": put_call, "bid": 20.0, "ask": 21.0, "openInterest": 500,
         "volatility": 15.0, "settlementType": "P", "quoteTimeInLong": MS, "multiplier": 100.0,
         "nonStandard": False, "mini": False}
    o.update(kw)
    return o


def payload(**over):
    calls = {"2026-11-23:3": {"7000.0": [opt("SPXW  261123C07000000", 7000, "CALL")],
                              "4000.0": [opt("SPXW  261123C04000000", 4000, "CALL")],          # outside +-20%
                              "7050.0": [opt("SPXW  261123C07050000", 7050, "CALL", nonStandard=True)]},
             "2026-12-18:28": {"7000.0": [opt("SPX   261218C07000000", 7000, "CALL", settlementType="A")]}}
    puts = {"2026-11-23:3": {"7000.0": [opt("SPXW  261123P07000000", 7000, "PUT", bid=0.0, ask=0.0,
                                            volatility=18.0, openInterest=300)],
                             "6950.0": [opt("SPXW  261123P06950000", 6950, "PUT", bid=0.0, ask=0.0,
                                            volatility=-999.0)]},
            "2026-11-27:7": {"7000.0": [opt("SPX   261127P07000000", 7000, "PUT", settlementType="A")]}}
    p = {"status": "SUCCESS", "underlying": {"last": 7010.0, "tradeTime": MS, "quoteTime": MS},
         "underlyingPrice": 7010.0, "callExpDateMap": calls, "putExpDateMap": puts}
    p.update(over)
    return json.dumps(p).encode()


def tokens(path, issued: datetime):
    con = sqlite3.connect(path)
    con.execute("create table schwabdev (refresh_token_issued text)")
    con.execute("insert into schwabdev values (?)", (issued.isoformat(),))
    con.commit()
    con.close()


def keys(monkeypatch):
    monkeypatch.setenv("SCHWAB_APP_KEY", "k" * 32)
    monkeypatch.setenv("SCHWAB_APP_SECRET", "s" * 16)


# ---------------------------------------------------------------- parsing

def test_parse_chain_maps_symbols_settlement_oi_and_iv():
    ch = schwab.parse_chain("SPX", payload(), AS_OF, CAL)
    by = {c.symbol: c for c in ch.contracts}
    assert ch.feed == "schwab" and ch.spot.price == 7010.0 and ch.oi_source == "schwab"
    assert "SPXW261123C07000000" in by                       # spaces removed: the OCC key every source shares
    assert "SPXW261123C04000000" not in by                   # outside the +-20% fetch band
    assert "SPXW261123C07050000" not in by                   # non-standard deliverable skipped
    assert "SPX261218C07000000" not in by                    # beyond the 7-day window
    assert by["SPX261127P07000000"].settlement == "AM"       # SPX monthly root settles AM
    assert by["SPXW261123C07000000"].settlement == "PM"
    call = by["SPXW261123C07000000"]
    assert call.iv_source == "solved_mid" and call.oi == 500 and call.oi_basis == "reported"
    put = by["SPXW261123P07000000"]
    assert put.iv == pytest.approx(0.18) and put.iv_source == "schwab" and put.invalid_reason is None
    assert by["SPXW261123P06950000"].iv is None              # -999 is Schwab's "no value"
    assert ch.oi_date == "2026-11-19" and ch.oi_info["label"] == "OI: Schwab (Nov 19, prior session)"


def test_parse_chain_refuses_a_failed_answer():
    with pytest.raises(SourceError):
        schwab.parse_chain("SPX", payload(status="FAILED"), AS_OF, CAL)
    with pytest.raises(SourceError):
        schwab.parse_chain("SPX", payload(underlying={}, underlyingPrice=0), AS_OF, CAL)


def test_index_symbols_take_a_dollar_sign():
    assert schwab.market_symbol("spx") == "$SPX" and schwab.market_symbol("NDX") == "$NDX"
    assert schwab.market_symbol("QQQ") == "QQQ"


# ---------------------------------------------------------------- sign-in state

def test_status_walks_from_no_keys_to_connected(monkeypatch, tmp_path):
    assert schwab.status()["state"] == "no_keys" and not schwab.connected()
    keys(monkeypatch)
    assert schwab.status()["state"] == "signed_out"
    now = datetime.now(UTC)
    tokens(schwab.tokens_path(), now - timedelta(days=1))
    st = schwab.status()
    assert st["state"] == "connected" and 143 < st["hours_left"] < 145 and schwab.connected()


def test_status_warns_two_days_out_and_steps_aside_two_hours_out(monkeypatch):
    keys(monkeypatch)
    now = datetime.now(UTC)
    tokens(schwab.tokens_path(), now - timedelta(days=6))
    assert schwab.status()["state"] == "expiring" and schwab.connected()
    assert schwab.status(now=now + timedelta(hours=23))["state"] == "signed_out"


def test_keys_come_from_the_shared_env_file(monkeypatch, tmp_path):
    f = tmp_path / "other.env"
    f.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\nSCHWAB_CALLBACK_URL=https://127.0.0.1:8182\n")
    monkeypatch.setenv("SCHWAB_ENV_FILE", str(f))
    c = schwab.load_credentials()
    assert c.callback == "https://127.0.0.1:8182" and "abcd" not in repr(c)


def test_shared_env_file_can_be_named_in_the_project_env(monkeypatch, tmp_path):
    other = tmp_path / "trader.env"
    other.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\n")
    own = tmp_path / "own.env"
    own.write_text(f"SCHWAB_ENV_FILE={other}\n")
    monkeypatch.setattr(schwab, "PROJECT_ENV", own)
    c = schwab.load_credentials()
    assert c is not None and c.key == "abcd" and c.callback == "https://127.0.0.1"


def test_own_keys_get_their_own_signin_file_and_shared_keys_share(monkeypatch, tmp_path):
    monkeypatch.delenv("SCHWAB_TOKENS_DB")
    keys(monkeypatch)
    assert schwab.tokens_path().name == "edge-gex-lab.db"        # never another app's file
    monkeypatch.delenv("SCHWAB_APP_KEY")
    monkeypatch.delenv("SCHWAB_APP_SECRET")
    other = tmp_path / "trader.env"
    other.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\n")
    monkeypatch.setenv("SCHWAB_ENV_FILE", str(other))
    assert schwab.tokens_path().name == "tokens.db"              # the app whose keys these are signs in there
    other.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\nSCHWAB_TOKENS_DB=~/x/trader.db\n")
    assert schwab.tokens_path().name == "trader.db"


def test_any_schwab_error_falls_back_and_backs_off(monkeypatch):
    def locked(t, as_of):
        import sqlite3
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(schwab, "fetch_raw", locked)
    with pytest.raises(SourceError, match="OperationalError"):
        schwab.fetch_chain("SPX", AS_OF, CAL)
    assert schwab.cooling_down("SPX") and schwab.cooldown_s("SPX") == 60
    schwab._FAILS["SPX"]["failed_at"] = 1.0                       # cooldown over: try again, fail again
    with pytest.raises(SourceError):
        schwab.fetch_chain("SPX", AS_OF, CAL)
    assert schwab.cooldown_s("SPX") == 120
    schwab._FAILS["SPX"]["fails"] = 50
    assert schwab.cooldown_s("SPX") == config.SCHWAB_FAIL_COOLDOWN_MAX_S


def test_service_falls_back_on_an_unexpected_schwab_error(monkeypatch):
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(schwab, "fetch_raw", lambda *a: (_ for _ in ()).throw(ValueError("bad callback")))
    monkeypatch.setattr(service.cboe, "fetch_chain", lambda *a, **k: _stub_chain("cboe_delayed"))
    ch = service.fetch_chain("NDX", "low", now=AS_OF, cal=CAL)
    assert ch.feed == "cboe_delayed" and "Schwab is unavailable" in ch.warnings[0]


def test_etfs_cannot_be_routed_to_schwab():
    assert config.SCHWAB_TICKERS <= config.INDEX_TICKERS


def test_turned_off_by_env(monkeypatch):
    keys(monkeypatch)
    monkeypatch.setattr(config, "SCHWAB_DISABLED", True)
    assert schwab.status()["state"] == "off"


# ---------------------------------------------------------------- routing

def _stub_chain(feed):
    return Chain(ticker="SPX", as_of=AS_OF, spot=Spot(7010.0, AS_OF, feed), feed=feed, contracts=[])


def test_live_map_uses_schwab_when_connected(monkeypatch):
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(schwab, "fetch_chain", lambda t, now, cal: schwab.parse_chain(t, payload(), now, cal))
    monkeypatch.setattr(service.cboe, "fetch_chain", lambda *a, **k: pytest.fail("Cboe must not be called"))
    ch = service.fetch_chain("SPX", "low", now=AS_OF, cal=CAL)
    assert ch.feed == "schwab" and ch.contracts and ch.contracts[0].gamma is not None


def test_schwab_failure_falls_back_with_a_warning(monkeypatch):
    monkeypatch.setattr(schwab, "connected", lambda: True)

    def boom(*a):
        raise SourceError("Schwab answered 500", status=500)

    monkeypatch.setattr(schwab, "fetch_chain", boom)
    monkeypatch.setattr(service.cboe, "fetch_chain", lambda *a, **k: _stub_chain("cboe_delayed"))
    ch = service.fetch_chain("SPX", "low", now=AS_OF, cal=CAL)
    assert ch.feed == "cboe_delayed" and "Schwab is unavailable (Schwab answered 500)" in ch.warnings[0]


@pytest.mark.parametrize("kw", [{"priority": "high"}, {"strict": True}])
def test_recorder_and_strict_runs_never_use_schwab(monkeypatch, kw):
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(schwab, "fetch_chain", lambda *a: pytest.fail("the recorder must not use Schwab"))
    monkeypatch.setattr(service.cboe, "fetch_chain", lambda *a, **k: _stub_chain("cboe_delayed"))
    assert service.fetch_chain("SPX", now=AS_OF, cal=CAL, **kw).feed == "cboe_delayed"


def test_fetch_failure_starts_a_cooldown(monkeypatch):
    def bad(t, as_of):
        raise SourceError("Schwab answered 503", status=503)

    monkeypatch.setattr(schwab, "fetch_raw", bad)
    with pytest.raises(SourceError):
        schwab.fetch_chain("SPX", AS_OF, CAL)
    assert schwab.cooling_down("SPX")
    monkeypatch.setattr(schwab, "fetch_raw", lambda *a: pytest.fail("no call while cooling down"))
    with pytest.raises(SourceError):
        schwab.fetch_chain("SPX", AS_OF, CAL)


def test_data_sources_say_which_source_serves_each_ticker(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    d = service.data_sources()
    ids = [s["id"] for s in d["sources"]]
    assert ids == ["ibkr", "alpaca", "schwab", "cboe", "occ"]  # fork: IBKR row first and all(s["setup"] for s in d["sources"])
    assert d["routes"]["NDX"] == "cboe" and not d["schwab_signin"]["available"]
    keys(monkeypatch)
    tokens(schwab.tokens_path(), datetime.now(UTC) - timedelta(days=1))
    d = service.data_sources()
    assert d["routes"]["SPX"] == "schwab" and d["routes"]["NDX"] == "schwab" and d["schwab_signin"]["available"]


# ---------------------------------------------------------------- sign-in endpoints

def _client(host):
    from gexlab.api import app
    return TestClient(app, base_url="http://127.0.0.1:8240", client=(host, 50000))


def test_signin_is_refused_from_another_computer(monkeypatch):
    keys(monkeypatch)
    r = _client("192.168.1.50").post("/api/sources/schwab/login", json={"url": "https://127.0.0.1/?code=x"})
    assert r.status_code == 403


def test_signin_link_and_a_bad_paste(monkeypatch):
    keys(monkeypatch)
    c = _client("127.0.0.1")
    url = c.get("/api/sources/schwab/login").json()["url"]
    assert url.startswith(config.SCHWAB_AUTHORIZE_URL) and "redirect_uri=https%3A%2F%2F127.0.0.1" in url
    r = c.post("/api/sources/schwab/login", json={"url": "https://evil.invalid/?code=abc"})
    assert r.status_code == 400 and "Paste the whole address" in r.json()["detail"]
    assert c.post("/api/sources/schwab/login", json={"url": "https://127.0.0.1/?nocode=1"}).status_code == 400


def test_sources_endpoint_in_demo(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "1")
    d = _client("127.0.0.1").get("/api/sources").json()
    assert {s["state"] for s in d["sources"]} == {"demo"} and set(d["routes"].values()) == {"demo"}


# ---------------------------------------------------------------- Futures view (2026-12-01)

def _ndx_quarterly(spot=27400.0):
    from gexlab.engine import bsm
    from gexlab.engine.calendar import time_to_expiry
    dec = date(2026, 12, 18)
    T = time_to_expiry(AS_OF, dec, "AM")
    out = {}
    for i in range(-12, 13):
        k = spot - spot % 50 + 50 * i
        for cp, px in (("C", bsm.call_price(spot, k, T, 0.04, 0.2, 0.007)), ("P", bsm.put_price(spot, k, T, 0.04, 0.2, 0.007))):
            out[f"NDX{dec:%y%m%d}{cp}{int(k * 1000):08d}"] = {"latestQuote": {"bp": px - 1, "ap": px + 1}}
    return Spot(spot, AS_OF, "schwab", basis="last_trade"), out


def test_ndx_futures_view_uses_schwab_when_connected(monkeypatch):
    from gexlab import futures as F
    F._RATIO_CACHE.clear()
    F._BASIS_HIST.clear()
    monkeypatch.setattr(service, "utc_now", lambda: AS_OF)
    monkeypatch.setattr(service, "get_calendar", lambda now=None: CAL)
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(service, "cached_chain", lambda t: (_stub_chain("schwab"), None, False))
    monkeypatch.setattr(schwab, "quarterly_quotes", lambda *a: _ndx_quarterly())
    monkeypatch.setattr(service.cboe, "fetch_raw", lambda *a, **k: pytest.fail("Cboe must not be called"))
    out = service.futures_view("NDX")
    assert out["available"] and out["parity"]["source"] == "schwab" and out["basis"]["source"] == "parity"
    assert 0 < out["convert"]["basis"] < 200


def test_ndx_futures_view_falls_back_when_schwab_fails(monkeypatch):
    monkeypatch.setattr(service, "utc_now", lambda: AS_OF)
    monkeypatch.setattr(service, "get_calendar", lambda now=None: CAL)
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(service, "cached_chain", lambda t: (_stub_chain("schwab"), None, False))

    def boom(*a):
        raise SourceError("Schwab answered 500")

    monkeypatch.setattr(schwab, "quarterly_quotes", boom)
    called = {}

    def cboe_raw(*a, **k):
        called["cboe"] = True
        raise SourceError("Cboe HTTP 403", status=403)

    monkeypatch.setattr(service.cboe, "fetch_raw", cboe_raw)
    with pytest.raises(SourceError):
        service.futures_view("NDX")
    assert called["cboe"]


# ---------------------------------------------------------------- source picker (2026-12-01)

class _FakeAlpaca:
    def __init__(self, *a, **k):
        pass

    def fetch_chain(self, ticker, now, cal, strict=False, oi_overlay=None):
        return _stub_chain("opra")


@pytest.mark.alpaca_index
def test_only_spx_has_a_choice():
    assert service.source_choices("SPX") == ["schwab", "alpaca"]
    assert service.source_choices("NDX") == [] and service.source_choices("SPY") == []


@pytest.mark.alpaca_index
def test_picking_alpaca_keeps_spx_off_schwab(monkeypatch):
    monkeypatch.setattr(schwab, "connected", lambda: True)
    monkeypatch.setattr(schwab, "fetch_chain", lambda *a: pytest.fail("Alpaca was picked"))
    monkeypatch.setattr(service, "AlpacaSource", _FakeAlpaca)
    service.set_source_pref("SPX", "alpaca")
    assert service.source_pref("SPX") == "alpaca"
    assert service.fetch_chain("SPX", "low", now=AS_OF, cal=CAL).feed == "opra"
    service.set_source_pref("SPX", "auto")
    assert service.source_pref("SPX") == "auto"


@pytest.mark.alpaca_index
def test_picking_schwab_while_signed_out_says_so(monkeypatch):
    keys(monkeypatch)
    monkeypatch.setattr(service, "AlpacaSource", _FakeAlpaca)
    service.set_source_pref("SPX", "schwab")
    ch = service.fetch_chain("SPX", "low", now=AS_OF, cal=CAL)
    assert ch.feed == "opra" and ch.warnings[0].startswith("Schwab is unavailable (Schwab is chosen for SPX")


@pytest.mark.alpaca_index
def test_routes_and_choices_follow_the_pick(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    monkeypatch.setenv("APCA_API_KEY_ID", "test")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test")
    keys(monkeypatch)
    tokens(schwab.tokens_path(), datetime.now(UTC) - timedelta(days=1))
    d = service.data_sources()
    assert d["routes"]["SPX"] == "schwab" and d["choices"] == {"SPX": {"value": "auto",
                                                                       "options": ["auto", "schwab", "alpaca"]}}
    service.set_source_pref("SPX", "alpaca")
    d = service.data_sources()
    assert d["routes"]["SPX"] == "alpaca" and d["routes"]["NDX"] == "schwab" and d["choices"]["SPX"]["value"] == "alpaca"


@pytest.mark.alpaca_index
def test_pref_endpoint_refuses_tickers_without_a_choice(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    c = _client("127.0.0.1")
    assert c.post("/api/sources/pref", json={"ticker": "NDX", "source": "alpaca"}).status_code == 400
    assert c.post("/api/sources/pref", json={"ticker": "SPX", "source": "cboe"}).status_code == 400
    r = c.post("/api/sources/pref", json={"ticker": "spx", "source": "alpaca"})
    assert r.status_code == 200 and r.json()["choices"]["SPX"]["value"] == "alpaca"


# ---------------------------------------------------------------- pre-release audit fixes (2026-12-02)

def test_own_keys_never_take_the_shared_apps_signin_file_or_callback(monkeypatch, tmp_path):
    monkeypatch.delenv("SCHWAB_TOKENS_DB")
    other = tmp_path / "trader.env"
    other.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\nSCHWAB_TOKENS_DB=~/x/trader.db\n"
                     "SCHWAB_CALLBACK_URL=https://127.0.0.1:8182\n")
    own = tmp_path / "own.env"
    own.write_text(f"SCHWAB_APP_KEY={'k' * 32}\nSCHWAB_APP_SECRET={'s' * 16}\nSCHWAB_ENV_FILE={other}\n")
    monkeypatch.setattr(schwab, "PROJECT_ENV", own)
    c = schwab.load_credentials()
    assert not c.shared and c.key == "k" * 32 and c.callback == "https://127.0.0.1"
    assert schwab.tokens_path(c).name == "edge-gex-lab.db"      # never the other app's file


def test_shared_keys_take_the_shared_apps_callback_over_the_copied_example(monkeypatch, tmp_path):
    other = tmp_path / "trader.env"
    other.write_text("SCHWAB_APP_KEY=abcd\nSCHWAB_APP_SECRET=efgh\nSCHWAB_CALLBACK_URL=https://127.0.0.1:8182\n")
    own = tmp_path / "own.env"
    own.write_text(f"SCHWAB_APP_KEY=\nSCHWAB_CALLBACK_URL=https://127.0.0.1\nSCHWAB_ENV_FILE={other}\n")
    monkeypatch.setattr(schwab, "PROJECT_ENV", own)
    c = schwab.load_credentials()
    assert c.shared and c.callback == "https://127.0.0.1:8182"


def test_one_failing_index_leaves_the_other_on_schwab(monkeypatch):
    def ndx_breaks(t, as_of, dates=None):
        if t == "NDX":
            raise SourceError("Schwab returned no NDX contracts")
        return payload()

    monkeypatch.setattr(schwab, "fetch_raw", ndx_breaks)
    for _ in range(2):
        schwab._FAILS.get("NDX", {}).update(failed_at=1.0)      # cooldown over: NDX tries and fails again
        with pytest.raises(SourceError):
            schwab.fetch_chain("NDX", AS_OF, CAL)
        assert schwab.fetch_chain("SPX", AS_OF, CAL).feed == "schwab"
    assert schwab.cooling_down("NDX") and not schwab.cooling_down("SPX")
    assert schwab.cooldown_s("NDX") == 120                     # SPX's success did not reset NDX's backoff


@pytest.mark.alpaca_index
def test_auto_mode_warns_on_every_refresh_while_cooling_down(monkeypatch):
    monkeypatch.setattr(schwab, "connected", lambda: True)
    schwab._fail("SPX", "Schwab answered 500")
    use, why = service._use_schwab("SPX")
    assert not use and why == "Schwab answered 500"
    monkeypatch.setattr(service, "AlpacaSource", _FakeAlpaca)
    monkeypatch.setattr(schwab, "fetch_chain", lambda *a: pytest.fail("cooling down"))
    ch = service.fetch_chain("SPX", "low", now=AS_OF, cal=CAL)
    assert "Schwab is unavailable (Schwab answered 500)" in ch.warnings[0]


def test_dropping_a_chain_waits_for_a_refresh_in_flight():
    import threading
    lock = service._LOCKS.setdefault("SPX", threading.Lock())
    lock.acquire()                                             # a refresh is fetching SPX
    service._CHAINS["SPX"] = "old source"
    t = threading.Thread(target=service.invalidate_chains, args=(["SPX"],))
    t.start()
    t.join(0.2)
    assert t.is_alive() and service._CHAINS["SPX"] == "old source"
    lock.release()                                             # the refresh stores its chain, then the drop runs
    t.join(2)
    assert "SPX" not in service._CHAINS


@pytest.mark.alpaca_index
@pytest.mark.parametrize("text", ['["SPX"]', "5", '"schwab"'])
def test_a_hand_edited_prefs_file_reads_as_auto(text):
    config.SOURCE_PREFS_FILE.write_text(text, encoding="utf-8")
    assert service.source_pref("SPX") == "auto"
    service._use_schwab("SPX")


def test_a_map_cooldown_does_not_turn_off_the_futures_view(monkeypatch):
    from gexlab import futures as F
    F._RATIO_CACHE.clear()
    F._BASIS_HIST.clear()
    monkeypatch.setattr(service, "utc_now", lambda: AS_OF)
    monkeypatch.setattr(service, "get_calendar", lambda now=None: CAL)
    monkeypatch.setattr(schwab, "connected", lambda: True)
    schwab._fail("NDX", "Schwab request failed (ReadTimeout)")   # the map's NDX fetch timed out
    monkeypatch.setattr(service, "cached_chain", lambda t: (_stub_chain("schwab"), None, False))
    monkeypatch.setattr(schwab, "quarterly_quotes", lambda *a: _ndx_quarterly())
    monkeypatch.setattr(service.cboe, "fetch_raw", lambda *a, **k: pytest.fail("Cboe must not be called"))
    assert service.futures_view("NDX")["parity"]["source"] == "schwab"
