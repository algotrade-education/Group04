import asyncio
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from paperbroker.client import PaperBrokerClient
from paperbroker.market_data import RedisMarketDataClient

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def tick_round(price: float, tick_size: float = 0.1) -> float:
    return round(round(price / tick_size) * tick_size, 1)


def make_broker() -> PaperBrokerClient:
    return PaperBrokerClient(
        default_sub_account=os.getenv("PAPER_ACCOUNT_ID_D1", "main"),
        username=os.getenv("PAPER_USERNAME"),
        password=os.getenv("PAPER_PASSWORD"),
        rest_base_url=os.getenv("PAPER_REST_BASE_URL"),
        socket_connect_host=os.getenv("SOCKET_HOST"),
        socket_connect_port=int(os.getenv("SOCKET_PORT", "5001")),
        sender_comp_id=os.getenv("SENDER_COMP_ID"),
        target_comp_id=os.getenv("TARGET_COMP_ID", "SERVER"),
        console=False,
        order_store_path="orders.db",
    )


async def main() -> None:
    load_dotenv()

    symbol = os.getenv("VN30F1M", "HNXDS:VN30F2605")
    qty = int(os.getenv("CLOSE_QTY", "5"))
    tick_size = float(os.getenv("TICK_SIZE", "0.1"))
    aggressive_ticks = int(os.getenv("CLOSE_AGGRESSIVE_TICKS", "2"))

    md = RedisMarketDataClient(
        host=os.getenv("MARKET_REDIS_HOST"),
        port=int(os.getenv("MARKET_REDIS_PORT", "6379")),
        password=os.getenv("MARKET_REDIS_PASSWORD"),
        merge_updates=True,
    )

    broker = make_broker()

    def on_order_accepted(**kw):
        print("ORDER ACCEPTED:", kw)

    def on_order_rejected(**kw):
        print("ORDER REJECTED:", kw)

    broker.on("fix:order:accepted", on_order_accepted)
    broker.on("fix:order:rejected", on_order_rejected)

    print("Connecting broker...")
    broker.connect()
    if not broker.wait_until_logged_on(timeout=10):
        raise RuntimeError(f"FIX logon failed: {broker.last_logon_error()}")

    cash = broker.get_cash_balance()
    print("Connected. Remain cash:", cash.get("remainCash"))

    quote = await md.query(symbol)
    if quote is None:
        raise RuntimeError(f"No quote for {symbol}")

    # To close a LONG position, send a SELL order.
    # Use bid price, then slightly lower by a few ticks to increase fill chance.
    raw_bid = quote.bid_price_1 or quote.latest_matched_price
    if raw_bid is None:
        raise RuntimeError("No bid/latest price available")

    price = tick_round(float(raw_bid) - aggressive_ticks * tick_size, tick_size)

    print(f"{datetime.now(VN_TZ).strftime('%H:%M:%S VN')} Closing LONG: SELL {qty} {symbol} @ {price}")
    cl_ord_id = broker.place_order(
        full_symbol=symbol,
        side="SELL",
        qty=qty,
        price=price,
        ord_type="LIMIT",
    )
    print("Sent close order cl_ord_id:", cl_ord_id)
    print("Now check the website Orders tab. You need status FILLED and Positions should become 0.")

    await asyncio.sleep(5)
    await md.close()


if __name__ == "__main__":
    asyncio.run(main())
