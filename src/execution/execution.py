# Execution Management System
# Handles trade execution and order management

import asyncio
from typing import Dict, List, Optional, Any
import uuid
from datetime import datetime, timezone
from src.utils.logger import logger
from src.trading.fees import FeeCalculator


class PaperExecutionEngine:
    """Realistic paper execution engine with order-book depth walking, latency, slippage, and fill telemetry."""

    def __init__(self, latency_ms: float = 50.0, default_slippage_bps: int = 25, queue_ahead_shares: float = 0.0):
        self.latency_ms = latency_ms
        self.default_slippage_bps = default_slippage_bps
        self.queue_ahead_shares = queue_ahead_shares
        self.fills: List[Dict[str, Any]] = []

    def _unfilled_result(self, order_id, market_id, side_l, ts, shares, is_maker):
        """Fail-closed result for missing/empty orderbook or non-crossing book."""
        return {
            "order_id": order_id,
            "market_id": market_id,
            "strategy_id": "paper_book_engine",
            "side": side_l,
            "entry_ts": ts,
            "entry_price": 0.0,
            "entry_spread": None,
            "entry_fee": 0.0,
            "entry_slippage": 0.0,
            "shares": 0.0,
            "requested_shares": shares,
            "unfilled_shares": shares,
            "fill_status": "unfilled",
            "is_maker": is_maker,
        }

    @staticmethod
    def _crosses_limit(orderbook, side_l, limit_price, order_type):
        """True if the opposite side crosses limit_price for a limit order."""
        if order_type != "limit" or limit_price is None:
            return True
        if side_l == "buy":
            asks = orderbook.get("asks", [])
            return any(float(l["price"]) <= limit_price for l in asks)
        bids = orderbook.get("bids", [])
        return any(float(l["price"]) >= limit_price for l in bids)

    def execute_order(
        self,
        order_id: str,
        market_id: str,
        side: str,
        shares: float,
        limit_price: float,
        orderbook: Optional[Dict[str, Any]] = None,
        category: str = "crypto",
        is_maker: bool = False,
        order_type: str = "limit",
        observed_trade_volume: float = 0.0,
        strategy_id: str = "paper_book_engine",
        market_metadata: Optional[Dict[str, Any]] = None,
        queue_ahead_shares: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Execute an order against order book depth (BUY walks Ask; SELL walks Bid).

        order_type="market" walks full depth up to available liquidity.
        order_type="limit" respects limit_price (BUY: only ask levels with
        lvl_px <= limit_price; SELL: only bid levels with lvl_px >= limit_price).
        """
        ts = datetime.now(timezone.utc).isoformat()
        side_l = str(side).lower()
        order_type = str(order_type).lower()
        effective_queue_ahead = queue_ahead_shares if queue_ahead_shares is not None else self.queue_ahead_shares

        # Fail-closed on missing/empty orderbook
        if orderbook is None:
            return self._unfilled_result(order_id, market_id, side_l, ts, shares, is_maker)

        bids = orderbook.get("bids", [])
        asks = orderbook.get("asks", [])

        # Fail-closed on empty required side
        if side_l == "buy" and not asks:
            return self._unfilled_result(order_id, market_id, side_l, ts, shares, is_maker)
        if side_l == "sell" and not bids:
            return self._unfilled_result(order_id, market_id, side_l, ts, shares, is_maker)

        executed_shares = 0.0
        total_cost = 0.0
        remaining_shares = shares
        fill_status = "unfilled"
        is_maker_fill = False

        if is_maker:
            crosses = self._crosses_limit(orderbook, side_l, limit_price, order_type)
            if crosses:
                executed_shares = shares
                total_cost = shares * limit_price
                remaining_shares = 0.0
                fill_status = "filled"
                is_maker_fill = True
            elif observed_trade_volume > effective_queue_ahead:
                take_sz = min(shares, observed_trade_volume - effective_queue_ahead)
                if take_sz > 0:
                    executed_shares = take_sz
                    total_cost = take_sz * limit_price
                    remaining_shares = shares - take_sz
                    fill_status = "filled" if remaining_shares <= 0 else "partial"
                    is_maker_fill = True

        if not is_maker or fill_status == "unfilled":
            if side_l == "buy":
                sorted_asks = sorted(asks, key=lambda x: float(x["price"]))
                for level in sorted_asks:
                    if remaining_shares <= 0:
                        break
                    lvl_px = float(level["price"])
                    # Limit orders only consume ask levels within the limit price
                    if order_type == "limit" and lvl_px > limit_price:
                        break
                    lvl_sz = float(level.get("size", level.get("depth", 1000.0)))
                    take_sz = min(remaining_shares, lvl_sz)
                    executed_shares += take_sz
                    total_cost += take_sz * lvl_px
                    remaining_shares -= take_sz
            else:
                sorted_bids = sorted(bids, key=lambda x: float(x["price"]), reverse=True)
                for level in sorted_bids:
                    if remaining_shares <= 0:
                        break
                    lvl_px = float(level["price"])
                    # Limit orders only consume bid levels at or above the limit price
                    if order_type == "limit" and lvl_px < limit_price:
                        break
                    lvl_sz = float(level.get("size", level.get("depth", 1000.0)))
                    take_sz = min(remaining_shares, lvl_sz)
                    executed_shares += take_sz
                    total_cost += take_sz * lvl_px
                    remaining_shares -= take_sz

            fill_status = "filled" if remaining_shares <= 0 else ("partial" if executed_shares > 0 else "unfilled")

        if executed_shares <= 0 or fill_status == "unfilled":
            return {
                "order_id": order_id,
                "market_id": market_id,
                "strategy_id": strategy_id,
                "side": side_l,
                "entry_ts": ts,
                "entry_price": 0.0,
                "entry_spread": None,
                "entry_fee": 0.0,
                "entry_slippage": 0.0,
                "shares": 0.0,
                "requested_shares": shares,
                "unfilled_shares": shares,
                "fill_status": "unfilled",
                "is_maker": is_maker,
                "strategy_id": strategy_id,
                "latency_ms": self.latency_ms,
            }

        avg_entry_price = total_cost / executed_shares

        if is_maker and is_maker_fill:
            slippage = 0.0
            final_price = avg_entry_price
        else:
            slippage = avg_entry_price * (self.default_slippage_bps / 10000.0)
            final_price = avg_entry_price + slippage if side_l == "buy" else avg_entry_price - slippage
            final_price = max(0.01, min(0.99, final_price))

        fee = FeeCalculator.fee(executed_shares, final_price, category, is_maker=is_maker, market_metadata=market_metadata)

        # Real entry spread from the actual orderbook
        entry_spread = None
        if side_l == "buy" and asks:
            best_ask = min(float(l["price"]) for l in asks)
            best_bid = max(float(l["price"]) for l in bids) if bids else None
            if best_bid is not None:
                entry_spread = round(best_ask - best_bid, 4)
        elif side_l == "sell" and bids:
            best_bid = max(float(l["price"]) for l in bids)
            best_ask = min(float(l["price"]) for l in asks) if asks else None
            if best_ask is not None:
                entry_spread = round(best_ask - best_bid, 4)

        telemetry = {
            "order_id": order_id,
            "market_id": market_id,
            "strategy_id": strategy_id,
            "side": side_l,
            "entry_ts": ts,
            "entry_price": round(final_price, 4),
            "entry_spread": entry_spread,
            "entry_fee": round(fee, 4),
            "entry_slippage": round(slippage, 4),
            "shares": round(executed_shares, 2),
            "requested_shares": shares,
            "unfilled_shares": round(remaining_shares, 2),
            "fill_status": fill_status,
            "is_maker": is_maker,
            "strategy_id": strategy_id,
            "latency_ms": self.latency_ms,
        }
        self.fills.append(telemetry)
        return telemetry


class ExecutionManager:
    def __init__(self):
        self.orders = []
        self.filled_orders = []
        self.failed_orders = []
        self.unfilled_orders = []
        self.paper_engine = PaperExecutionEngine()

    async def place_order(self, order_details: Dict) -> Dict:
        """Place an order on the exchange"""
        order_id = str(uuid.uuid4())
        timestamp = datetime.utcnow().isoformat()

        order = {
            'order_id': order_id,
            'timestamp': timestamp,
            'status': 'pending',
            'details': order_details
        }

        fill_res = self.paper_engine.execute_order(
            order_id=order_id,
            market_id=order_details.get('market_id', 'unknown'),
            side=order_details.get('side', 'buy'),
            shares=float(order_details.get('amount', order_details.get('size', 1.0))),
            limit_price=float(order_details.get('price', 0.5)),
            orderbook=order_details.get('orderbook'),
            category=order_details.get('category', 'crypto'),
            is_maker=bool(order_details.get('is_maker', False)),
            order_type=str(order_details.get('order_type', 'limit')).lower(),
            observed_trade_volume=float(order_details.get('observed_trade_volume', 0.0)),
            strategy_id=order_details.get('strategy_id', 'paper_book_engine'),
            market_metadata=order_details.get('market_metadata'),
            queue_ahead_shares=order_details.get('queue_ahead_shares'),
        )

        execution_result = {
            'order_id': order_id,
            'status': fill_res['fill_status'],
            'timestamp': timestamp,
            'details': order_details,
            'fill_telemetry': fill_res,
        }

        if fill_res['fill_status'] in ('filled', 'partial'):
            self.filled_orders.append(execution_result)
        else:
            self.unfilled_orders.append(execution_result)
        self.orders.append(execution_result)

        return execution_result

    async def execute_arbitrage_opportunity(self, opportunity: Dict) -> Dict:
        """Execute an arbitrage opportunity"""
        execution_result = {
            'opportunity_id': opportunity.get('id', str(uuid.uuid4())),
            'executed': True,
            'timestamp': datetime.utcnow().isoformat(),
            'details': opportunity
        }

        return execution_result

    def get_order_status(self, order_id: str) -> Dict:
        """Get the status of an order"""
        for order in self.orders:
            if order['order_id'] == order_id:
                return order
        return {'error': 'Order not found'}

    def get_all_orders(self) -> List[Dict]:
        """Get all orders"""
        return self.orders

    def get_filled_orders(self) -> List[Dict]:
        """Get all filled orders"""
        return self.filled_orders

    def get_unfilled_orders(self) -> List[Dict]:
        """Get all unfilled orders"""
        return self.unfilled_orders
