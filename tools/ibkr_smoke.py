"""IBKR smoke test: prove the read-only session, spot, chain and OCC join work end to end.

Run with TWS or IB Gateway running and the API enabled:

    DATA_PROVIDER=ibkr IBKR_PORT=7497 .venv/bin/python tools/ibkr_smoke.py SPY
    # Windows: set DATA_PROVIDER=ibkr and IBKR_PORT, then .venv\\Scripts\\python tools\\ibkr_smoke.py SPY

Expected output (market open): one line per stage, ending with OK and the contract count,
for example:
    settings: 127.0.0.1:7497 client 17 (read-only)
    calendar: source=ibkr sessions=...
    SPY spot: 612.34 (ibkr, last_trade)
    SPY chain: 600 contracts, 512 with IV, feed=ibkr, OI: OCC (Dec 18, prior session)
    OK

Market closed is fine too: spot basis reads regular_close and quotes are the close's.
This script only reads market data. It never places, modifies or cancels an order.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DATA_PROVIDER", "ibkr")

from gexlab import config  # noqa: E402
from gexlab.engine.calendar import utc_now  # noqa: E402
from gexlab.sources import ibkr  # noqa: E402
from gexlab.sources.base import SourceError  # noqa: E402


def main(argv: list[str]) -> int:
    ticker = (argv[1] if len(argv) > 1 else "SPY").upper()
    settings = ibkr.load_settings()
    print(f"settings: {settings.host}:{settings.port} client {settings.client_id} (read-only)")
    if config.data_provider() != "ibkr":
        print("DATA_PROVIDER is not ibkr; set DATA_PROVIDER=ibkr and retry")
        return 2
    try:
        cal = ibkr.calendar()
        print(f"calendar: source={cal.source} sessions={len(cal.sessions)}")
        now = utc_now()
        chain = ibkr.fetch_chain(ticker, now, cal, settings=settings)
    except SourceError as e:
        print(f"FAILED: {e}")
        print("Check: TWS/IB Gateway running, API enabled, trusted IP includes this machine, "
              "port matches (TWS paper 7497 / live 7496, Gateway paper 4002 / live 4001), "
              "and market-data subscriptions cover this symbol.")
        return 1
    with_iv = sum(1 for c in chain.contracts if c.iv)
    print(f"{ticker} spot: {chain.spot.price} ({chain.spot.source}, {chain.spot.basis})")
    print(f"{ticker} chain: {len(chain.contracts)} contracts, {with_iv} with IV, feed={chain.feed}, "
          f"{(chain.oi_info or {}).get('label')}")
    for w in chain.warnings:
        print(f"warning: {w}")
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
