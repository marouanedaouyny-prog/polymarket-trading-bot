"""
Timestamped Replay Store for deterministic no-leakage simulation.

Persists market observations chronologically and enforces that
future outcomes are never exposed to a strategy at observation_ts.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Iterator


def normalize_utc_iso(ts: Optional[str]) -> Optional[str]:
    """Normalize a timestamp to canonical ISO-8601 UTC ('T' separator, '+00:00' offset).

    Handles Postgres/Gamma formats like "2026-12-20 01:17:47.328983+00"
    and ISO strings like "2026-12-20T01:17:47Z". Returns None on failure.
    """
    if ts is None:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _parse_ts(ts: str) -> datetime:
    """Parse an ISO timestamp string, returning datetime.min on failure.

    Uses normalize_utc_iso first so Postgres formats (space separator,
    "+00" offset) parse correctly; comparison is on parsed datetimes.
    """
    normalized = normalize_utc_iso(ts)
    if normalized is None:
        return datetime.min
    try:
        return datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return datetime.min


class ReplayStore:
    """
    Lightweight SQLite/JSONL replay store for deterministic
    no-leakage simulation persisting timestamped observations.

    Each observation is stored with observation_ts and optional
    resolved_outcome/resolved_ts. The iterator strips resolved_outcome
    whenever resolved_ts > observation_ts or the observation is unsettled.
    """

    def __init__(self, db_path: str = "data/shadow/replay.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        """Initialize database tables"""
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()

        c.execute('''
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_ts TEXT NOT NULL,
                market_id TEXT NOT NULL,
                condition_id TEXT,
                yes_token_id TEXT,
                no_token_id TEXT,
                domain TEXT,
                category TEXT,
                resolution_criteria TEXT,
                resolution_rules_verified INTEGER DEFAULT 0,
                resolved_outcome INTEGER,
                resolved_ts TEXT,
                full_orderbook_depth_json TEXT,
                trades_json TEXT,
                volume REAL,
                liquidity REAL,
                metadata_json TEXT DEFAULT '{}',
                created_ts TEXT DEFAULT (datetime('now'))
            )
        ''')

        c.execute("PRAGMA table_info(observations)")
        columns = [col[1] for col in c.fetchall()]
        if "metadata_json" not in columns:
            c.execute("ALTER TABLE observations ADD COLUMN metadata_json TEXT DEFAULT '{}'")

        c.execute('''
            CREATE TABLE IF NOT EXISTS replay_metadata (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')

        conn.commit()
        conn.close()

    def persist_observation(
        self,
        observation_ts: str,
        market_id: str,
        condition_id: Optional[str] = None,
        yes_token_id: Optional[str] = None,
        no_token_id: Optional[str] = None,
        domain: Optional[str] = None,
        category: Optional[str] = None,
        resolution_criteria: Optional[str] = None,
        resolution_rules_verified: bool = False,
        resolved_outcome: Optional[int] = None,
        resolved_ts: Optional[str] = None,
        full_orderbook_depth: Optional[Dict] = None,
        trades: Optional[List[Dict]] = None,
        volume: Optional[float] = None,
        liquidity: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """Persist one timestamped observation."""
        observation_ts = normalize_utc_iso(observation_ts) or observation_ts
        resolved_ts = normalize_utc_iso(resolved_ts) if resolved_ts is not None else None
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()

        c.execute('''
            INSERT INTO observations
            (observation_ts, market_id, condition_id, yes_token_id, no_token_id,
             domain, category, resolution_criteria, resolution_rules_verified,
             resolved_outcome, resolved_ts, full_orderbook_depth_json,
             trades_json, volume, liquidity, metadata_json)
            VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            observation_ts,
            market_id,
            condition_id,
            yes_token_id,
            no_token_id,
            domain,
            category,
            resolution_criteria,
            1 if resolution_rules_verified else 0,
            resolved_outcome,
            resolved_ts,
            json.dumps(full_orderbook_depth) if full_orderbook_depth else None,
            json.dumps(trades) if trades else None,
            volume,
            liquidity,
            json.dumps(metadata) if metadata else '{}',
        ))

        conn.commit()
        conn.close()

    def iter_observations(
        self,
        include_resolved: bool = False,
    ) -> Iterator[Dict[str, Any]]:
        """
        Iterate observations chronologically by observation_ts.

        Yields records with resolved_outcome stripped whenever
        resolved_ts > observation_ts or the observation is unsettled
        (resolved_ts is None and we treat it as not-yet-resolved).

        Parameters:
            include_resolved: If True, include resolved_outcome even
                when resolved_ts > observation_ts (default: False,
                which enforces zero look-ahead leakage).
        """
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()

        c.execute(
            "SELECT id, observation_ts, market_id, condition_id, yes_token_id, "
            "no_token_id, domain, category, resolution_criteria, "
            "resolution_rules_verified, resolved_outcome, resolved_ts, "
            "full_orderbook_depth_json, trades_json, volume, liquidity, metadata_json "
            "FROM observations ORDER BY observation_ts ASC"
        )
        rows = c.fetchall()
        conn.close()

        col_names = [
            "id", "observation_ts", "market_id", "condition_id", "yes_token_id",
            "no_token_id", "domain", "category", "resolution_criteria",
            "resolution_rules_verified", "resolved_outcome", "resolved_ts",
            "full_orderbook_depth_json", "trades_json", "volume", "liquidity", "metadata_json",
        ]

        for row in rows:
            record = dict(zip(col_names, row))
            meta_str = record.pop("metadata_json", "{}")
            try:
                record["metadata"] = json.loads(meta_str) if meta_str else {}
            except (json.JSONDecodeError, TypeError):
                record["metadata"] = {}

            # Enforce zero look-ahead leakage:
            # Strip resolved_outcome whenever resolved_ts > observation_ts
            # or when the observation is unsettled (no resolved_ts).
            if not include_resolved:
                resolved_ts = record.get("resolved_ts")
                outcome = record.get("resolved_outcome")
                if outcome is not None and (
                    resolved_ts is None
                    or _parse_ts(resolved_ts) > _parse_ts(record["observation_ts"])
                ):
                    record["resolved_outcome"] = None

            if not isinstance(record.get("full_orderbook_depth"), dict):
                _raw_ob = record.get("full_orderbook_depth_json")
                if isinstance(_raw_ob, str) and _raw_ob.strip():
                    try:
                        _parsed_ob = json.loads(_raw_ob)
                        record["full_orderbook_depth"] = _parsed_ob if isinstance(_parsed_ob, dict) else {}
                    except Exception:
                        record["full_orderbook_depth"] = {}
                else:
                    record["full_orderbook_depth"] = {}
            if not isinstance(record.get("trades"), list):
                _raw_tr = record.get("trades_json")
                if isinstance(_raw_tr, str) and _raw_tr.strip():
                    try:
                        _parsed_tr = json.loads(_raw_tr)
                        record["trades"] = _parsed_tr if isinstance(_parsed_tr, list) else []
                    except Exception:
                        record["trades"] = []
                else:
                    record["trades"] = []
            yield record

    def persist_from_jsonl(self, jsonl_path: str):
        """Persist observations from a JSONL file, one per line."""
        with open(jsonl_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self.persist_observation(
                    observation_ts=record.get("observation_ts", ""),
                    market_id=record.get("market_id", ""),
                    condition_id=record.get("condition_id"),
                    yes_token_id=record.get("yes_token_id"),
                    no_token_id=record.get("no_token_id"),
                    domain=record.get("domain"),
                    category=record.get("category"),
                    resolution_criteria=record.get("resolution_criteria"),
                    resolution_rules_verified=record.get("resolution_rules_verified", False),
                    resolved_outcome=record.get("resolved_outcome"),
                    resolved_ts=record.get("resolved_ts"),
                    full_orderbook_depth=record.get("full_orderbook_depth"),
                    trades=record.get("trades"),
                    volume=record.get("volume"),
                    liquidity=record.get("liquidity"),
                )

    def export_jsonl(self, output_path: str, include_resolved: bool = False):
        """Export all observations to a JSONL file."""
        lines = []
        for record in self.iter_observations(include_resolved=include_resolved):
            # Remove internal fields before export
            export_record = {
                "observation_ts": record["observation_ts"],
                "market_id": record["market_id"],
                "condition_id": record.get("condition_id"),
                "yes_token_id": record.get("yes_token_id"),
                "no_token_id": record.get("no_token_id"),
                "domain": record.get("domain"),
                "category": record.get("category"),
                "resolution_criteria": record.get("resolution_criteria"),
                "resolution_rules_verified": bool(record.get("resolution_rules_verified", False)),
                "resolved_outcome": record.get("resolved_outcome"),
                "resolved_ts": record.get("resolved_ts"),
                "full_orderbook_depth": json.loads(
                    record["full_orderbook_depth_json"]
                ) if record.get("full_orderbook_depth_json") else None,
                "trades": json.loads(record["trades_json"]) if record.get("trades_json") else None,
                "volume": record.get("volume"),
                "liquidity": record.get("liquidity"),
            }
            lines.append(json.dumps(export_record))

        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

    def count(self) -> int:
        """Return total number of stored observations."""
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM observations")
        result = c.fetchone()[0]
        conn.close()
        return result

    def get_unsettled_market_ids(self) -> List[str]:
        """Return distinct market_ids where resolved_outcome IS NULL."""
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()
        c.execute("SELECT DISTINCT market_id FROM observations WHERE resolved_outcome IS NULL")
        rows = c.fetchall()
        conn.close()
        return [row[0] for row in rows if row[0]]

    def update_market_resolution(
        self, market_id: str, resolved_outcome: int, resolved_ts: str
    ) -> int:
        """
        Update matching unsettled rows (resolved_outcome IS NULL) for market_id
        with resolved_outcome and resolved_ts, without modifying observation_ts
        or orderbook snapshots.
        Returns number of updated rows.
        """
        resolved_ts = normalize_utc_iso(resolved_ts) if resolved_ts is not None else resolved_ts
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()
        c.execute(
            """
            UPDATE observations
            SET resolved_outcome = ?, resolved_ts = ?
            WHERE market_id = ? AND resolved_outcome IS NULL
            """,
            (resolved_outcome, resolved_ts, market_id),
        )
        updated_count = c.rowcount
        conn.commit()
        conn.close()
        return updated_count

    def get_settled_resolutions(self) -> Dict[str, tuple[int, str]]:
        """
        Return {market_id: (resolved_outcome, resolved_ts)} for markets
        with resolved_outcome IS NOT NULL AND resolved_ts IS NOT NULL.
        """
        conn = sqlite3.connect(str(self.db_path))
        c = conn.cursor()
        c.execute(
            """
            SELECT market_id, resolved_outcome, resolved_ts
            FROM observations
            WHERE resolved_outcome IS NOT NULL AND resolved_ts IS NOT NULL
            """
        )
        rows = c.fetchall()
        conn.close()
        resolutions = {}
        for market_id, outcome, r_ts in rows:
            if market_id and market_id not in resolutions:
                resolutions[market_id] = (int(outcome), r_ts)
        return resolutions
