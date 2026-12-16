"""
Polymarket Protocol V2 primitives (2026 cutover).

Scope of this module:
  * V2 contract registry (CTF, NegRisk, PositionManager, OracleAggregator).
  * Snake_case order types and legacy-signing-field rejection.
  * Exact per-category taker fee math; maker orders pay zero fees.
  * USDC.e -> pUSD collateral wrapping + buying-power checks (fail-closed).
  * 10-second per-bucket rate-limit guard + Retry-After parsing.
  * Data API V2 client with cursor pagination and snake_case normalization.
  * CLOB V2 order/batch adapter with injectable SDK client.
  * WebSocket price feed (avoids REST polling for prices).

No live action occurs here unless an injected client is supplied. Paper mode is
the default. This module never imports an LLM and never calls an order endpoint
by itself.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from src.utils.config import config

# ---------------------------------------------------------------------------
# Order types & contracts
# ---------------------------------------------------------------------------


class OrderType(str, Enum):
    """V2 order types. Serialized as snake_case ``order_type`` kwargs."""

    FOK = "FOK"
    GTC = "GTC"
    GTD = "GTD"
    FAK = "FAK"


# V1 signing fields that must never be constructed or forwarded in V2.
LEGACY_SIGNING_FIELDS = frozenset({"nonce", "feeRateBps", "fee_rate_bps", "taker"})

# Fields we are willing to emit to a V2 SDK (snake_case only).
ALLOWED_ORDER_FIELDS = frozenset(
    {"token_id", "price", "size", "side", "order_type", "post_only", "expiration"}
)


@dataclass(frozen=True)
class V2Contracts:
    """Deployed contract registry.

    CTF/NegRisk addresses are fixed by the 2026 cutover. PositionManager and
    OracleAggregator addresses are deployment-specific and must be supplied via
    env until pinned from the official registry; empty means "not configured"
    and every consumer must fail closed rather than guess an address.
    """

    ctf_exchange: str = "0xE111180000d2663C0091e4f400237545B87B996B"
    neg_risk_exchange: str = "0xe2222d279d744050d28e00520010520000310F5912"
    position_manager: str = field(default_factory=lambda: os.getenv("V2_POSITION_MANAGER", ""))
    oracle_aggregator: str = field(default_factory=lambda: os.getenv("V2_ORACLE_AGGREGATOR", ""))

    def validate(self) -> None:
        for name in ("ctf_exchange", "neg_risk_exchange", "position_manager", "oracle_aggregator"):
            value = getattr(self, name)
            if not value or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
                raise ValueError(f"V2 contract {name} is missing or malformed")

    def as_dict(self) -> Dict[str, str]:
        return {
            "ctf_exchange": self.ctf_exchange,
            "neg_risk_exchange": self.neg_risk_exchange,
            "position_manager": self.position_manager,
            "oracle_aggregator": self.oracle_aggregator,
        }


# ---------------------------------------------------------------------------
# Fees
# ---------------------------------------------------------------------------


class TakerFeeSchedule:
    """2026 published taker fee schedule: fee = C * feeRate * p * (1 - p)."""

    CATEGORY_RATES: Dict[str, float] = {
        "crypto": 0.07,
        "5m": 0.07,
        "15m": 0.07,
        "sports": 0.05,
        "economics": 0.05,
        "culture": 0.05,
        "weather": 0.05,
        "other": 0.05,
        "politics": 0.04,
        "finance": 0.04,
        "mentions": 0.04,
        "tech": 0.04,
        "geopolitics": 0.00,
    }

    @classmethod
    def rate_for(cls, category: str) -> float:
        return cls.CATEGORY_RATES.get(str(category).strip().lower(), cls.CATEGORY_RATES["other"])

    @classmethod
    def taker_fee(cls, shares: float, price: float, category: str) -> float:
        if shares <= 0 or not 0.0 <= price <= 1.0:
            raise ValueError("shares must be positive and price in [0, 1]")
        rate = cls.rate_for(category)
        return float(Decimal(str(shares)) * Decimal(str(rate)) * Decimal(str(price)) * Decimal(str(1 - price)))

    @staticmethod
    def maker_fee(shares: float, price: float, category: str) -> float:
        # Resting post_only orders pay zero fees and may earn a rebate.
        return 0.0


# ---------------------------------------------------------------------------
# Collateral
# ---------------------------------------------------------------------------


class CollateralError(RuntimeError):
    """Raised when collateral state cannot be verified (fail closed)."""


class CollateralOnramp:
    """USDC.e -> pUSD wrapping and buying-power verification.

    ``wallet_client`` must implement ``wrap_usdc_e(amount: Decimal) -> Decimal``
    and ``pusd_balance() -> Decimal``. In paper mode both are simulated at 1:1
    and no chain call is made. In live mode a missing client yields zero buying
    power, which blocks sizing.
    """

    def __init__(
        self,
        wallet_client: Optional[Any] = None,
        paper: bool = True,
        starting_balance: float = 0.0,
    ) -> None:
        self.wallet_client = wallet_client
        self.paper = paper
        self.starting_balance = Decimal(str(starting_balance))

    @classmethod
    def from_config(cls) -> "CollateralOnramp":
        paper = os.getenv("TRADING_MODE", "paper").lower() != "live"
        balance = float(os.getenv("STARTING_BALANCE", config.STARTING_BALANCE))
        return cls(paper=paper, starting_balance=balance)

    @staticmethod
    def _amount(value: Any) -> Decimal:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise CollateralError("collateral amount is not numeric") from exc
        if amount <= 0:
            raise CollateralError("collateral amount must be positive")
        return amount

    def wrap(self, usdc_e_amount: Any) -> Decimal:
        """Wrap USDC.e 1:1 into pUSD. Simulated in paper mode."""
        amount = self._amount(usdc_e_amount)
        if self.paper:
            return amount
        if self.wallet_client is None or not hasattr(self.wallet_client, "wrap_usdc_e"):
            raise CollateralError("pUSD onramp unavailable")
        try:
            wrapped = Decimal(str(self.wallet_client.wrap_usdc_e(amount)))
        except Exception as exc:
            raise CollateralError(f"wrap failed: {type(exc).__name__}") from exc
        if wrapped <= 0:
            raise CollateralError("wrap returned non-positive pUSD")
        return wrapped

    def buying_power(self) -> Decimal:
        """Return verified pUSD buying power (never raw USDC.e in live)."""
        if self.paper:
            return self.starting_balance
        if self.wallet_client is None or not hasattr(self.wallet_client, "pusd_balance"):
            return Decimal("0")
        try:
            balance = Decimal(str(self.wallet_client.pusd_balance()))
        except Exception:
            return Decimal("0")
        return balance if balance > 0 else Decimal("0")

    def ensure_buying_power(self, required: Any) -> bool:
        required_amount = self._amount(required)
        return self.buying_power() >= required_amount


# ---------------------------------------------------------------------------
# Rate limits
# ---------------------------------------------------------------------------


# 10-second windows published for 2026.
RATE_BUDGETS: Dict[str, int] = {
    "clob_general": 9000,
    "post_order": 5000,
    "book_price": 1500,
    "gamma": 300,
    "data_api": 300,
}


def retry_after_seconds(headers: Any) -> float:
    """Parse Retry-After (delta-seconds or HTTP-date); 0.0 when absent/invalid."""
    if not headers:
        return 0.0
    value = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone

        when = parsedate_to_datetime(str(value))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return 0.0


class RateLimitExceeded(RuntimeError):
    def __init__(self, bucket: str, retry_after: float = 0.0) -> None:
        super().__init__(f"rate limit exceeded for {bucket}")
        self.bucket = bucket
        self.retry_after = retry_after


class RateLimitGuard:
    """Sliding 10-second window guard. Pure/testable; no sleeping."""

    def __init__(
        self,
        budgets: Optional[Dict[str, int]] = None,
        clock: Callable[[], float] = time.monotonic,
        window_seconds: float = 10.0,
    ) -> None:
        self.budgets = dict(RATE_BUDGETS)
        if budgets:
            self.budgets.update(budgets)
        self.clock = clock
        self.window_seconds = window_seconds
        self._hits: Dict[str, List[float]] = {bucket: [] for bucket in self.budgets}

    def check(self, bucket: str) -> bool:
        limit = self.budgets.get(bucket)
        if limit is None:
            raise KeyError(f"unknown rate bucket: {bucket}")
        now = self.clock()
        hits = self._hits[bucket]
        cutoff = now - self.window_seconds
        while hits and hits[0] <= cutoff:
            hits.pop(0)
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    def reset(self, bucket: Optional[str] = None) -> None:
        if bucket is None:
            self._hits = {name: [] for name in self.budgets}
        else:
            self._hits[bucket] = []


# ---------------------------------------------------------------------------
# Data API V2
# ---------------------------------------------------------------------------


class DataAPIError(RuntimeError):
    pass


def _snake_case(value: str) -> str:
    step = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step).lower()


def normalize_snake(record: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize top-level camelCase keys to snake_case recursively on dicts."""
    out: Dict[str, Any] = {}
    for key, value in record.items():
        normalized = _snake_case(str(key))
        if isinstance(value, dict):
            out[normalized] = normalize_snake(value)
        elif isinstance(value, list):
            out[normalized] = [normalize_snake(v) if isinstance(v, dict) else v for v in value]
        else:
            out[normalized] = value
    return out


class DataAPIClientV2:
    """Data API V2 reader with cursor pagination and Retry-After handling.

    ``http_get`` is injected for testability: callable(url, params, timeout)
    returning an object with ``status_code``, ``headers``, ``json()``.
    """

    TRADES_URL = "https://data-api.polymarket.com/v2/trades"
    ACTIVITY_URL = "https://data-api.polymarket.com/v2/activity"

    def __init__(
        self,
        http_get: Optional[Callable[..., Any]] = None,
        guard: Optional[RateLimitGuard] = None,
        max_pages: int = 50,
    ) -> None:
        self.http_get = http_get
        self.guard = guard or RateLimitGuard()
        self.max_pages = max_pages

    def _get(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self.guard.check("data_api"):
            raise RateLimitExceeded("data_api")
        getter = self.http_get
        if getter is None:
            import requests

            getter = requests.get
        try:
            response = getter(url, params=params, timeout=20)
        except Exception as exc:
            raise DataAPIError(f"request failed: {type(exc).__name__}") from exc
        status = getattr(response, "status_code", 0)
        if status == 429:
            raise RateLimitExceeded("data_api", retry_after_seconds(getattr(response, "headers", None)))
        if status >= 400:
            raise DataAPIError(f"HTTP {status}")
        try:
            payload = response.json()
        except Exception as exc:
            raise DataAPIError("invalid JSON") from exc
        return payload if isinstance(payload, dict) else {"data": payload}

    def get_trades(
        self,
        condition_id: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        params: Dict[str, Any] = {"condition": condition_id, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        payload = self._get(self.TRADES_URL, params)
        rows = payload.get("data") or payload.get("trades") or []
        if not isinstance(rows, list):
            rows = []
        pagination = payload.get("pagination") or {}
        next_cursor = pagination.get("next_cursor") if isinstance(pagination, dict) else None
        return [normalize_snake(row) for row in rows if isinstance(row, dict)], next_cursor

    def iter_trades(self, condition_id: str, limit: int = 100) -> Iterable[Dict[str, Any]]:
        """Page backwards via cursor. Never relies on ignored start/end filters."""
        cursor: Optional[str] = None
        for _ in range(self.max_pages):
            rows, cursor = self.get_trades(condition_id, cursor=cursor, limit=limit)
            if not rows:
                return
            yield from rows
            if not cursor:
                return


# ---------------------------------------------------------------------------
# CLOB V2 execution adapter
# ---------------------------------------------------------------------------


class CLOBAdapterV2:
    """Thin, injectable V2 CLOB writer.

    The SDK client only needs ``post_order`` (preferred) or ``create_order``.
    No signing fields are constructed here: V2 uses timestamp/metadata/builder
    handled by the SDK. A missing client always returns an error result.
    """

    MAX_BATCH = 15

    def __init__(
        self,
        sdk_client: Optional[Any] = None,
        guard: Optional[RateLimitGuard] = None,
        side_transform: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.sdk_client = sdk_client
        self.guard = guard or RateLimitGuard()
        self.side_transform = side_transform

    def _build_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: OrderType,
        post_only: bool,
        expiration: Optional[int],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "token_id": token_id,
            "side": str(side).lower(),
            "price": price,
            "size": size,
            "order_type": order_type.value if isinstance(order_type, OrderType) else str(order_type),
        }
        if post_only:
            payload["post_only"] = True
        if expiration is not None:
            payload["expiration"] = int(expiration)
        if LEGACY_SIGNING_FIELDS.intersection(payload):
            raise ValueError("legacy V1 signing fields are not allowed")
        if not ALLOWED_ORDER_FIELDS.issuperset(payload):
            raise ValueError("unsupported order field")
        if self.side_transform is not None:
            payload["side"] = self.side_transform(payload["side"])
        return payload

    def post_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: OrderType = OrderType.GTC,
        post_only: bool = False,
        expiration: Optional[int] = None,
    ) -> Dict[str, Any]:
        if self.sdk_client is None:
            return {"status": "error", "message": "live client not initialized"}
        if not self.guard.check("post_order"):
            return {"status": "error", "message": "rate limit: post_order"}
        try:
            payload = self._build_order(token_id, side, price, size, order_type, post_only, expiration)
            method = getattr(self.sdk_client, "post_order", None) or getattr(self.sdk_client, "create_order")
            result = method(**payload)
            order_id = getattr(result, "order_id", None)
            if order_id is None and isinstance(result, dict):
                order_id = result.get("order_id") or result.get("id")
            return {
                "status": "success" if order_id else "error",
                "order_id": order_id,
                "details": type(result).__name__,
            }
        except Exception as exc:
            # Never leak credentials or raw SDK errors into logs.
            return {"status": "error", "message": f"order failed: {type(exc).__name__}"}

    def post_orders(self, orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Batch POST /orders, capped at 15 orders."""
        if not isinstance(orders, list) or not orders:
            return [{"status": "error", "message": "empty order batch"}]
        if len(orders) > self.MAX_BATCH:
            return [{"status": "error", "message": f"batch exceeds {self.MAX_BATCH} orders"}]
        results: List[Dict[str, Any]] = []
        for order in orders:
            results.append(
                self.post_order(
                    token_id=order.get("token_id", order.get("market_id", "")),
                    side=order.get("side", "buy"),
                    price=float(order.get("price", 0.0)),
                    size=float(order.get("size", 0.0)),
                    order_type=order.get("order_type", OrderType.GTC),
                    post_only=bool(order.get("post_only", False)),
                    expiration=order.get("expiration"),
                )
            )
        return results


# ---------------------------------------------------------------------------
# WebSocket price feed
# ---------------------------------------------------------------------------


class WebSocketPriceFeed:
    """Caches prices from a live WS feed so callers avoid REST polling.

    ``ws_connect`` is an async callable returning an object with ``send`` and
    ``__aiter__``. Message shapes vary by channel; ``apply_message`` accepts the
    common ``price_changes`` and flat ``price`` forms.
    """

    def __init__(self, ws_connect: Optional[Callable[..., Any]] = None, url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market") -> None:
        self.ws_connect = ws_connect
        self.url = url
        self.prices: Dict[str, float] = {}
        self.l2_snapshots: Dict[str, Any] = {}

    def apply_message(self, message: Dict[str, Any]) -> None:
        if not isinstance(message, dict):
            return
        changes = message.get("price_changes")
        if isinstance(changes, list):
            for change in changes:
                if not isinstance(change, dict):
                    continue
                asset = change.get("asset_id") or change.get("token_id")
                price = change.get("price") or change.get("best_bid") or change.get("best_ask")
                if asset and price is not None:
                    self.prices[str(asset)] = float(price)
        elif "price" in message:
            asset = message.get("asset_id") or message.get("token_id") or message.get("market_id")
            if asset and message["price"] is not None:
                self.prices[str(asset)] = float(message["price"])
        if "bids" in message or "asks" in message:
            asset = message.get("asset_id") or message.get("token_id")
            if asset:
                self.l2_snapshots[str(asset)] = {"bids": message.get("bids"), "asks": message.get("asks")}

    def price(self, asset_id: str) -> Optional[float]:
        return self.prices.get(str(asset_id))

    async def subscribe(self, asset_ids: List[str], on_message: Optional[Callable[[Dict[str, Any]], Any]] = None) -> None:
        if self.ws_connect is None:
            return
        ws = await self.ws_connect(self.url)
        await ws.send(json.dumps({"assets_ids": [str(a) for a in asset_ids], "type": "market"}))
        async for raw in ws:
            if isinstance(raw, str):
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
            else:
                message = raw
            if not isinstance(message, dict):
                continue
            self.apply_message(message)
            if on_message is not None:
                result = on_message(message)
                if hasattr(result, "__await__"):
                    await result
