from __future__ import annotations

import asyncio
import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from paperbroker.market_data import RedisMarketDataClient

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def in_vn30_session(dt_vn: datetime) -> bool:
    """Return True during VN30 daytime trading sessions in Vietnam time."""
    if dt_vn.weekday() >= 5:
        return False

    t = dt_vn.time()
    morning = time(8, 45) <= t <= time(11, 30)
    afternoon = time(13, 0) <= t <= time(14, 45)
    return morning or afternoon


async def main() -> None:
    load_dotenv()

    symbol = os.getenv("VN30F1M", "HNXDS:VN30F2605")
    poll_seconds = float(os.getenv("PX_ONLY_POLL_SECONDS", "3"))
    check_session = os.getenv("PX_ONLY_CHECK_SESSION", "1") == "1"

    redis_client = RedisMarketDataClient(
        host=os.getenv("MARKET_REDIS_HOST"),
        port=int(os.getenv("MARKET_REDIS_PORT", "6379")),
        password=os.getenv("MARKET_REDIS_PASSWORD"),
        merge_updates=True,
    )

    print(f"PX ONLY PRINTER started | symbol={symbol} | poll_seconds={poll_seconds}")
    print("This script does NOT connect to broker and does NOT place orders.")

    try:
        while True:
            current_vn = now_vn()

            if check_session and not in_vn30_session(current_vn):
                print(f"[{current_vn.strftime('%H:%M:%S')} VN] Outside VN30 session; waiting...")
                await asyncio.sleep(30)
                continue

            quote = await redis_client.query(symbol)
            if quote is None or quote.latest_matched_price is None:
                print(f"[{current_vn.strftime('%H:%M:%S')} VN] No quote yet; waiting...")
                await asyncio.sleep(poll_seconds)
                continue

            px = float(quote.latest_matched_price)
            print(f"[{current_vn.strftime('%H:%M:%S')} VN] px={px}")

            await asyncio.sleep(poll_seconds)

    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        await redis_client.close()


if __name__ == "__main__":
    asyncio.run(main())
