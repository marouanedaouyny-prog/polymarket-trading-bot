"""
Weather Ensemble Scanner for Bucket 1 (Risk Mode).

Aggregates multi-model ensemble forecasts from Open-Meteo for major airport
stations (KLGA, KDAL, KORD, KATL, KMIA), integrates the Student-t (df=4)
distribution over temperature/precipitation buckets, and gates on NO price
[0.20, 0.75] plus ensemble spread and CLOB depth.

Used to identify mispriced weather markets where the ensemble-implied
probability deviates from the CLOB price by more than min_net_edge.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional

import httpx

# Airport -> (latitude, longitude) coordinates for Open-Meteo queries.
STATIONS: Dict[str, Dict[str, float]] = {
    "KLGA": {"latitude": 40.7769, "longitude": -73.8740},   # New York LaGuardia
    "KDAL": {"latitude": 32.8469, "longitude": -96.8518},   # Dallas Love Field
    "KORD": {"latitude": 41.9786, "longitude": -87.9048},   # Chicago O'Hare
    "KATL": {"latitude": 33.6407, "longitude": -84.4277},   # Atlanta Hartsfield
    "KMIA": {"latitude": 25.7932, "longitude": -80.2906},   # Miami International
}

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# Multi-model ensemble: Open-Meteo weather models.
ENSEMBLE_MODELS = ["ecmwf_ifs025", "gfs_seamless", "icon_seamless", "gem_seamless"]


@dataclass
class WeatherSignal:
    """A single weather-based trading signal."""

    station: str
    model: str
    temperature: float
    precipitation: float
    ensemble_temp: float
    ensemble_precip: float
    ensemble_std_temp: float
    ensemble_std_precip: float
    no_price: float
    depth_usd: float
    signal: str  # "buy_yes", "buy_no", or "no_trade"
    confidence: float  # 0.0 - 1.0


def student_t_cdf(x: float, df: float = 4.0) -> float:
    """Approximate Student-t CDF using a normal approximation with scaled variance.

    For df=4, variance = df/(df-2) = 2.0, so scale = sqrt(2).
    """
    scale = math.sqrt(df / (df - 2.0)) if df > 2.0 else 1.0
    z = x / scale
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def bucket_probability(
    value: float,
    bucket_low: float,
    bucket_high: float,
    ensemble_mean: float,
    ensemble_std: float,
    df: float = 4.0,
) -> float:
    """Probability that the true value falls in [bucket_low, bucket_high)
    under a Student-t ensemble centered at ensemble_mean with std ensemble_std."""
    if ensemble_std <= 0:
        return 1.0 if bucket_low <= value < bucket_high else 0.0
    z_low = (bucket_low - ensemble_mean) / ensemble_std
    z_high = (bucket_high - ensemble_mean) / ensemble_std
    return student_t_cdf(z_high, df) - student_t_cdf(z_low, df)


class WeatherEnsembleScanner:
    """Scan weather markets for ensemble-implied mispricing."""

    def __init__(
        self,
        min_net_edge: float = 0.01,
        min_depth_usd: float = 150.0,
        max_ensemble_std: float = 0.8,
        no_price_min: float = 0.20,
        no_price_max: float = 0.75,
    ) -> None:
        self.min_net_edge = min_net_edge
        self.min_depth_usd = min_depth_usd
        self.max_ensemble_std = max_ensemble_std
        self.no_price_min = no_price_min
        self.no_price_max = no_price_max

    async def scan_station(
        self,
        client: httpx.AsyncClient,
        station_id: str,
        station_coords: Dict[str, float],
        no_price: float,
        depth_usd: float,
    ) -> List[WeatherSignal]:
        """Scan a single weather station for ensemble mispricing."""
        signals: List[WeatherSignal] = []

        params = {
            "latitude": station_coords["latitude"],
            "longitude": station_coords["longitude"],
            "hourly": "temperature_2m,precipitation",
            "models": ",".join(ENSEMBLE_MODELS),
            "forecast_days": 3,
        }
        try:
            resp = await client.get(OPEN_METEO_URL, params=params, timeout=20)
            if resp.status_code != 200:
                return signals
            data = resp.json()
        except Exception:
            return signals

        hourly = data.get("hourly", {})
        times = hourly.get("time", [])
        if not times:
            return signals

        # Collect ensemble temperatures for the next 24 hours across models.
        ensemble_temps: Dict[str, List[float]] = {}
        ensemble_precips: Dict[str, List[float]] = {}
        for model in ENSEMBLE_MODELS:
            model_key = f"temperature_2m_{model}" if model != "gfs_seamless" else "temperature_2m"
            temps = hourly.get(model_key, [])
            precips = hourly.get(f"precipitation_{model}", hourly.get("precipitation", []))
            ensemble_temps[model] = temps[:24] if temps else []
            ensemble_precips[model] = precips[:24] if precips else []

        # Compute ensemble mean/std per hour across models.
        for i in range(min(24, len(times))):
            temps_at_hour = [
                ensemble_temps[m][i]
                for m in ENSEMBLE_MODELS
                if i < len(ensemble_temps.get(m, [])) and ensemble_temps[m][i] is not None
            ]
            precips_at_hour = [
                ensemble_precips[m][i]
                for m in ENSEMBLE_MODELS
                if i < len(ensemble_precips.get(m, [])) and ensemble_precips[m][i] is not None
            ]

            if len(temps_at_hour) < 2:
                continue

            ens_temp_mean = statistics.mean(temps_at_hour)
            ens_temp_std = statistics.stdev(temps_at_hour) if len(temps_at_hour) > 1 else 0.0
            ens_precip_mean = statistics.mean(precips_at_hour) if precips_at_hour else 0.0
            ens_precip_std = statistics.stdev(precips_at_hour) if len(precips_at_hour) > 1 else 0.0

            # Skip when ensemble std too low (no disagreement = no edge).
            if ens_temp_std < self.max_ensemble_std and ens_precip_std < self.max_ensemble_std:
                continue

            # NO price gate.
            if not (self.no_price_min <= no_price <= self.no_price_max):
                continue

            # Depth gate.
            if depth_usd < self.min_depth_usd:
                continue

            # Compute implied probability for canonical buckets.
            for bucket_label, bucket_low, bucket_high in [
                ("temp_above_75", 75.0, 200.0),
                ("temp_below_32", -100.0, 32.0),
                ("precip_above_0.1", 0.1, 100.0),
            ]:
                if "temp" in bucket_label:
                    ens_mean = ens_temp_mean
                    ens_std = ens_temp_std
                    value = ens_temp_mean
                else:
                    ens_mean = ens_precip_mean
                    ens_std = ens_precip_std
                    value = ens_precip_mean

                prob = bucket_probability(value, bucket_low, bucket_high, ens_mean, ens_std)

                # Implied edge vs market price.
                implied_edge = abs(prob - no_price)
                if implied_edge < self.min_net_edge:
                    continue

                signal = "buy_yes" if prob > no_price else "buy_no"
                confidence = min(0.95, implied_edge / 0.10)  # cap confidence

                signals.append(
                    WeatherSignal(
                        station=station_id,
                        model="ensemble",
                        temperature=ens_temp_mean,
                        precipitation=ens_precip_mean,
                        ensemble_temp=ens_temp_mean,
                        ensemble_precip=ens_precip_mean,
                        ensemble_std_temp=ens_temp_std,
                        ensemble_std_precip=ens_precip_std,
                        no_price=no_price,
                        depth_usd=depth_usd,
                        signal=signal,
                        confidence=confidence,
                    )
                )

        return signals

    async def scan_all_stations(
        self,
        client: httpx.AsyncClient,
        market_data: Dict[str, Dict[str, float]],
    ) -> List[WeatherSignal]:
        """Scan all configured stations for weather mispricing.

        market_data maps station_id -> {"no_price": float, "depth_usd": float}.
        """
        signals: List[WeatherSignal] = []
        tasks = []
        for station_id, coords in STATIONS.items():
            if station_id not in market_data:
                continue
            md = market_data[station_id]
            tasks.append(
                self.scan_station(
                    client,
                    station_id,
                    coords,
                    md["no_price"],
                    md["depth_usd"],
                )
            )
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                continue
            signals.extend(result)
        return signals
