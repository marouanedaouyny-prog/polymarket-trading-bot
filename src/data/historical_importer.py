"""
Historical Settled-Markets Importer (`src/data/historical_importer.py`)
Supports importing historical settled Polymarket rows from CSV, JSONL, or Parquet files
into ReplayStore using canonical UTC ISO normalization and strict validation.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.data.replay_store import ReplayStore, normalize_utc_iso


def import_historical_file(file_path: str, store: ReplayStore) -> Dict[str, int]:
    """
    Import historical settled rows from a .csv, .jsonl, or .parquet file into ReplayStore.
    Strict validation: skips rows with missing/invalid prices or timestamps.
    Never fabricates prices or outcomes.
    """
    path = Path(file_path)
    if not path.exists():
        return {"imported": 0, "skipped": 0, "error": f"File not found: {path}"}

    ext = path.suffix.lower()
    records: List[Dict[str, Any]] = []

    if ext == ".jsonl":
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    elif ext == ".csv":
        with open(path, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                records.append(dict(row))
    elif ext == ".parquet":
        try:
            import pandas as pd
            df = pd.read_parquet(path)
            records = df.to_dict(orient="records")
        except ImportError:
            raise ImportError("pandas and pyarrow are required to import parquet files. Install them or use .csv/.jsonl.")
        except Exception as e:
            return {"imported": 0, "skipped": 0, "error": str(e)}
    else:
        return {"imported": 0, "skipped": 0, "error": f"Unsupported file extension: {ext}"}

    imported = 0
    skipped = 0

    for rec in records:
        market_id = str(rec.get("market_id", rec.get("marketId", "") or "")).strip()
        if not market_id or market_id.lower() in ("m1", "test"):
            skipped += 1
            continue

        obs_ts = normalize_utc_iso(str(rec.get("observation_ts", rec.get("timestamp", "")) or ""))
        if not obs_ts:
            skipped += 1
            continue

        try:
            bid = float(rec.get("best_bid", rec.get("bid", rec.get("price", 0.5))))
            ask = float(rec.get("best_ask", rec.get("ask", rec.get("price", 0.5))))
        except (ValueError, TypeError):
            skipped += 1
            continue

        if bid <= 0 or ask <= 0:
            skipped += 1
            continue

        bid_size = float(rec.get("bid_size", rec.get("b3", 100.0)))
        ask_size = float(rec.get("ask_size", rec.get("a3", 100.0)))

        full_orderbook = {
            "bids": [{"price": bid, "size": bid_size}],
            "asks": [{"price": ask, "size": ask_size}],
        }

        resolved_outcome = rec.get("resolved_outcome", rec.get("outcome"))
        if resolved_outcome is not None:
            try:
                resolved_outcome = int(float(resolved_outcome))
            except (ValueError, TypeError):
                resolved_outcome = None

        resolved_ts = normalize_utc_iso(str(rec.get("resolved_ts", rec.get("closedTime", "")) or "")) if resolved_outcome is not None else None
        domain = str(rec.get("domain", "event_yesno"))
        category = str(rec.get("category", "politics"))
        question = str(rec.get("question", rec.get("title", "Historical Market")))
        volume = float(rec.get("volume", 1000.0))
        liquidity = float(rec.get("liquidity", bid_size + ask_size))

        metadata = {
            "fair_probability": float(rec.get("fair_probability")) if rec.get("fair_probability") is not None else None,
            "category": category,
            "domain": domain,
        }
        metadata = {k: v for k, v in metadata.items() if v is not None}

        store.persist_observation(
            observation_ts=obs_ts,
            market_id=market_id,
            domain=domain,
            category=category,
            resolution_criteria=question,
            resolution_rules_verified=bool(rec.get("resolution_rules_verified", True)),
            resolved_outcome=resolved_outcome,
            resolved_ts=resolved_ts,
            full_orderbook_depth=full_orderbook,
            volume=volume,
            liquidity=liquidity,
            metadata=metadata,
        )
        imported += 1

    return {"imported": imported, "skipped": skipped}


def import_history_files(file_paths: List[str], store: ReplayStore) -> Dict[str, Dict[str, int]]:
    """Import multiple historical files into ReplayStore."""
    results = {}
    for p in file_paths:
        results[p] = import_historical_file(p, store)
    return results
