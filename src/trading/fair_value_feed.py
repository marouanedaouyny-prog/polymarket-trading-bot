"""
Fail-Closed Fair Probability Feed (`src/trading/fair_value_feed.py`)
Computes theoretical binary threshold probabilities using Black-Scholes log-normal CDF
(standard library math only — zero external dependencies) and loads external JSON research feeds.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, Optional


def estimate_binary_threshold_prob(
    spot: float,
    strike: float,
    annualized_vol: float,
    time_to_expiry_years: float,
    direction: str = "above",
) -> Optional[float]:
    """
    Estimate binary threshold option probability (probability that spot at expiry is above/below strike)
    using the exact log-normal cumulative normal formula: 0.5 * (1 + math.erf(d2 / sqrt(2))),
    using standard library math only (zero external dependencies).

    Fails closed (returns None) if any input is missing, NaN, <= 0 (for vol/time/spot/strike),
    or if direction is invalid.
    """
    if spot is None or strike is None or annualized_vol is None or time_to_expiry_years is None:
        return None

    try:
        s = float(spot)
        k = float(strike)
        v = float(annualized_vol)
        t = float(time_to_expiry_years)
    except (ValueError, TypeError):
        return None

    if math.isnan(s) or math.isnan(k) or math.isnan(v) or math.isnan(t):
        return None

    if s <= 0.0 or k <= 0.0 or v <= 0.0 or t <= 0.0:
        return None

    dir_lower = str(direction).strip().lower()
    if dir_lower not in ("above", "below"):
        return None

    try:
        # d2 = [ln(S / K) - 0.5 * v^2 * T] / [v * sqrt(T)]
        ln_sk = math.log(s / k)
        denom = v * math.sqrt(t)
        if denom == 0.0:
            return None

        d2 = (ln_sk - 0.5 * (v ** 2) * t) / denom
        cdf_d2 = 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))

        if dir_lower == "above":
            return max(0.0, min(1.0, cdf_d2))
        else:
            return max(0.0, min(1.0, 1.0 - cdf_d2))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def load_external_fair_probs(json_path: Optional[str]) -> Dict[str, float]:
    """
    Load external read-only research fair probabilities mapping market_id -> fair_probability
    from a JSON file. Returns empty dict on missing file or invalid format.
    """
    if not json_path:
        return {}

    path = Path(json_path)
    if not path.exists():
        return {}

    try:
        content = path.read_text(encoding="utf-8")
        data = json.loads(content)
        if isinstance(data, dict):
            result = {}
            for k, v in data.items():
                try:
                    p = float(v)
                    if 0.0 <= p <= 1.0:
                        result[str(k)] = p
                except (ValueError, TypeError):
                    continue
            return result
    except (json.JSONDecodeError, OSError):
        pass

    return {}
