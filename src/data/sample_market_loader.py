from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd


def _flatten_entry(prefix: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and "value" in value:
        return {prefix: value["value"]}
    return {prefix: value}


def load_market_json(path: str | Path) -> pd.DataFrame:
    """Load the TA sample JSON into a one-row DataFrame.

    Supports both the flattened redis_sub style and the nested redis_latest style.
    """
    path = Path(path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    row: dict[str, Any] = {"instrument": payload.get("instrument")}
    for key, value in payload.items():
        if key == "instrument":
            continue
        if key == "entries" and isinstance(value, dict):
            for entry_key, entry_value in value.items():
                row[entry_key] = entry_value
        else:
            row.update(_flatten_entry(key, value))

    ts = row.get("timestamp")
    dt_str = row.get("datetime_str")
    if ts is not None:
        row["datetime"] = pd.to_datetime(float(ts), unit="s", utc=True).tz_convert("Asia/Ho_Chi_Minh")
    elif dt_str is not None:
        row["datetime"] = pd.to_datetime(dt_str)
    else:
        row["datetime"] = pd.Timestamp.utcnow()

    return pd.DataFrame([row])
