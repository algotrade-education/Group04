import asyncio
import csv
import os
from datetime import datetime, time
from pathlib import Path

import pandas as pd
import yaml
from dotenv import load_dotenv

from paperbroker.client import PaperBrokerClient
from paperbroker.market_data import RedisMarketDataClient
from src.data.process_intraday import FeatureConfig, build_intraday_features
from src.strategy.microstructure_momentum import StrategyParams, generate_signals


def floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def tick_round(price: float, tick_size: float) -> float:
    return round(round(price / tick_size) * tick_size, 1)


def in_vn30_session(now: datetime) -> bool:
    t = now.time()
    return (time(8, 45) <= t <= time(11, 30)) or (time(13, 0) <= t <= time(14, 45))


def load_project_config() -> dict:
    with open("config/config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_feature_cfg(cfg: dict) -> FeatureConfig:
    fc = cfg["features"]
    return FeatureConfig(
        bar_minutes=int(fc["bar_minutes"]), fast_ema=int(fc["fast_ema"]),
        slow_ema=int(fc["slow_ema"]), trend_ema=int(fc["trend_ema"]),
        atr_window=int(fc["atr_window"]), imbalance_levels=int(fc["imbalance_levels"]),
        breakout_lookback=int(fc["breakout_lookback"]),
    )


def make_strategy_params(cfg: dict) -> StrategyParams:
    fc, rc, mc = cfg["features"], cfg["risk"], cfg["market"]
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
    fields = ["ts", "event", "symbol", "side", "qty", "price", "cl_ord_id", "strategy_prev_pos", "strategy_curr_pos", "note"]
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerow(row)


async def main():
    load_dotenv()
    cfg = load_project_config()

    symbol = os.getenv("VN30F1M", "HNXDS:VN30F2605")
    desired_qty = int(os.getenv("STRATEGY_QTY", "1"))
    poll_seconds = float(os.getenv("STRATEGY_POLL_SECONDS", "3"))
    max_bars = int(os.getenv("STRATEGY_MAX_BARS", "600"))
    demo_mode = os.getenv("STRATEGY_DEMO_MODE", "1") == "1"
    out_log = Path("data/live_trade_log.csv")

    feature_cfg = make_feature_cfg(cfg)
    strategy_params = make_strategy_params(cfg)
    tick_size = float(cfg["market"]["tick_size"])
    warmup_bars = max(3 if demo_mode else 0, feature_cfg.slow_ema + 2, feature_cfg.atr_window + 2, feature_cfg.breakout_lookback + 2)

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

    waiting_for_order_response = {"value": False}

    def on_order_accepted(**kw):
        waiting_for_order_response["value"] = False
        print("ORDER ACCEPTED:", kw)
        append_log(out_log, {"ts": datetime.now().isoformat(timespec="seconds"), "event": "order_accepted", "symbol": symbol, "side": kw.get("side", ""), "qty": kw.get("qty", ""), "price": kw.get("price", ""), "cl_ord_id": kw.get("cl_ord_id", ""), "strategy_prev_pos": "", "strategy_curr_pos": "", "note": str(kw)})

    def on_order_rejected(**kw):
        waiting_for_order_response["value"] = False
        print("ORDER REJECTED:", kw)
        append_log(out_log, {"ts": datetime.now().isoformat(timespec="seconds"), "event": "order_rejected", "symbol": symbol, "side": kw.get("side", ""), "qty": kw.get("qty", ""), "price": kw.get("price", ""), "cl_ord_id": kw.get("cl_ord_id", ""), "strategy_prev_pos": "", "strategy_curr_pos": "", "note": str(kw)})

    broker.on("fix:order:accepted", on_order_accepted)
    broker.on("fix:order:rejected", on_order_rejected)

    print("Connecting broker...")
    broker.connect()
    if not broker.wait_until_logged_on(timeout=10):
        raise RuntimeError(f"FIX logon failed: {broker.last_logon_error()}")
    print("Connected. Remain cash:", broker.get_cash_balance().get("remainCash"))
    print(f"Running {symbol}; demo_mode={demo_mode}; warmup_bars={warmup_bars}")

    bars, last_bucket, strategy_position = [], None, 0

    try:
        while True:
            now_real = datetime.now()
            if not in_vn30_session(now_real):
                print(f"[{now_real.strftime('%H:%M:%S')}] Outside VN30 trading session; waiting...")
                await asyncio.sleep(30)
                continue

            quote = await redis_client.query(symbol)
            if quote is None or quote.latest_matched_price is None:
                await asyncio.sleep(poll_seconds)
                continue

            now = floor_minute(now_real)
            bar = {
                "datetime": now.isoformat(sep=" "),
                "last_price": float(quote.latest_matched_price),
                "bid_price_1": quote.bid_price_1, "bid_quantity_1": quote.bid_quantity_1,
                "ask_price_1": quote.ask_price_1, "ask_quantity_1": quote.ask_quantity_1,
                "bid_price_2": quote.bid_price_2, "bid_quantity_2": quote.bid_quantity_2,
                "ask_price_2": quote.ask_price_2, "ask_quantity_2": quote.ask_quantity_2,
                "bid_price_3": quote.bid_price_3, "bid_quantity_3": quote.bid_quantity_3,
                "ask_price_3": quote.ask_price_3, "ask_quantity_3": quote.ask_quantity_3,
                "total_matched_quantity": quote.total_matched_quantity,
            }

            if last_bucket == now and bars:
                bars[-1] = bar
            else:
                bars.append(bar)
                last_bucket = now
                bars = bars[-max_bars:]

            print(f"[{datetime.now().strftime('%H:%M:%S')}] px={bar['last_price']} bars={len(bars)}")
            if len(bars) < warmup_bars:
                await asyncio.sleep(poll_seconds)
                continue

            latest_signals = generate_signals(build_intraday_features(pd.DataFrame(bars), feature_cfg), strategy_params, demo_mode=demo_mode)
            target_position = int(latest_signals["position"].iloc[-1])
            latest = latest_signals.iloc[-1]
            print("DEBUG:", "target_pos=", target_position, "tracked_pos=", strategy_position, "entry=", latest.get("entry_reason"), "exit=", latest.get("exit_reason"))

            if waiting_for_order_response["value"] or target_position == strategy_position:
                await asyncio.sleep(poll_seconds)
                continue

            if strategy_position == 0 and target_position == 1:
                side, raw_price, event, note = "BUY", latest.get("ask_price_1") or latest.get("last_price"), "enter_long", latest.get("entry_reason", "")
            elif strategy_position == 0 and target_position == -1:
                side, raw_price, event, note = "SELL", latest.get("bid_price_1") or latest.get("last_price"), "enter_short", latest.get("entry_reason", "")
            elif strategy_position == 1 and target_position == 0:
                side, raw_price, event, note = "SELL", latest.get("bid_price_1") or latest.get("last_price"), "exit_long", latest.get("exit_reason", "")
            elif strategy_position == -1 and target_position == 0:
                side, raw_price, event, note = "BUY", latest.get("ask_price_1") or latest.get("last_price"), "exit_short", latest.get("exit_reason", "")
            else:
                strategy_position = target_position
                await asyncio.sleep(poll_seconds)
                continue

            price = tick_round(float(raw_price), tick_size)
            limit_check = broker.get_max_placeable(symbol, price, side)
            max_qty = int(float(limit_check.get("maxQty", 0))) if limit_check.get("success") else 0
            qty = min(desired_qty, max_qty)
            if qty <= 0:
                print(f"SKIP: no capacity for {side} {symbol} @ {price}; check={limit_check}")
                await asyncio.sleep(poll_seconds)
                continue

            print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price}")
            waiting_for_order_response["value"] = True
            cl_ord_id = broker.place_order(full_symbol=symbol, side=side, qty=qty, price=price, ord_type="LIMIT")
            append_log(out_log, {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, "symbol": symbol, "side": side, "qty": qty, "price": price, "cl_ord_id": cl_ord_id, "strategy_prev_pos": strategy_position, "strategy_curr_pos": target_position, "note": str(note)})
            strategy_position = target_position
            await asyncio.sleep(poll_seconds)

    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        await redis_client.close()
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())
