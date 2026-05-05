from __future__ import annotations

import itertools
from typing import Any

import pandas as pd

from src.backtest.intraday_backtest import CostModel, run_backtest
from src.data.process_intraday import FeatureConfig, build_intraday_features
from src.strategy.microstructure_momentum import StrategyParams, generate_signals


def optimize_strategy(raw_df: pd.DataFrame, base_cfg: dict[str, Any]) -> pd.DataFrame:
    feature_grid = base_cfg["optimization"]
    cost_model = CostModel(
        fee_per_contract=float(base_cfg["costs"]["fee_per_contract"]),
        slippage_ticks=int(base_cfg["costs"]["slippage_ticks"]),
        tick_size=float(base_cfg["market"]["tick_size"]),
        contract_multiplier=int(base_cfg["market"]["contract_multiplier"]),
        position_size=int(base_cfg["risk"].get("position_size", 6)),
        daily_loss_limit=float(base_cfg["risk"].get("daily_loss_limit", 1500000)),
        loss_cooldown_bars=int(base_cfg["risk"].get("loss_cooldown_bars", base_cfg["features"]["cooldown_bars"])),
    )

    rows: list[dict[str, Any]] = []
    for fast_ema, slow_ema, imbalance_threshold, breakout_lookback, take_profit_atr in itertools.product(
        feature_grid["fast_ema"],
        feature_grid["slow_ema"],
        feature_grid["imbalance_threshold"],
        feature_grid["breakout_lookback"],
        feature_grid["take_profit_atr"],
    ):
        if fast_ema >= slow_ema:
            continue

        features = build_intraday_features(
            raw_df,
            FeatureConfig(
                bar_minutes=int(base_cfg["features"]["bar_minutes"]),
                fast_ema=int(fast_ema),
                slow_ema=int(slow_ema),
                trend_ema=int(base_cfg["features"]["trend_ema"]),
                atr_window=int(base_cfg["features"]["atr_window"]),
                imbalance_levels=int(base_cfg["features"]["imbalance_levels"]),
                breakout_lookback=int(breakout_lookback),
            ),
        )
        signals = generate_signals(
            features,
            StrategyParams(
                imbalance_threshold=float(imbalance_threshold),
                min_spread_ticks=int(base_cfg["features"]["min_spread_ticks"]),
                max_spread_ticks=int(base_cfg["features"]["max_spread_ticks"]),
                breakout_lookback=int(breakout_lookback),
                cooldown_bars=int(base_cfg["features"]["cooldown_bars"]),
                stop_atr=float(base_cfg["risk"]["stop_atr"]),
                take_profit_atr=float(take_profit_atr),
                trailing_atr=float(base_cfg["risk"]["trailing_atr"]),
                max_holding_bars=int(base_cfg["risk"]["max_holding_bars"]),
                tick_size=float(base_cfg["market"]["tick_size"]),
            ),
            demo_mode=False,
        )
        _, metrics = run_backtest(signals, cost_model)
        metrics = {k: v for k, v in metrics.items() if k != "trade_log"}
        rows.append(
            {
                "fast_ema": fast_ema,
                "slow_ema": slow_ema,
                "imbalance_threshold": imbalance_threshold,
                "breakout_lookback": breakout_lookback,
                "take_profit_atr": take_profit_atr,
                **metrics,
            }
        )

    return pd.DataFrame(rows).sort_values(["net_pnl", "sharpe_like"], ascending=False).reset_index(drop=True)
