"""Shared test helpers for the public edition."""
from datetime import date, timedelta

import pytest

from gexlab import config as gconfig
from gexlab.engine.calendar import TradingCalendar


def pytest_configure(config):  # noqa: D103
    config.addinivalue_line("markers", "alpaca_index: run with SPX on Alpaca (config.ALPACA_INDEX)")


@pytest.fixture(autouse=True)
def _straddle_anchor_in_tmp(monkeypatch, tmp_path):
    """No test writes a straddle move anchor into the real data/levels folder."""
    from gexlab import straddle
    monkeypatch.setattr(straddle, "_path",
                        lambda ticker, d: tmp_path / "levels" / f"{ticker.upper()}_{d.isoformat()}_straddle.json")


@pytest.fixture(autouse=True)
def _heat_minutes_in_tmp(monkeypatch, tmp_path):
    """No test reads or writes the real saved minutes of the heat views."""
    monkeypatch.setattr(gconfig, "HEAT_DIR", tmp_path / "heat")


@pytest.fixture(autouse=True)
def _no_update_check(monkeypatch):
    """Tests never ask GitHub for releases; test_update_check turns it back on with an injected fetch."""
    monkeypatch.setenv("GEXLAB_NO_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def _no_schwab(monkeypatch, tmp_path):
    """Tests never see your Schwab keys or sign-in: keys come only from what a test sets, and the sign-in file is
    a fresh path under tmp_path."""
    from gexlab.sources import schwab
    for k in ("SCHWAB_APP_KEY", "SCHWAB_APP_SECRET", "SCHWAB_CALLBACK_URL", "SCHWAB_ENV_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SCHWAB_TOKENS_DB", str(tmp_path / "schwab_tokens.db"))
    monkeypatch.setattr(schwab, "PROJECT_ENV", tmp_path / "no_project.env")
    monkeypatch.setattr(gconfig, "SOURCE_PREFS_FILE", tmp_path / "source_prefs.json")
    monkeypatch.setattr(schwab, "_STATE", {"client": None, "client_key": None, "last_error": None,
                                           "last_ok": None})
    monkeypatch.setattr(schwab, "_FAILS", {})


@pytest.fixture(autouse=True)
def _index_source(request, monkeypatch):
    """Most tests were written when SPX came from Cboe and test that path with SPX payloads. They keep it.
    Tests marked `alpaca_index` run with SPX on Alpaca (config.ALPACA_INDEX, the default since 2026-11-20)."""
    if request.node.get_closest_marker("alpaca_index"):
        return
    monkeypatch.setattr(gconfig, "ALPACA_INDEX", {})
    monkeypatch.setattr(gconfig, "CBOE_TICKERS", {"SPX", "NDX"})
    monkeypatch.setattr(gconfig, "OI_SOURCE", "cboe")      # their OI overlay tests are Cboe's; OCC has its own


def exchange_cal(start=date(2026, 9, 1), end=date(2026, 11, 30), closes=None):
    """An exchange calendar shaped like Alpaca's /v2/calendar (weekdays, optional early closes)."""
    rows, d = [], start
    while d <= end:
        if d.weekday() < 5:
            rows.append({"date": d.isoformat(), "open": "09:30", "close": (closes or {}).get(d, "16:00")})
        d += timedelta(days=1)
    cal = TradingCalendar.from_alpaca(rows)
    cal.covered = (start, end)
    return cal


@pytest.fixture(autouse=True)
def _no_ibkr(monkeypatch, tmp_path):
    """Tests never see a developer's IBKR provider choice or .env: provider defaults to Alpaca
    unless a test sets DATA_PROVIDER itself, and IBKR settings read an empty .env path."""
    for k in ("DATA_PROVIDER", "GEXLAB_DATA_PROVIDER", "IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID",
              "IBKR_MARKET_DATA_TYPE", "IBKR_MAX_LINES", "IBKR_MAX_CONTRACTS", "IBKR_CORE_BAND", "IBKR_STRIKE_BAND",
              "IBKR_WINDOW_DAYS", "IBKR_SNAPSHOT_WAIT_S", "IBKR_CONNECT_TIMEOUT_S",
              "IBKR_REQUEST_TIMEOUT_S", "IBKR_READONLY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(gconfig, "_DOTENV_PATH", tmp_path / "no_project.env")
    monkeypatch.setattr(gconfig, "_dotenv_cache", {"mtime": None, "values": {}})
    from gexlab.sources import ibkr
    monkeypatch.setattr(ibkr, "PROJECT_ENV", tmp_path / "no_project.env")
    monkeypatch.setattr(ibkr, "_STATE", {"last_error": None, "last_ok": None})
    monkeypatch.setattr(ibkr, "_FAILS", {})
    monkeypatch.setattr(ibkr, "_LISTINGS", {})
