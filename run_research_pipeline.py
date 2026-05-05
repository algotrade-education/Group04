from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from src.backtest.intraday_backtest import CostModel, run_backtest
from src.data.process_intraday import FeatureConfig, build_intraday_features, save_features
from src.data.sample_market_loader import load_market_json
from src.settings import DATA_DIR, config, logger
from src.strategy.microstructure_momentum import StrategyParams, generate_signals
from src.strategy.regime_adaptive import RegimeAdaptiveParams, generate_regime_adaptive_signals
from src.utils.optimize import optimize_strategy


def _feature_config(overrides: dict[str, Any] | None = None) -> FeatureConfig:
    fc = {**config["features"], **(overrides or {})}
    return FeatureConfig(
        bar_minutes=int(fc["bar_minutes"]),
        fast_ema=int(fc["fast_ema"]),
        slow_ema=int(fc["slow_ema"]),
        trend_ema=int(fc["trend_ema"]),
        atr_window=int(fc["atr_window"]),
        imbalance_levels=int(fc["imbalance_levels"]),
        breakout_lookback=int(fc["breakout_lookback"]),
    )


def _strict_params() -> StrategyParams:
    return StrategyParams(
        imbalance_threshold=float(config["features"]["imbalance_threshold"]),
        min_spread_ticks=int(config["features"]["min_spread_ticks"]),
        max_spread_ticks=int(config["features"]["max_spread_ticks"]),
        breakout_lookback=int(config["features"]["breakout_lookback"]),
        cooldown_bars=int(config["features"]["cooldown_bars"]),
        stop_atr=float(config["risk"]["stop_atr"]),
        take_profit_atr=float(config["risk"]["take_profit_atr"]),
        trailing_atr=float(config["risk"]["trailing_atr"]),
        max_holding_bars=int(config["risk"]["max_holding_bars"]),
        tick_size=float(config["market"]["tick_size"]),
    )


def _regime_params() -> RegimeAdaptiveParams:
    rcfg = config.get("regime_adaptive", {})
    return RegimeAdaptiveParams(
        tick_size=float(config["market"]["tick_size"]),
        min_spread_ticks=int(config["features"]["min_spread_ticks"]),
        max_spread_ticks=int(rcfg.get("max_spread_ticks", config["features"]["max_spread_ticks"])),
        breakout_lookback=int(config["features"]["breakout_lookback"]),
        imbalance_threshold=float(rcfg.get("imbalance_threshold", config["features"]["imbalance_threshold"])),
        imbalance_persistence_bars=int(rcfg.get("imbalance_persistence_bars", 3)),
        volume_z_threshold=float(rcfg.get("volume_z_threshold", 0.25)),
        min_trend_strength=float(rcfg.get("min_trend_strength", 0.35)),
        max_dead_atr_ticks=float(rcfg.get("max_dead_atr_ticks", 2.0)),
        high_vol_atr_ticks=float(rcfg.get("high_vol_atr_ticks", 18.0)),
        range_zscore_entry=float(rcfg.get("range_zscore_entry", 1.35)),
        range_zscore_exit=float(rcfg.get("range_zscore_exit", 0.25)),
        stop_atr=float(rcfg.get("stop_atr", config["risk"]["stop_atr"])),
        take_profit_atr=float(rcfg.get("take_profit_atr", config["risk"]["take_profit_atr"])),
        trailing_atr=float(rcfg.get("trailing_atr", config["risk"]["trailing_atr"])),
        max_holding_bars=int(rcfg.get("max_holding_bars", config["risk"]["max_holding_bars"])),
        cooldown_bars=int(rcfg.get("cooldown_bars", config["features"]["cooldown_bars"])),
        allow_mean_reversion=bool(rcfg.get("allow_mean_reversion", True)),
    )


def _cost_model() -> CostModel:
    return CostModel(
        fee_per_contract=float(config["costs"]["fee_per_contract"]),
        slippage_ticks=int(config["costs"]["slippage_ticks"]),
        tick_size=float(config["market"]["tick_size"]),
        contract_multiplier=int(config["market"]["contract_multiplier"]),
        position_size=int(config["risk"].get("position_size", 6)),
        daily_loss_limit=float(config["risk"].get("daily_loss_limit", 1500000)),
        loss_cooldown_bars=int(config["risk"].get("loss_cooldown_bars", config["features"]["cooldown_bars"])),
    )


def _load_research_data() -> pd.DataFrame:
    raw_csv = DATA_DIR / config["data"].get("raw_ticks_csv", "raw_ticks.csv")
    if raw_csv.exists():
        return pd.read_csv(raw_csv)

    existing_features = DATA_DIR / config["data"]["intraday_features_csv"]
    if existing_features.exists():
        df = pd.read_csv(existing_features)
        if len(df) > 10:
            return df

    raw_path = Path(__file__).resolve().parent / config["sample_data"]["input_json"]
    return load_market_json(raw_path)


def _metrics_row(strategy: str, side: str, metrics: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in metrics.items() if k != "trade_log"}
    return {"strategy": strategy, "evaluation": side, **clean}


def _split_report(name: str, signals: pd.DataFrame, costs: CostModel) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if len(signals) < 200:
        return rows
    split = int(len(signals) * 0.7)
    for label, part in [("train", signals.iloc[:split]), ("test", signals.iloc[split:])]:
        _, metrics = run_backtest(part, costs, side_filter="both")
        rows.append(_metrics_row(name, label, metrics))
    return rows


def _write_report(
    report_path: Path,
    comparison: pd.DataFrame,
    data_rows: int,
    optimization_note: str,
) -> None:
    lines = [
        "# VN30F Regime-Adaptive Strategy Research Report",
        "",
        "## Allowed Algotrade strategy families",
        "",
        "This implementation maps to Price Momentum, Mean Reversion, and Sniffing / large-volume behavior tracking from the Algotrade Knowledge Hub strategy overview.",
        "",
        "## Improved hypothesis",
        "",
        "VN30F short-horizon momentum is only worth trading when the market is in a tradable trending regime and the move is confirmed by persistent order-book imbalance plus above-normal matched volume. In ranging regimes, small mean-reversion trades are allowed only when price is stretched from VWAP/rolling mean and book pressure turns back toward the mean. Dead, high-volatility unstable, and wide-spread regimes stay flat.",
        "",
        "## Risk controls",
        "",
        "- Signal direction remains -1, 0, or +1.",
        "- Backtest and live default quantity is 6 contracts.",
        "- One position at a time, no same-direction stacking.",
        "- Next-bar fills are simulated at bid/ask plus slippage.",
        "- Fees, spread, slippage, stop loss, take profit, trailing exit, maximum holding time, daily loss limit, and losing-trade cooldown are included.",
        "",
        "## Backtest comparison",
        "",
    ]
    if comparison.empty:
        lines.append("No comparison rows were produced.")
    else:
        display_cols = [
            "strategy",
            "evaluation",
            "trades",
            "net_pnl",
            "win_rate",
            "profit_factor",
            "max_drawdown",
            "sharpe_like",
            "long_net_pnl",
            "short_net_pnl",
        ]
        lines.append("```text")
        lines.append(comparison[display_cols].to_string(index=False))
        lines.append("```")

    lines.extend(
        [
            "",
            "## Weaknesses",
            "",
            f"- Local research dataset rows available: {data_rows}.",
            "- If this count is small, the result is an infrastructure test, not evidence of edge.",
            "- The strategy can miss large moves when imbalance persistence or volume confirmation is too strict.",
            "- Mean reversion can fail badly in a trend shock; high-volatility and stop filters reduce but do not remove that risk.",
            f"- Parameter stability: {optimization_note}",
            "",
            "## Decision",
            "",
            "Not ready for strict paper trading from the local dataset alone. Ready for more backtesting once several weeks or months of intraday VN30F data are added to data/raw_ticks.csv.",
            "",
        ]
    )
    report_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    raw_df = _load_research_data()
    features = build_intraday_features(raw_df, _feature_config())
    feature_path = save_features(features, DATA_DIR / config["data"]["intraday_features_csv"])

    strategies = {
        "baseline_demo_simple_momentum": generate_signals(features, _strict_params(), demo_mode=True),
        "baseline_strict_momentum_breakout": generate_signals(features, _strict_params(), demo_mode=False),
        "improved_regime_adaptive": generate_regime_adaptive_signals(features, _regime_params()),
    }

    costs = _cost_model()
    rows: list[dict[str, Any]] = []
    for name, signals in strategies.items():
        signals.to_csv(DATA_DIR / f"signals_{name}.csv", index=False)
        if name == "improved_regime_adaptive":
            signals.to_csv(DATA_DIR / config["data"]["signals_csv"], index=False)
        for side_filter in ["both", "long", "short"]:
            backtest_df, metrics = run_backtest(signals, costs, side_filter=side_filter)  # type: ignore[arg-type]
            backtest_df.to_csv(DATA_DIR / f"backtest_{name}_{side_filter}.csv", index=False)
            metrics["trade_log"].to_csv(DATA_DIR / f"trades_{name}_{side_filter}.csv", index=False)
            rows.append(_metrics_row(name, side_filter, metrics))
        rows.extend(_split_report(name, signals, costs))

    comparison = pd.DataFrame(rows)
    comparison.to_csv(DATA_DIR / "strategy_comparison.csv", index=False)
    comparison.to_csv(DATA_DIR / "backtest_results.csv", index=False)

    if len(raw_df) >= 200:
        opt_df = optimize_strategy(raw_df, config)
        opt_df.to_csv(DATA_DIR / "optimization_results.csv", index=False)
        optimization_note = "completed; inspect data/optimization_results.csv for stability, not just top PnL."
    else:
        optimization_note = "skipped because fewer than 200 bars are available locally."

    report_path = DATA_DIR / "research_report.md"
    _write_report(report_path, comparison, len(raw_df), optimization_note)

    logger.info("Saved features -> %s", feature_path)
    logger.info("Saved comparison -> %s", DATA_DIR / "strategy_comparison.csv")
    logger.info("Saved report -> %s", report_path)


if __name__ == "__main__":
    main()
