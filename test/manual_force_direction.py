import argparse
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Manually force long/short/close orders for papertrade VN30 futures."
    )
    parser.add_argument(
        "--action",
        required=True,
        choices=["open-long", "open-short", "close-long", "close-short"],
        help=(
            "open-long = BUY, open-short = SELL, close-long = SELL, close-short = BUY. "
            "The broker/website position decides whether BUY/SELL opens or closes."
        ),
    )
    parser.add_argument(
        "--qty",
        type=int,
        default=int(os.getenv("FORCE_QTY", "5")),
        help="Contracts per order. Default: FORCE_QTY env var or 5.",
    )
    parser.add_argument(
        "--orders",
        type=int,
        default=int(os.getenv("FORCE_ORDERS", "1")),
        help="Number of separate orders to send. Total contracts = qty * orders.",
    )
    parser.add_argument(
        "--symbol",
        default=os.getenv("VN30F1M", "HNXDS:VN30F2605"),
        help="Trading symbol. Default: VN30F1M env var or HNXDS:VN30F2605.",
    )
    parser.add_argument(
        "--tick-size",
        type=float,
        default=float(os.getenv("TICK_SIZE", "0.1")),
        help="Tick size. Default: TICK_SIZE env var or 0.1.",
    )
    parser.add_argument(
        "--aggressive-ticks",
        type=int,
        default=int(os.getenv("FORCE_AGGRESSIVE_TICKS", "2")),
        help=(
            "How many ticks beyond ask/bid to price the limit order. "
            "BUY uses ask + ticks; SELL uses bid - ticks. Default: 2."
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=float(os.getenv("FORCE_ORDER_INTERVAL", "1")),
        help="Seconds between repeated orders. Default: 1.",
    )
    parser.add_argument(
        "--skip-max-check",
        action="store_true",
        help="Skip broker.get_max_placeable() capacity check before sending.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be sent but do not place orders.",
    )
    return parser.parse_args()


def side_for_action(action: str) -> str:
    if action in {"open-long", "close-short"}:
        return "BUY"
    if action in {"open-short", "close-long"}:
        return "SELL"
    raise ValueError(f"Unknown action: {action}")


def price_for_side(side: str, quote, tick_size: float, aggressive_ticks: int) -> float:
    latest = quote.latest_matched_price
    if side == "BUY":
        raw = quote.ask_price_1 or latest
        if raw is None:
            raise RuntimeError("No ask/latest price available for BUY")
        return tick_round(float(raw) + aggressive_ticks * tick_size, tick_size)

    raw = quote.bid_price_1 or latest
    if raw is None:
        raise RuntimeError("No bid/latest price available for SELL")
    return tick_round(float(raw) - aggressive_ticks * tick_size, tick_size)


async def main() -> None:
    load_dotenv()
    args = parse_args()

    if args.qty <= 0:
        raise ValueError("--qty must be positive")
    if args.orders <= 0:
        raise ValueError("--orders must be positive")

    side = side_for_action(args.action)
    total_contracts = args.qty * args.orders

    print("=" * 80)
    print("MANUAL FORCE ORDER TOOL — PAPERTRADE")
    print("=" * 80)
    print(f"Action: {args.action}")
    print(f"Side sent to broker: {side}")
    print(f"Symbol: {args.symbol}")
    print(f"Qty/order: {args.qty}")
    print(f"Number of orders: {args.orders}")
    print(f"Total contracts if all fill: {total_contracts}")
    print(f"Aggressive ticks: {args.aggressive_ticks}")
    print("Note: BUY opens/increases long or closes short; SELL opens/increases short or closes long.")
    print("Check the website Positions tab after orders are FILLED.")
    print("=" * 80)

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

    try:
        print("Connecting broker...")
        broker.connect()
        if not broker.wait_until_logged_on(timeout=10):
            raise RuntimeError(f"FIX logon failed: {broker.last_logon_error()}")

        cash = broker.get_cash_balance()
        print("Connected. Remain cash:", cash.get("remainCash"))

        for i in range(1, args.orders + 1):
            quote = await md.query(args.symbol)
            if quote is None:
                raise RuntimeError(f"No quote for {args.symbol}")

            price = price_for_side(side, quote, args.tick_size, args.aggressive_ticks)
            now = datetime.now(VN_TZ).strftime("%H:%M:%S VN")

            print(
                f"[{now}] Order {i}/{args.orders}: {args.action} -> "
                f"{side} {args.qty} {args.symbol} @ {price}"
            )
            print(
                f"Quote: latest={quote.latest_matched_price} "
                f"bid={quote.bid_price_1} ask={quote.ask_price_1}"
            )

            if not args.skip_max_check:
                check = broker.get_max_placeable(args.symbol, price, side)
                print("Max placeable check:", check)
                max_qty = int(float(check.get("maxQty", 0))) if check.get("success") else 0

                # For opening orders this protects from insufficient balance.
                # For closing an existing position, some brokers may still return 0.
                # In that case rerun with --skip-max-check only if you are sure you are closing.
                if max_qty < args.qty:
                    print(
                        f"SKIP order {i}: maxQty={max_qty} < requested qty={args.qty}. "
                        "If this is a closing order and you are sure the position exists, "
                        "rerun with --skip-max-check."
                    )
                    await asyncio.sleep(args.interval)
                    continue

            if args.dry_run:
                print("DRY RUN: not sending order.")
            else:
                cl_ord_id = broker.place_order(
                    full_symbol=args.symbol,
                    side=side,
                    qty=args.qty,
                    price=price,
                    ord_type="LIMIT",
                )
                print("Sent cl_ord_id:", cl_ord_id)

            await asyncio.sleep(args.interval)

        print("Done. Check Orders tab for FILLED/NEW/REJECTED and Positions tab for actual net position.")

    finally:
        await md.close()


if __name__ == "__main__":
    asyncio.run(main())
