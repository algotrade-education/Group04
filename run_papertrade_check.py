
from __future__ import annotations

from dotenv import load_dotenv
load_dotenv()

from src.papertrade.market_data import MarketDataConfig, MarketDataConnector
from src.papertrade.papertrade_client import PapertradeClient, PapertradeConfig
from src.settings import config

import os

def main() -> None:
    pt = PapertradeClient(PapertradeConfig(**config["papertrade"]))
    md = MarketDataConnector(MarketDataConfig(**config["market_data"]))

    print("REST healthcheck:")
    print(pt.rest_healthcheck())
    print("\nPapertrade bundle:")
    print(pt.export_connection_bundle())
    print("\nMissing market-data env vars:")
    print(md.validate())
    print("DEBUG ENV:", os.getenv("PAPER_USERNAME"))


if __name__ == "__main__":
    main()
