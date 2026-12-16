import argparse
import asyncio
import json
import math
import time
from pathlib import Path
import httpx

GAMMA_URL = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_URL = "https://clob.polymarket.com/book"
CRYPTO_KEYS = ("btc", "bitcoin", "eth", "ethereum", "sol", "solana", "crypto", "price", "up or down", "up/down", "above", "below")


def parse_list_field(val):
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def log_return(s0: float, st: float) -> float:
    if s0 <= 0.0 or st <= 0.0:
        return 0.0
    return math.log(st / s0)


def gpd_tail_prob(x: float, u: float, xi: float, beta: float, p_u: float) -> float:
    if beta <= 0.0 or p_u <= 0.0:
        return 0.0
    if x <= u:
        return min(1.0, max(0.0, p_u))
    z = 1.0 + (xi * (x - u)) / beta
    if abs(xi) < 1e-8:
        p = p_u * math.exp(-(x - u) / beta)
    else:
        if z <= 0.0:
            return 0.0
        p = p_u * (z ** (-1.0 / xi))
    return min(1.0, max(0.0, p))



ASSET_SCALES = {
    "BTC": 1.00,
    "ETH": 1.08,
    "SOL": 1.18,
    "DOGE": 1.25,
    "XRP": 1.15,
    "BNB": 1.06,
    "CRYPTO": 1.02,
}


def detect_asset(text: str) -> str:
    low = text.lower()
    for sym, keys in (
        ("BTC", ("btc", "bitcoin")),
        ("ETH", ("eth", "ethereum")),
        ("SOL", ("sol", "solana")),
        ("DOGE", ("doge", "dogecoin")),
        ("XRP", ("xrp", "ripple")),
        ("BNB", ("bnb", "binance")),
    ):
        if any(k in low for k in keys):
            return sym
    return "CRYPTO"


def adjust_prob_for_asset(base_prob: float, asset: str) -> float:
    scale = ASSET_SCALES.get(asset, 1.02)
    adj = 0.5 + (base_prob - 0.5) * scale
    return min(0.95, max(0.05, adj))


def is_crypto_market(m: dict) -> bool:
    text = f"{m.get('question', '')} {m.get('title', '')} {m.get('slug', '')}".lower()
    return any(k in text for k in CRYPTO_KEYS)


async def run_phase2(stake: float, hold_cycles: int, cycles: int, interval: float, out_path: Path, max_spread: float = 0.04, min_edge: float = 0.005):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    open_pos = None
    held = 0
    s0 = 0.0

    async with httpx.AsyncClient(timeout=10.0) as client:
        step = 0
        while cycles == 0 or step < cycles:
            step += 1
            resp = await client.get(GAMMA_URL, params={"active": "true", "closed": "false", "limit": 200, "order": "id", "ascending": "false"})
            resp.raise_for_status()
            markets = resp.json() if isinstance(resp.json(), list) else []

            chosen = None
            for m in markets:
                if not is_crypto_market(m):
                    continue
                tids = parse_list_field(m.get("clobTokenIds"))
                if not tids:
                    continue
                tid = str(tids[0])
                b_resp = await client.get(CLOB_BOOK_URL, params={"token_id": tid})
                b_resp.raise_for_status()
                book = b_resp.json() if isinstance(b_resp.json(), dict) else {}
                bids = book.get("bids") or []
                asks = book.get("asks") or []
                best_bid = max((float(x["price"]) for x in bids if float(x.get("price", 0)) > 0), default=0.0)
                best_ask = min((float(x["price"]) for x in asks if float(x.get("price", 0)) > 0), default=0.0)
                if 0.05 <= best_ask <= 0.95 and best_bid > 0 and (best_ask - best_bid) <= max_spread:
                    chosen = (m, tid, best_bid, best_ask)
                    break

            if open_pos is None and chosen is not None:
                m, tid, bid, ask = chosen
                s0 = ask
                shares = stake / ask
                p_tail = gpd_tail_prob(x=0.015, u=0.005, xi=0.1, beta=0.01, p_u=0.25)
                asset = detect_asset(f"{m.get('question', '')} {m.get('title', '')} {m.get('slug', '')}")
                raw_prob = min(0.95, max(0.05, ask + 0.06 * p_tail))
                model_prob = adjust_prob_for_asset(raw_prob, asset)
                edge = model_prob - ask
                if edge < min_edge:
                    chosen = None
                if chosen is not None:
                    open_pos = {
                        "asset": asset,
                        "question": str(m.get("question") or m.get("title") or "Crypto Market"),
                        "token_id": tid,
                        "entry_ask": ask,
                        "shares": shares,
                        "stake": stake,
                        "model_prob": model_prob,
                        "edge": edge,
                    }
                if open_pos is not None:
                    print(f"[P2 STEP {step}] OPEN  | stake=${stake:.2f} | ask={ask:.3f} | p_hat={model_prob:.3f} | [{open_pos.get('asset', 'CRYPTO')}] {open_pos['question'][:34]}")
            elif open_pos is not None:
                held += 1
                b_resp = await client.get(CLOB_BOOK_URL, params={"token_id": open_pos["token_id"]})
                b_resp.raise_for_status()
                book = b_resp.json() if isinstance(b_resp.json(), dict) else {}
                bids = book.get("bids") or []
                cur_bid = max((float(x["price"]) for x in bids if float(x.get("price", 0)) > 0), default=open_pos["entry_ask"])
                r = log_return(s0, cur_bid)
                returned = open_pos["shares"] * cur_bid
                pnl = returned - open_pos["stake"]
                status = "WIN" if pnl > 0 else "LOSS"
                if held >= hold_cycles:
                    rec = {
                        "event": "PHASE2_TRADE_CLOSED",
                        "status": status,
                        "stake": round(open_pos["stake"], 4),
                        "returned": round(returned, 4),
                        "pnl": round(pnl, 4),
                        "r": round(r, 6),
                        "model_prob": round(open_pos["model_prob"], 4),
                        "market_prob": round(open_pos["entry_ask"], 4),
                        "question": open_pos["question"],
                        "ts": time.time(),
                    }
                    with out_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec) + "\n")
                    print(f"[P2 STEP {step}] CLOSE | {status} | ${open_pos['stake']:.2f} -> ${returned:.2f} (pnl={pnl:+.4f}, r={r:+.5f})")
                    open_pos = None
                    held = 0
                else:
                    print(f"[P2 STEP {step}] HOLD  | held={held}/{hold_cycles} | now=${returned:.2f} ({pnl:+.4f})")
            else:
                print(f"[P2 STEP {step}] WAIT  | no liquid crypto market in sample")

            if cycles == 0 or step < cycles:
                await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stake", type=float, default=3.0)
    parser.add_argument("--hold-cycles", type=int, default=2)
    parser.add_argument("--cycles", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--out", type=str, default="data/shadow/phase2_trades.jsonl")
    parser.add_argument("--max-spread", type=float, default=0.04)
    parser.add_argument("--min-edge", type=float, default=0.005)
    args = parser.parse_args()
    asyncio.run(run_phase2(args.stake, args.hold_cycles, args.cycles, args.interval, Path(args.out), args.max_spread, args.min_edge))


if __name__ == "__main__":
    main()
