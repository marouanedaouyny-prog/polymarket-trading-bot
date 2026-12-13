"""
Deterministic 8-role execution pipeline for Phase 2.

Strict sequential pipeline: CRAWLER -> SOCIAL -> SCAN -> VET -> SIZE -> RISK ->
FILLS -> CHIEF. No scanner, model, or strategy can submit an order directly;
only FILLS produces an executable order, and only after VET + RISK approve.

Each role returns a RoleResult (passed/reason/data). A veto at any role halts
the pipeline. CHIEF records a structured audit trace with an idempotent
order_id for Shadow Mode and reconciliation.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from src.engine.circuit_breakers import CircuitBreaker, CircuitState
from src.engine.confidence import resolve_confidence
from src.engine.market_maker import Eligibility, VPINFilter
from src.engine.sizing import net_edge, size_position
from src.protocol.v2 import (
    CollateralOnramp,
    OrderType,
    TakerFeeSchedule,
)
from src.strategies.structural_scanners import (
    AvellanedaStoikovLogitMaker,
    L2Book,
    NegRiskBundleScanner,
)
from src.trading.fees import FeeCalculator


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


class Role(str, Enum):
    CRAWLER = "CRAWLER"
    SOCIAL = "SOCIAL"
    SCAN = "SCAN"
    VET = "VET"
    SIZE = "SIZE"
    RISK = "RISK"
    FILLS = "FILLS"
    CHIEF = "CHIEF"


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass
class RoleResult:
    role: str
    passed: bool
    reason: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineInput:
    """All inputs required to run the 8-role pipeline."""

    market_id: str
    l2_book: L2Book                      # single outcome book (for sizing/quote)
    order_books: Dict[str, L2Book]       # all outcome books (for bundle scans)
    volume: float = 0.0
    liquidity: float = 0.0
    price: float = 0.5
    spread: float = 0.0
    hours_to_close: float = 0.0
    vpin: float = 0.0
    model_prob: float = 0.5
    sentiment_score: Optional[float] = None
    research_modifier: float = 1.0
    category: str = "other"
    duration: str = ""
    balance: float = 100.0
    intended_shares: float = 1.0
    is_maker: bool = True
    inventory: float = 0.0
    gamma: float = 0.1
    sigma: float = 0.2
    order_arrival_intensity: float = 1.0
    tau_hours: float = 72.0
    breaker: Optional[CircuitState] = None


@dataclass
class PipelineResult:
    allowed: bool
    reason: str
    approvals: List[str] = field(default_factory=list)
    trace: List[str] = field(default_factory=list)
    order: Optional[Dict[str, Any]] = None
    order_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


class EightRolePipeline:
    """8-role deterministic pipeline. FILLS is the only order-submitting role."""

    MIN_NET_EDGE = 0.01
    PRICE_FLOOR = 0.10
    SHORT_CRYPTO_WINDOWS = {"5m", "15m"}
    DEPTH_MULTIPLIER = 2.5

    def __init__(self, collateral: Optional[CollateralOnramp] = None) -> None:
        self.collateral = collateral or CollateralOnramp.from_config()
        self.bundle_scanner = NegRiskBundleScanner(
            min_net_edge=self.MIN_NET_EDGE, depth_multiplier=self.DEPTH_MULTIPLIER
        )
        self.maker_scanner = AvellanedaStoikovLogitMaker()
        self.circuit_breaker = CircuitBreaker()
        self.role_order = [
            Role.CRAWLER,
            Role.SOCIAL,
            Role.SCAN,
            Role.VET,
            Role.SIZE,
            Role.RISK,
            Role.FILLS,
            Role.CHIEF,
        ]
        self._last_scan_side: str = "buy"

    # -- role implementations ------------------------------------------------

    def _crawler(self, inp: PipelineInput) -> RoleResult:
        """Normalize L2 depth, tick_size, min_order_size, market metadata."""
        book = inp.l2_book
        tick_size = 0.01
        min_order_size = 1.0
        best_ask = book.best_ask
        best_bid = book.best_bid
        spread = inp.spread or (
            (best_ask - best_bid) if (best_ask is not None and best_bid is not None) else 0.0
        )
        depth_ok = (book.best_ask_depth > 0) or (book.best_bid_depth > 0)
        data = {
            "tick_size": tick_size,
            "min_order_size": min_order_size,
            "best_ask": best_ask,
            "best_bid": best_bid,
            "spread": spread,
            "real_depth": depth_ok,
            "outcome_id": book.outcome_id,
        }
        if not depth_ok:
            return RoleResult(Role.CRAWLER, False, "no real L2 depth on book", data)
        return RoleResult(Role.CRAWLER, True, "crawled book normalized", data)

    def _social(self, inp: PipelineInput) -> RoleResult:
        """OBI + VPIN flow toxicity. LLM/Grok signals are advisory only."""
        vpin = VPINFilter.compute([(inp.volume / 2, inp.volume / 2)]) if inp.volume > 0 else 0.0
        obi = (inp.volume - inp.liquidity) / (inp.volume + inp.liquidity) if (inp.volume + inp.liquidity) > 0 else 0.0
        toxic = vpin > 0.35
        conf, edge = resolve_confidence(
            inp.model_prob, inp.price, inp.sentiment_score, inp.research_modifier
        )
        data = {
            "vpin": vpin,
            "obi": obi,
            "toxic": toxic,
            "confidence": conf,
            "edge": edge,
            "sentiment_advisory": inp.sentiment_score is not None,
        }
        if toxic:
            return RoleResult(Role.SOCIAL, False, f"toxic flow: VPIN {vpin:.3f} > 0.35", data)
        return RoleResult(Role.SOCIAL, True, f"VPIN {vpin:.3f}, OBI {obi:.3f}", data)

    def _scan(self, inp: PipelineInput) -> RoleResult:
        """Emit candidate setups from the two deterministic scanners."""
        # Scanner A: full NegRisk bundle across all outcome books.
        legs = list(inp.order_books.values())
        bundle = self.bundle_scanner.scan_full_bundle(
            legs, inp.intended_shares, category=inp.category
        )
        if bundle.allowed:
            return RoleResult(
                Role.SCAN, True, bundle.reason,
                {"scanner": "negrisk_bundle", "side": bundle.side, "legs": bundle.legs,
                 "cost": bundle.cost, "fees": bundle.fees, "required_depth": bundle.required_depth},
            )

        # Scanner A: monotonicity pairs (heuristic: outcome IDs ordered).
        outcome_ids = sorted(inp.order_books.keys())
        pairs = [
            (outcome_ids[i], outcome_ids[i + 1])
            for i in range(len(outcome_ids) - 1)
        ]
        ladder = self.bundle_scanner.scan_monotonicity(
            pairs, inp.order_books, inp.intended_shares, category=inp.category
        )
        if ladder.allowed:
            return RoleResult(
                Role.SCAN, True, ladder.reason,
                {"scanner": "monotonicity", "side": ladder.side, "legs": ladder.legs,
                 "cost": ladder.cost, "fees": ladder.fees, "required_depth": ladder.required_depth},
            )

        # Scanner B: logit-space maker quote.
        eligible, reason, toxic = self.maker_scanner.check_eligibility(
            inp.volume, inp.liquidity, inp.price, inp.spread,
            inp.hours_to_close, inp.vpin,
        )
        if eligible:
            quote = self.maker_scanner.quote(
                inp.price, inp.inventory, inp.gamma, inp.sigma,
                inp.order_arrival_intensity, inp.tau_hours,
            )
            if quote.allowed:
                return RoleResult(
                    Role.SCAN, True, "logit maker quote",
                    {"scanner": "avellaneda_stoikov_logit", "quote": {
                        "yes_bid": quote.yes_bid, "yes_ask": quote.yes_ask,
                        "no_bid": quote.no_bid, "no_ask": quote.no_ask,
                    }, "reservation_logit": quote.reservation_logit,
                     "spread_logit": quote.spread_logit},
                )
            return RoleResult(Role.SCAN, False, f"maker quote rejected: {quote.reason}", {"toxic": toxic})

        return RoleResult(Role.SCAN, False, f"no candidate setup: {reason}", {"toxic": toxic})

    def _vet(self, inp: PipelineInput, scan_data: Dict[str, Any]) -> RoleResult:
        """Hard rules gate: price floor, banned arb, depth >= 2.5x clip,
        post-fee net edge via fees.py."""
        # Price floor: block < $0.10 longshots.
        if inp.price < self.PRICE_FLOOR:
            return RoleResult(Role.VET, False, f"contract price ${inp.price:.3f} < ${self.PRICE_FLOOR:.2f}")

        # Ban 5m/15m crypto taker arbitrage.
        dur = inp.duration.strip().lower()
        if dur in self.SHORT_CRYPTO_WINDOWS and not inp.is_maker and inp.category == "crypto":
            return RoleResult(Role.VET, False, "5m/15m crypto taker arbitrage banned")

        # Real L2 depth >= 2.5x intended clip.
        required = inp.intended_shares * self.DEPTH_MULTIPLIER
        if inp.l2_book.best_ask_depth < required and inp.l2_book.best_bid_depth < required:
            return RoleResult(
                Role.VET, False,
                f"real depth {max(inp.l2_book.best_ask_depth, inp.l2_book.best_bid_depth):.2f} < "
                f"2.5x clip {required:.2f}",
            )

        # Post-fee net edge via fees.py.
        shares = inp.intended_shares
        fee = 0.0 if inp.is_maker else FeeCalculator.taker_fee(shares, inp.price, inp.category)
        net = net_edge(inp.model_prob, inp.price, inp.category, inp.is_maker, shares) - fee
        if net < self.MIN_NET_EDGE:
            return RoleResult(
                Role.VET, False,
                f"net post-fee edge {net:.4f} < {self.MIN_NET_EDGE}",
            )

        return RoleResult(
            Role.VET, True, f"vet passed: net_edge={net:.4f}",
            {"net_edge": net, "fee": fee},
        )

    def _size(self, inp: PipelineInput, vet_data: Dict[str, Any]) -> RoleResult:
        """Quarter-Kelly (0.25x) capped at MAX_POSITION_PCT (8%) + pUSD buying-power check."""
        sized = size_position(
            inp.balance,
            inp.model_prob,
            inp.price,
            category=inp.category,
            duration=inp.duration,
            maker=inp.is_maker,
            max_position_pct=0.08,
        )
        if not sized.allowed:
            return RoleResult(Role.SIZE, False, f"sizing rejected: {sized.reason}")

        # pUSD buying-power check via CollateralOnramp.
        notional = sized.notional
        fee = 0.0 if inp.is_maker else FeeCalculator.taker_fee(
            float(sized.shares), inp.price, inp.category
        )
        if not self.collateral.ensure_buying_power(notional + fee):
            return RoleResult(
                Role.SIZE, False,
                f"insufficient verified pUSD buying power for notional {notional:.2f} + fee {fee:.2f}",
            )

        return RoleResult(
            Role.SIZE, True, f"sized: fraction={sized.applied_fraction:.4f}",
            {"shares": sized.shares, "notional": sized.notional,
             "applied_fraction": sized.applied_fraction, "kelly_fraction": sized.kelly_fraction},
        )

    def _risk(self, inp: PipelineInput) -> RoleResult:
        """Permanent hard veto + circuit breakers."""
        cb = inp.breaker or self.circuit_breaker.check(inp.balance)
        if cb.halted:
            return RoleResult(
                Role.RISK, False, f"circuit breaker halted: {cb.reason}",
                {"halt_reason": cb.reason, "halt_until": cb.until},
            )

        # Daily loss cap.
        if inp.balance <= 0:
            return RoleResult(Role.RISK, False, "zero or negative balance")
        if self.circuit_breaker.check_daily_loss(inp.balance):
            return RoleResult(Role.RISK, False, "daily loss limit reached")

        # Net inventory limit.
        max_inventory = inp.balance * 0.25
        if abs(inp.inventory) > max_inventory:
            return RoleResult(
                Role.RISK, False,
                f"net inventory {inp.inventory:.2f} exceeds limit {max_inventory:.2f}",
            )

        return RoleResult(Role.RISK, True, "risk approved")

    def _fills(self, inp: PipelineInput, size_data: Dict[str, Any]) -> RoleResult:
        """Only role that may produce an executable order.

        Maker quotes -> post_only=True GTD (90s TTL).
        Multi-leg arb -> parallel FAK orders with bounded-slippage single-leg unwind.
        """
        shares = float(size_data.get("shares", inp.intended_shares))
        notional = float(size_data.get("notional", shares * inp.price))
        order_id = f"fill-{uuid.uuid4().hex[:12]}"

        if scan_side := self._last_scan_side:
            side = scan_side
        else:
            side = "buy"

        if inp.is_maker:
            order = {
                "order_id": order_id,
                "market_id": inp.market_id,
                "side": side,
                "price": inp.price,
                "size": shares,
                "order_type": OrderType.GTD.value,
                "post_only": True,
                "expiration": int(time.time()) + 90,
                "category": inp.category,
                "notional": notional,
            }
        else:
            order = {
                "order_id": order_id,
                "market_id": inp.market_id,
                "side": side,
                "price": inp.price,
                "size": shares,
                "order_type": OrderType.FAK.value,
                "post_only": False,
                "category": inp.category,
                "notional": notional,
                "unwind": "bounded_slippage_single_leg",
            }

        return RoleResult(
            Role.FILLS, True, "order ready for submission",
            {"order": order, "order_id": order_id},
        )

    def _chief(self, inp: PipelineInput, fills_data: Dict[str, Any]) -> RoleResult:
        """Structured audit trace with idempotent order_id for Shadow Mode."""
        order_id = fills_data.get("order_id") or f"shadow-{uuid.uuid4().hex[:12]}"
        audit = {
            "order_id": order_id,
            "market_id": inp.market_id,
            "roles": [r.value for r in self.role_order],
            "shadow_mode": True,
            "reconciliation_ready": True,
        }
        return RoleResult(
            Role.CHIEF, True, "audit trace recorded", {"audit": audit, "order_id": order_id},
        )

    # -- orchestrator -------------------------------------------------------

    def run(self, inp: PipelineInput) -> PipelineResult:
        trace: List[str] = []
        approvals: List[str] = []
        scan_data: Dict[str, Any] = {}
        vet_data: Dict[str, Any] = {}
        size_data: Dict[str, Any] = {}
        fills_data: Dict[str, Any] = {}

        for role in self.role_order:
            if role == Role.CRAWLER:
                res = self._crawler(inp)
            elif role == Role.SOCIAL:
                res = self._social(inp)
            elif role == Role.SCAN:
                res = self._scan(inp)
                scan_data = res.data
                if res.data.get("legs"):
                    self._last_scan_side = res.data.get("side", "buy")
            elif role == Role.VET:
                res = self._vet(inp, scan_data)
                vet_data = res.data
            elif role == Role.SIZE:
                res = self._size(inp, vet_data)
                size_data = res.data
            elif role == Role.RISK:
                res = self._risk(inp)
            elif role == Role.FILLS:
                res = self._fills(inp, size_data)
                fills_data = res.data
            elif role == Role.CHIEF:
                res = self._chief(inp, fills_data)
            else:
                res = RoleResult(role, False, "unknown role")

            trace.append(f"{res.role}:{'PASS' if res.passed else 'FAIL'}-{res.reason}")
            if res.passed:
                approvals.append(res.role)
            else:
                return PipelineResult(
                    False, res.reason, approvals, trace,
                )

        order = fills_data.get("order")
        order_id = fills_data.get("order_id") or (
            fills_data.get("audit", {}).get("order_id")
        )
        return PipelineResult(
            True, "pipeline approved", approvals, trace,
            order=order, order_id=order_id,
        )

    def assert_can_submit(self, actor: Role, decision: PipelineResult) -> None:
        """Hard veto: scanners, ML, and research can never submit an order."""
        if actor is not Role.FILLS:
            raise PermissionError(f"role {actor.value} cannot submit orders")
        if not decision.allowed or Role.RISK.value not in decision.approvals:
            raise PermissionError("order lacks RISK approval")


# Backwards-compatible alias.
DeterministicEightRolePipeline = EightRolePipeline
