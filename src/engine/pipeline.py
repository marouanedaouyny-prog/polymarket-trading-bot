"""Deterministic 8-role pipeline with hard VET/RISK veto."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from src.engine.circuit_breakers import CircuitState
from src.engine.confidence import resolve_confidence
from src.engine.sizing import SizeResult, net_edge, size_position
from src.protocol.v2 import TakerFeeSchedule


class Role(str, Enum):
    CRAWLER = "CRAWLER"
    SOCIAL = "SOCIAL"
    SCAN = "SCAN"
    VET = "VET"
    SIZE = "SIZE"
    RISK = "RISK"
    FILLS = "FILLS"
    CHIEF = "CHIEF"


@dataclass
class Opportunity:
    market_id: str
    model_prob: float
    price: float
    category: str = "other"
    duration: str = ""
    balance: float = 0.0
    sentiment_score: Optional[float] = None
    research_modifier: float = 1.0
    shares: float = 1.0
    maker: bool = True
    verified_depth: bool = False
    net_post_fee_edge: float = 0.0
    confidence: float = 0.0
    edge: float = 0.0
    size: Optional[SizeResult] = None
    breaker: Optional[CircuitState] = None
    trace: List[str] = field(default_factory=list)


@dataclass
class Decision:
    allowed: bool
    reason: str
    approvals: List[Role] = field(default_factory=list)
    opportunity: Optional[Opportunity] = None


class DeterministicPipeline:
    """No scanner or model can submit an order; only FILLS can, after VET+RISK."""

    MIN_NET_EDGE = 0.01

    def evaluate(self, opp: Opportunity) -> Decision:
        opp.trace = []
        opp.confidence, opp.edge = resolve_confidence(
            opp.model_prob, opp.price, opp.sentiment_score, opp.research_modifier
        )
        opp.trace.append(f"{Role.CRAWLER.value}:market={opp.market_id}")
        opp.trace.append(f"{Role.SOCIAL.value}:confidence={opp.confidence:.1f}")

        # SCAN is advisory only.
        opp.trace.append(f"{Role.SCAN.value}:edge={opp.edge:.4f}")

        # VET — hard gate: real depth, full set, post-fee edge, price floor,
        # and no 5m/15m crypto taker arbitrage.
        if not opp.verified_depth:
            return Decision(False, "VET: unverified real book depth", [Role.SCAN], opp)
        fee = 0.0 if opp.maker else TakerFeeSchedule.taker_fee(
            max(opp.shares, 0.0), opp.price, opp.category
        )
        opp.net_post_fee_edge = (
            net_edge(opp.model_prob, opp.price, opp.category, opp.maker, opp.shares) - fee
        )
        if opp.net_post_fee_edge < self.MIN_NET_EDGE:
            return Decision(
                False,
                f"VET: net post-fee edge {opp.net_post_fee_edge:.4f} < {self.MIN_NET_EDGE}",
                [Role.SCAN],
                opp,
            )
        if opp.price < 0.10:
            return Decision(False, "VET: contract price below $0.10", [Role.SCAN], opp)
        if opp.duration.strip().lower() in {"5m", "15m"} and not opp.maker:
            return Decision(False, "VET: 5m/15m crypto taker arbitrage banned", [Role.SCAN], opp)
        opp.trace.append(f"{Role.VET.value}:net_edge={opp.net_post_fee_edge:.4f}")

        # SIZE — quarter Kelly, 8% cap.
        opp.size = size_position(
            opp.balance,
            opp.model_prob,
            opp.price,
            category=opp.category,
            duration=opp.duration,
            maker=opp.maker,
        )
        if not opp.size.allowed:
            return Decision(False, f"SIZE: {opp.size.reason}", [Role.VET, Role.SCAN], opp)
        opp.trace.append(f"{Role.SIZE.value}:fraction={opp.size.applied_fraction:.4f}")

        # RISK — hard veto. Breaker state is supplied by CRAWLER/CHIEF telemetry.
        if opp.breaker is not None and opp.breaker.halted:
            return Decision(
                False,
                f"RISK: circuit breaker ({opp.breaker.reason})",
                [Role.VET, Role.SIZE, Role.SCAN],
                opp,
            )
        opp.trace.append(f"{Role.RISK.value}:approved")

        # FILLS is the only role that may produce an executable order.
        opp.trace.append(f"{Role.FILLS.value}:post_only={opp.maker}")
        opp.trace.append(f"{Role.CHIEF.value}:audit_ready")
        return Decision(
            True,
            "approved",
            [Role.SCAN, Role.VET, Role.SIZE, Role.RISK, Role.FILLS],
            opp,
        )

    @staticmethod
    def assert_can_submit(actor: Role, decision: Decision) -> None:
        """Hard veto: scanners, ML, and research can never submit an order."""
        if actor is not Role.FILLS:
            raise PermissionError(f"role {actor.value} cannot submit orders")
        required = {Role.VET, Role.RISK}
        if not decision.allowed or not required.issubset(set(decision.approvals)):
            raise PermissionError("order lacks VET and RISK approval")

    def build_order(self, actor: Role, decision: Decision) -> Dict[str, object]:
        self.assert_can_submit(actor, decision)
        opp = decision.opportunity
        if opp is None or opp.size is None:
            raise ValueError("decision has no sized opportunity")
        return {
            "market_id": opp.market_id,
            "side": "buy",
            "price": opp.price,
            "size": opp.size.shares,
            "category": opp.category,
            "post_only": opp.maker,
            "order_type": "GTD" if opp.maker else "FOK",
            "edge": opp.edge,
            "confidence": opp.confidence,
            "balance": opp.balance,
        }
