import asyncio
import csv
import os
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from dotenv import load_dotenv

from paperbroker.client import PaperBrokerClient
from paperbroker.market_data import RedisMarketDataClient
from src.data.process_intraday import FeatureConfig, build_intraday_features
from src.strategy.microstructure_momentum import StrategyParams, generate_signals

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def tick_round(price: float, tick_size: float) -> float:
    return round(round(price / tick_size) * tick_size, 1)


def in_vn30_session(dt_vn: datetime) -> bool:
    """VN30 daytime sessions in Vietnam time.

    The container/terminal may print UTC time, e.g. 03:22 UTC = 10:22 VN.
    This function always checks Asia/Ho_Chi_Minh time.
    """
    if dt_vn.weekday() >= 5:
        return False
    t = dt_vn.time()
    morning = time(8, 45) <= t <= time(11, 30)
    afternoon = time(13, 0) <= t <= time(14, 45)
    return morning or afternoon


def load_project_config() -> dict:
    with open("config/config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_feature_cfg(cfg: dict) -> FeatureConfig:
    fc = cfg["features"]
    return FeatureConfig(
        bar_minutes=int(fc["bar_minutes"]),
        fast_ema=int(fc["fast_ema"]),
        slow_ema=int(fc["slow_ema"]),
        trend_ema=int(fc["trend_ema"]),
        atr_window=int(fc["atr_window"]),
        imbalance_levels=int(fc["imbalance_levels"]),
        breakout_lookback=int(fc["breakout_lookback"]),
    )


def make_strategy_params(cfg: dict) -> StrategyParams:
    fc = cfg["features"]
    rc = cfg["risk"]
    mc = cfg["market"]
    return StrategyParams(
        imbalance_threshold=float(fc["imbalance_threshold"]),
        min_spread_ticks=int(fc["min_spread_ticks"]),
        max_spread_ticks=int(fc["max_spread_ticks"]),
        breakout_lookback=int(fc["breakout_lookback"]),
        cooldown_bars=int(fc["cooldown_bars"]),
        stop_atr=float(rc["stop_atr"]),
        take_profit_atr=float(rc["take_profit_atr"]),
        trailing_atr=float(rc["trailing_atr"]),
        max_holding_bars=int(rc["max_holding_bars"]),
        tick_size=float(mc["tick_size"]),
    )


def append_log(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "ts", "event", "symbol", "side", "qty", "price", "cl_ord_id",
        "strategy_prev_pos", "strategy_curr_pos", "note",
    ]
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerow(row)


async def main() -> None:
    load_dotenv()
    cfg = load_project_config()

    symbol = os.getenv("VN30F1M", "HNXDS:VN30F2605")
    desired_qty = int(os.getenv("STRATEGY_QTY", "1"))
    poll_seconds = float(os.getenv("STRATEGY_POLL_SECONDS", "3"))
    max_bars = int(os.getenv("STRATEGY_MAX_BARS", "600"))
    demo_mode = os.getenv("STRATEGY_DEMO_MODE", "1") == "1"
    check_session = os.getenv("STRATEGY_CHECK_SESSION", "1") == "1"
    one_order_per_run = os.getenv("STRATEGY_ONE_ORDER_PER_RUN", "1") == "1"
    # If the strategy gives no signal because price is frozen/flat,
    # this sends ONE safe proof order after warm-up instead of spamming orders.
    proof_order_if_flat = os.getenv("STRATEGY_PROOF_ORDER_IF_FLAT", "1") == "1"
    proof_side = os.getenv("STRATEGY_PROOF_SIDE", "BUY").upper().strip()
    if proof_side not in {"BUY", "SELL"}:
        proof_side = "BUY"
    out_log = Path("data/live_trade_log.csv")

    feature_cfg = make_feature_cfg(cfg)
    strategy_params = make_strategy_params(cfg)
    tick_size = float(cfg["market"]["tick_size"])

    # Demo mode is for proving the full paper-trade pipeline, so keep warm-up short.
    # Strict mode uses enough bars for the real indicators.
    if demo_mode:
        warmup_bars = int(os.getenv("STRATEGY_WARMUP_BARS", "3"))
    else:
        warmup_bars = max(
            feature_cfg.trend_ema,
            feature_cfg.atr_window + 2,
            feature_cfg.breakout_lookback + 2,
            feature_cfg.slow_ema + 2,
        )

    redis_client = RedisMarketDataClient(
        host=os.getenv("MARKET_REDIS_HOST"),
        port=int(os.getenv("MARKET_REDIS_PORT", "6379")),
        password=os.getenv("MARKET_REDIS_PASSWORD"),
        merge_updates=True,
    )

    broker = PaperBrokerClient(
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

    waiting_for_order_response = False
    order_sent_this_run = False

    def on_order_accepted(**kw):
        nonlocal waiting_for_order_response
        waiting_for_order_response = False
        print("ORDER ACCEPTED:", kw)
        append_log(out_log, {
            "ts": now_vn().isoformat(timespec="seconds"), "event": "order_accepted",
            "symbol": symbol, "side": kw.get("side", ""), "qty": kw.get("qty", ""),
            "price": kw.get("price", ""), "cl_ord_id": kw.get("cl_ord_id", ""),
            "strategy_prev_pos": "", "strategy_curr_pos": "", "note": str(kw),
        })

    def on_order_rejected(**kw):
        nonlocal waiting_for_order_response
        waiting_for_order_response = False
        print("ORDER REJECTED:", kw)
        append_log(out_log, {
            "ts": now_vn().isoformat(timespec="seconds"), "event": "order_rejected",
            "symbol": symbol, "side": kw.get("side", ""), "qty": kw.get("qty", ""),
            "price": kw.get("price", ""), "cl_ord_id": kw.get("cl_ord_id", ""),
            "strategy_prev_pos": "", "strategy_curr_pos": "", "note": str(kw),
        })

    broker.on("fix:order:accepted", on_order_accepted)
    broker.on("fix:order:rejected", on_order_rejected)

    print("Connecting broker...")
    broker.connect()
    if not broker.wait_until_logged_on(timeout=10):
        raise RuntimeError(f"FIX logon failed: {broker.last_logon_error()}")

    cash = broker.get_cash_balance()
    print("Connected. Remain cash:", cash.get("remainCash"))
    print(
        f"Running {symbol} | demo_mode={demo_mode} | warmup_bars={warmup_bars} | "
        f"check_session={check_session} | one_order_per_run={one_order_per_run} | "
        f"proof_order_if_flat={proof_order_if_flat}"
    )

    bars: list[dict] = []
    last_bucket = None
    tracked_position = 0

    try:
        while True:
            current_vn = now_vn()
            if check_session and not in_vn30_session(current_vn):
                print(f"[{current_vn.strftime('%H:%M:%S')} VN] Outside VN30 trading session; waiting...")
                await asyncio.sleep(30)
                continue

            quote = await redis_client.query(symbol)
            if quote is None or quote.latest_matched_price is None:
                print(f"[{current_vn.strftime('%H:%M:%S')} VN] No quote yet; waiting...")
                await asyncio.sleep(poll_seconds)
                continue

            bucket = floor_minute(current_vn)
            bar = {
                "datetime": bucket.isoformat(sep=" "),
                "last_price": float(quote.latest_matched_price),
                "bid_price_1": quote.bid_price_1,
                "bid_quantity_1": quote.bid_quantity_1,
                "ask_price_1": quote.ask_price_1,
                "ask_quantity_1": quote.ask_quantity_1,
                "bid_price_2": quote.bid_price_2,
                "bid_quantity_2": quote.bid_quantity_2,
                "ask_price_2": quote.ask_price_2,
                "ask_quantity_2": quote.ask_quantity_2,
                "bid_price_3": quote.bid_price_3,
                "bid_quantity_3": quote.bid_quantity_3,
                "ask_price_3": quote.ask_price_3,
                "ask_quantity_3": quote.ask_quantity_3,
                "total_matched_quantity": quote.total_matched_quantity,
            }

            if last_bucket == bucket and bars:
                bars[-1] = bar
            else:
                bars.append(bar)
                last_bucket = bucket
                bars = bars[-max_bars:]

            print(f"[{current_vn.strftime('%H:%M:%S')} VN] px={bar['last_price']} bars={len(bars)}")

            if len(bars) < warmup_bars:
                await asyncio.sleep(poll_seconds)
                continue

            df = pd.DataFrame(bars)
            features = build_intraday_features(df, feature_cfg)
            signals = generate_signals(features, strategy_params, demo_mode=demo_mode)
            latest = signals.iloc[-1]
            target_position = int(latest["position"])

            print(
                "DEBUG:",
                "tracked_pos=", tracked_position,
                "target_pos=", target_position,
                "price=", latest.get("last_price"),
                "bid=", latest.get("bid_price_1"),
                "ask=", latest.get("ask_price_1"),
                "entry=", latest.get("entry_reason"),
                "exit=", latest.get("exit_reason"),
            )

            if waiting_for_order_response:
                await asyncio.sleep(poll_seconds)
                continue

            if one_order_per_run and order_sent_this_run:
                print("One order already sent this run; waiting. Restart only after checking/canceling pending orders.")
                await asyncio.sleep(30)
                continue

            if target_position == tracked_position:
                if proof_order_if_flat and demo_mode and tracked_position == 0:
                    side = proof_side
                    if side == "BUY":
                        raw_price = latest.get("ask_price_1") or latest.get("last_price")
                        target_position = 1
                        event = "proof_enter_long_flat_market"
                    else:
                        raw_price = latest.get("bid_price_1") or latest.get("last_price")
                        target_position = -1
                        event = "proof_enter_short_flat_market"
                    note = "flat_market_proof_order: no momentum signal because price did not move"
                else:
                    await asyncio.sleep(poll_seconds)
                    continue

            elif tracked_position == 0 and target_position == 1:
                side = "BUY"
                raw_price = latest.get("ask_price_1") or latest.get("last_price")
                event = "enter_long"
                note = str(latest.get("entry_reason", ""))
            elif tracked_position == 0 and target_position == -1:
                side = "SELL"
                raw_price = latest.get("bid_price_1") or latest.get("last_price")
                event = "enter_short"
                note = str(latest.get("entry_reason", ""))
            elif tracked_position == 1 and target_position == 0:
                side = "SELL"
                raw_price = latest.get("bid_price_1") or latest.get("last_price")
                event = "exit_long"
                note = str(latest.get("exit_reason", ""))
            elif tracked_position == -1 and target_position == 0:
                side = "BUY"
                raw_price = latest.get("ask_price_1") or latest.get("last_price")
                event = "exit_short"
                note = str(latest.get("exit_reason", ""))
            else:
                print(f"Position jump {tracked_position} -> {target_position}; syncing tracker only.")
                tracked_position = target_position
                await asyncio.sleep(poll_seconds)
                continue

            price = tick_round(float(raw_price), tick_size)
            limit_check = broker.get_max_placeable(symbol, price, side)
            max_qty = int(float(limit_check.get("maxQty", 0))) if limit_check.get("success") else 0
            qty = min(desired_qty, max_qty)

            if qty <= 0:
                print(f"SKIP: no capacity for {side} {symbol} @ {price}; check={limit_check}")
                append_log(out_log, {
                    "ts": current_vn.isoformat(timespec="seconds"), "event": "signal_skipped_no_capacity",
                    "symbol": symbol, "side": side, "qty": 0, "price": price, "cl_ord_id": "",
                    "strategy_prev_pos": tracked_position, "strategy_curr_pos": target_position,
                    "note": f"{event} | {note} | {limit_check}",
                })
                await asyncio.sleep(poll_seconds)
                continue

            print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price}")
            waiting_for_order_response = True
            cl_ord_id = broker.place_order(
                full_symbol=symbol,
                side=side,
                qty=qty,
                price=price,
                ord_type="LIMIT",
            )
            append_log(out_log, {
                "ts": current_vn.isoformat(timespec="seconds"), "event": event,
                "symbol": symbol, "side": side, "qty": qty, "price": price,
                "cl_ord_id": cl_ord_id, "strategy_prev_pos": tracked_position,
                "strategy_curr_pos": target_position, "note": note,
            })
            tracked_position = target_position
            order_sent_this_run = True
            await asyncio.sleep(poll_seconds)

    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        await redis_client.close()
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())
