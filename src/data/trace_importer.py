"""
Real Local Trace Importer (`src/data/trace_importer.py`)

Support importing our two real recorded JSONL schemas into ReplayStore
(skipping malformed lines or synthetic test IDs like "m1").

Schema A (`clob_snapshot_trace*.jsonl`):
  {"ts": "2026-12-17T16:55:42.338415+00:00", "sample": 1, "source": "live_clob",
   "asset": "SOL", "question": "Solana Up or Down - December 18, 11:55AM-12:00PM ET",
   "bid": 0.49, "ask": 0.51, "spread": 0.02, "b3": 246.0, "a3": 246.0, "imb": 0.0}
  -> Map to domain="crypto_updown", category="crypto", deterministic market_id from
     asset + question slug, observation_ts=ts, bids=[{"price": bid, "size": b3}],
     asks=[{"price": ask, "size": a3}], liquidity=b3+a3,
     resolution_rules_verified=False (unless explicitly verified).

Schema B (`crypto_training.jsonl`):
  {"event": "TRADE_OPENED", "domain": "crypto_math", "asset": "BTC", "market_id": "701503",
   "token_id": "...", "question": "Will Bitcoin dip to $35,000 by December 31, 2026?",
   "side": "NO", "entry_ask": 0.86, "live_ask": 0.86, "live_bid": 0.859, "spread": 0.001,
   "imbalance": 0.757, "mc_p_win": 0.7133, "timestamp": 1797292481.2723887}
  -> Convert Unix timestamp to ISO UTC observation_ts, map to domain="event_yesno",
     category="crypto", market_id, yes_token_id=token_id,
     bids=[{"price": live_bid, "size": 50.0}], asks=[{"price": live_ask, "size": 50.0}],
     preserve raw mc_p_win / imbalance in metadata
  (NEVER fabricate edge or fake resolved outcomes).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.data.replay_store import ReplayStore


_CRYPTO_UPDOWN_KEYWORDS = ("up or down", "dip to", "above", "below")
_CRYPTO_TICKERS = ("bitcoin", "ethereum", "solana", "xrp", "doge", "btc", "eth", "sol", "crypto")


def _determine_domain(market_id: str, question: str, domain: Optional[str] = None) -> str:
    """Determine domain from market_id and question text.

    Always returns either "crypto_updown" or "event_yesno".
    - Map "crypto_math" (Schema B crypto_training.jsonl) -> "event_yesno"
    - Recognize "up or down" + full asset names/tickers -> "crypto_updown"
    """
    if domain:
        lower_domain = domain.lower()
        if lower_domain in ("crypto_math",):
            return "event_yesno"
        return lower_domain if lower_domain in ("crypto_updown", "event_yesno") else "event_yesno"

    q_lower = question.lower()

    if any(kw in q_lower for kw in _CRYPTO_UPDOWN_KEYWORDS):
        if any(ticker in q_lower for ticker in _CRYPTO_TICKERS):
            return "crypto_updown"

    return "event_yesno"


def _determine_category(question: str, asset: Optional[str] = None, domain: Optional[str] = None) -> str:
    """Determine category from question/asset."""
    if domain == "crypto_updown":
        return "crypto"
    if domain == "event_yesno":
        return "crypto"
    if asset and "BTC" in asset:
        return "crypto"
    if asset and "SOL" in asset:
        return "crypto"
    return "crypto"


def _build_market_id(asset: str, question: str) -> str:
    """Build deterministic market_id from asset + question slug."""
    slug = re.sub(r'[^a-z0-9-]+', '-', f"{asset.lower()} {question.lower()}".strip())
    slug = re.sub(r'-+', '-', slug)
    slug = slug.strip('-')
    if len(slug) > 80:
        slug = slug[:80].rstrip('-')
    return slug or "unknown-market"


def import_clob_snapshot_trace(jsonl_path: str, store: ReplayStore) -> Dict[str, int]:
    """
    Import Schema A (clob_snapshot_trace*.jsonl) into ReplayStore.

    Returns {"imported": int, "skipped": int}
    """
    imported = 0
    skipped = 0

    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue

            market_id = record.get("market_id", "").strip()
            if market_id.lower() in ("m1", "test"):
                skipped += 1
                continue

            asset = record.get("asset", "")
            question = record.get("question", "")

            # Validate bid/ask
            bid = record.get("bid")
            ask = record.get("ask")
            if bid is None or ask is None:
                skipped += 1
                continue

            try:
                bid_f = float(bid)
                ask_f = float(ask)
            except (ValueError, TypeError):
                skipped += 1
                continue

            if not market_id:
                final_market_id = _build_market_id(asset, question)
            else:
                final_market_id = market_id

            # Schema A (clob_snapshot_trace): force domain="crypto_updown"
            domain = "crypto_updown"
            category = _determine_category(question, asset, domain)

            ts = record.get("ts", "")
            try:
                obs_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                observation_ts = obs_dt.isoformat()
            except (ValueError, TypeError):
                observation_ts = datetime.now(timezone.utc).isoformat()

            b3 = float(record.get("b3", 100.0))
            a3 = float(record.get("a3", 100.0))

            full_orderbook_depth = {
                "bids": [{"price": bid_f, "size": b3}],
                "asks": [{"price": ask_f, "size": a3}],
            }
            liquidity = b3 + a3
            resolution_rules_verified = bool(record.get("resolution_rules_verified", False))
            trades = record.get("trades", None)
            volume = liquidity

            metadata = {
                "imb": record.get("imb", 0.0),
                "imbalance": record.get("imbalance", record.get("imb", 0.0)),
                "spread": record.get("spread", ask_f - bid_f),
                "mc_p_win": record.get("mc_p_win"),
                "asset": asset,
                "side": record.get("side"),
            }

            store.persist_observation(
                observation_ts=observation_ts,
                market_id=final_market_id,
                domain=domain,
                category=category,
                resolution_criteria=question or f"Will {asset} go up or down?",
                resolution_rules_verified=resolution_rules_verified,
                resolved_outcome=record.get("resolved_outcome"),
                resolved_ts=record.get("resolved_ts"),
                full_orderbook_depth=full_orderbook_depth,
                trades=trades,
                volume=volume,
                liquidity=liquidity,
                metadata=metadata,
            )
            imported += 1

    return {"imported": imported, "skipped": skipped}


def import_crypto_training_jsonl(jsonl_path: str, store: ReplayStore) -> Dict[str, int]:
    """
    Import Schema B (crypto_training.jsonl) into ReplayStore.

    Returns {"imported": int, "skipped": int}
    """
    imported = 0
    skipped = 0

    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue

            market_id = record.get("market_id", "")
            if market_id.lower() == "m1":
                skipped += 1
                continue

            if not market_id or market_id.strip() == "":
                skipped += 1
                continue

            # Schema B (crypto_training.jsonl): force domain="event_yesno"
            domain = "event_yesno"
            category = "crypto"

            timestamp = record.get("timestamp", 0)
            try:
                obs_dt = datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
                observation_ts = obs_dt.isoformat()
            except (ValueError, TypeError, OSError):
                observation_ts = datetime.now(timezone.utc).isoformat()

            yes_token_id = record.get("token_id", "")

            live_bid = float(record.get("live_bid", record.get("entry_ask", 0.5)))
            live_ask = float(record.get("live_ask", record.get("entry_ask", 0.5)))

            bids = [{"price": live_bid, "size": 50.0}]
            asks = [{"price": live_ask, "size": 50.0}]
            liquidity = 50.0 + 50.0

            metadata = {
                "imbalance": float(record.get("imbalance", 0.0)),
                "mc_p_win": float(record.get("mc_p_win", 0.0)),
            }

            # Only retain fields explicitly present in the source row (never fabricate).
            if record.get("spread") is not None:
                metadata["spread"] = float(record.get("spread"))
            if record.get("side") is not None:
                metadata["side"] = record.get("side")

            resolution_rules_verified = False

            resolution_criteria = record.get("question", "Will Bitcoin dip?")

            trades = record.get("trades", None)
            if trades is None:
                side = record.get("side", "NO")
                entry_price = float(record.get("entry_ask", live_ask))
                trades = [
                    {
                        "price": entry_price,
                        "size": 50.0,
                        "side": side,
                        "event": record.get("event", "TRADE_OPENED"),
                        "order_id": record.get("order_id", ""),
                    }
                ]

            resolved_outcome = record.get("resolved_outcome")
            resolved_ts = record.get("resolved_ts")

            volume = liquidity

            store.persist_observation(
                observation_ts=observation_ts,
                market_id=market_id,
                domain=domain,
                category=category,
                resolution_criteria=resolution_criteria,
                resolution_rules_verified=resolution_rules_verified,
                resolved_outcome=resolved_outcome,
                resolved_ts=resolved_ts,
                full_orderbook_depth={"bids": bids, "asks": asks},
                trades=trades,
                volume=volume,
                liquidity=liquidity,
                metadata=metadata,
            )
            imported += 1

    return {"imported": imported, "skipped": skipped}


def import_traces(
    *jsonl_paths: str,
    store: Optional[ReplayStore] = None,
) -> Dict[str, Dict[str, int]]:
    """
    Import one or more JSONL trace files into a ReplayStore.

    Accepts both Schema A and Schema B. Auto-detects schema type.

    Returns dict mapping file path to {"imported": int, "skipped": int}
    """
    if store is None:
        import pathlib
        project_root = pathlib.Path(__file__).resolve().parents[3]
        store = ReplayStore(db_path=str(project_root / "data" / "shadow" / "replay.db"))

    results: Dict[str, Dict[str, int]] = {}

    for path in jsonl_paths:
        path = str(path)
        try:
            with open(path, "r", encoding="utf-8") as f:
                first_line = f.readline().strip()
        except (OSError, UnicodeDecodeError):
            results[path] = {"imported": 0, "skipped": 0}
            continue

        if not first_line:
            results[path] = {"imported": 0, "skipped": 0}
            continue

        try:
            first_record = json.loads(first_line)
        except json.JSONDecodeError:
            results[path] = {"imported": 0, "skipped": 0}
            continue

        # Schema A: has "source": "live_clob" and "ts" field
        if first_record.get("source") == "live_clob" or ("ts" in first_record and "bid" in first_record):
            result = import_clob_snapshot_trace(path, store)
        # Schema B: has "event" field and "domain"/"timestamp" fields
        elif first_record.get("event") == "TRADE_OPENED" or ("domain" in first_record and "timestamp" in first_record):
            result = import_crypto_training_jsonl(path, store)
        else:
            try:
                result = import_crypto_training_jsonl(path, store)
            except Exception:
                result = {"imported": 0, "skipped": 0}

        results[path] = result

    return results


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m src.data.trace_importer <file1.jsonl> [file2.jsonl ...]")
        sys.exit(1)

    paths = sys.argv[1:]
    store = ReplayStore(db_path="data/shadow/replay.db")
    results = import_traces(*paths, store=store)

    for path, result in results.items():
        print(f"{path}: imported={result['imported']}, skipped={result['skipped']}")

    total_imported = sum(r["imported"] for r in results.values())
    total_skipped = sum(r["skipped"] for r in results.values())
    print(f"\nTotal: imported={total_imported}, skipped={total_skipped}")