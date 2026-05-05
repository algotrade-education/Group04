from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class FeatureConfig:
    bar_minutes: int = 1
    fast_ema: int = 8
    slow_ema: int = 21
    trend_ema: int = 55
    atr_window: int = 20
    imbalance_levels: int = 3
    breakout_lookback: int = 20


def build_intraday_features(df: pd.DataFrame, cfg: FeatureConfig) -> pd.DataFrame:
    work = df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"])
    work = work.sort_values("datetime").reset_index(drop=True)

    if "last_price" not in work.columns:
        if "latest_matched_price" in work.columns:
            work["last_price"] = pd.to_numeric(work["latest_matched_price"], errors="coerce")
        elif "price" in work.columns:
            work["last_price"] = pd.to_numeric(work["price"], errors="coerce")
        else:
            raise ValueError("Need one of: last_price, latest_matched_price, price")

    bid_cols = [f"bid_quantity_{i}" for i in range(1, cfg.imbalance_levels + 1) if f"bid_quantity_{i}" in work.columns]
    ask_cols = [f"ask_quantity_{i}" for i in range(1, cfg.imbalance_levels + 1) if f"ask_quantity_{i}" in work.columns]

    if bid_cols and ask_cols:
        bid_depth = work[bid_cols].apply(pd.to_numeric, errors="coerce").sum(axis=1)
        ask_depth = work[ask_cols].apply(pd.to_numeric, errors="coerce").sum(axis=1)
        denom = (bid_depth + ask_depth).replace(0, np.nan)
        work["order_imbalance"] = (bid_depth - ask_depth) / denom
    else:
        work["order_imbalance"] = 0.0

    bid_px = pd.to_numeric(work.get("bid_price_1"), errors="coerce")
    ask_px = pd.to_numeric(work.get("ask_price_1"), errors="coerce")
    work["mid_price"] = (bid_px + ask_px) / 2.0
    work["mid_price"] = work["mid_price"].fillna(work["last_price"])
    work["spread"] = ask_px - bid_px
    work["spread"] = work["spread"].fillna(0.0)

    work["ret_1"] = work["last_price"].pct_change()
    work["fast_ema"] = work["last_price"].ewm(span=cfg.fast_ema, adjust=False).mean()
    work["slow_ema"] = work["last_price"].ewm(span=cfg.slow_ema, adjust=False).mean()
    work["trend_ema"] = work["last_price"].ewm(span=cfg.trend_ema, adjust=False).mean()
    work["momentum_gap"] = work["fast_ema"] - work["slow_ema"]
    work["momentum_slope"] = work["momentum_gap"].diff()

    high_proxy = work[[c for c in ["ask_price_1", "last_price"] if c in work.columns]].max(axis=1)
    low_proxy = work[[c for c in ["bid_price_1", "last_price"] if c in work.columns]].min(axis=1)
    prev_close = work["last_price"].shift(1)
    tr = pd.concat(
        [
            high_proxy - low_proxy,
            (high_proxy - prev_close).abs(),
            (low_proxy - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    work["atr"] = tr.rolling(cfg.atr_window).mean()

    work["rolling_high"] = work["last_price"].rolling(cfg.breakout_lookback).max().shift(1)
    work["rolling_low"] = work["last_price"].rolling(cfg.breakout_lookback).min().shift(1)
    work["long_breakout"] = work["last_price"] > work["rolling_high"]
    work["short_breakout"] = work["last_price"] < work["rolling_low"]

    session_key = work["datetime"].dt.date
    if "total_matched_quantity" in work.columns:
        total_volume = pd.to_numeric(work["total_matched_quantity"], errors="coerce")
        volume_delta = total_volume.groupby(session_key).diff()
        volume_delta = volume_delta.where(volume_delta >= 0, total_volume)
        work["volume_delta"] = volume_delta.fillna(0.0)
    elif "latest_matched_quantity" in work.columns:
        work["volume_delta"] = pd.to_numeric(work["latest_matched_quantity"], errors="coerce").fillna(0.0)
    else:
        work["volume_delta"] = 0.0

    vol_window = max(cfg.atr_window, cfg.breakout_lookback)
    work["volume_ma"] = work["volume_delta"].rolling(vol_window).mean()
    vol_std = work["volume_delta"].rolling(vol_window).std().replace(0, np.nan)
    work["volume_z"] = ((work["volume_delta"] - work["volume_ma"]) / vol_std).fillna(0.0)

    typical_volume = work["volume_delta"].where(work["volume_delta"] > 0, 1.0)
    pv = work["last_price"] * typical_volume
    cum_pv = pv.groupby(session_key).cumsum()
    cum_vol = typical_volume.groupby(session_key).cumsum().replace(0, np.nan)
    work["vwap"] = (cum_pv / cum_vol).fillna(work["last_price"])

    mean_window = max(cfg.slow_ema, cfg.breakout_lookback)
    work["rolling_mean"] = work["last_price"].rolling(mean_window).mean()
    price_std = work["last_price"].rolling(mean_window).std().replace(0, np.nan)
    work["price_zscore"] = ((work["last_price"] - work["rolling_mean"]) / price_std).fillna(0.0)
    work["vwap_deviation"] = work["last_price"] - work["vwap"]

    work["atr_points"] = work["atr"].fillna(0.0)
    work["trend_strength"] = (work["momentum_gap"].abs() / work["atr"].replace(0, np.nan)).fillna(0.0)
    work["range_width"] = work["rolling_high"] - work["rolling_low"]
    work["range_atr_ratio"] = (work["range_width"] / work["atr"].replace(0, np.nan)).fillna(0.0)
    work["imbalance_ema"] = work["order_imbalance"].ewm(span=max(2, cfg.imbalance_levels), adjust=False).mean()

    return work


def save_features(df: pd.DataFrame, out_csv: str | Path) -> Path:
    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    return out_path
