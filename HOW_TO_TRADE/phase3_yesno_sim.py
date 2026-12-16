import argparse
import asyncio
import json
import time
from pathlib import Path
import httpx

GAMMA_URL = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_URL = "https://clob.polymarket.com/book"
CRYPTO_KEYS = ("btc", "bitcoin", "eth", "ethereum", "sol", "solana", "up or down", "up/down")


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


def is_crypto_market(m: dict) -> bool:
    text = f"{m.get('question', '')} {m.get('title', '')} {m.get('slug', '')}".lower()
    return any(k in text for k in CRYPTO_KEYS)


def agent_mirofish_prob(question: str, ask: float) -> tuple[float, str]:
    q_low = question.lower()
    if any(k in q_low for k in ("election", "president", "senate", "vote", "nomination")):
        p_hat = min(0.95, max(0.05, ask + 0.03))
        rationale = "politics_agent_mirofish_stub"
    elif any(k in q_low for k in ("win", "match", "cup", "league", "game", "final")):
        p_hat = min(0.95, max(0.05, ask + 0.02))
        rationale = "sports_agent_mirofish_stub"
    else:
        p_hat = min(0.95, max(0.05, ask + 0.015))
        rationale = "news_event_agent_mirofish_stub"
    return p_hat, rationale


async def run_phase3(stake: float, hold_cycles: int, cycles: int, interval: float, out_path: Path, max_spread: float = 0.04, min_edge: float = 0.01):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    open_pos = None
    held = 0

    async with httpx.AsyncClient(timeout=10.0) as client:
        step = 0
        while cycles == 0 or step < cycles:
            step += 1
            resp = await client.get(
                GAMMA_URL,
                params={"active": "true", "closed": "false", "limit": 100, "order": "id", "ascending": "false"},
            )
            resp.raise_for_status()
            markets = resp.json() if isinstance(resp.json(), list) else []

            chosen = None
            for m in markets:
                if is_crypto_market(m):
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
                q = str(m.get("question") or m.get("title") or "YES/NO Event Market")
                p_hat, rationale = agent_mirofish_prob(q, ask)
                if (p_hat - ask) >= min_edge:
                    shares = stake / ask
                    open_pos = {
                        "question": q,
                        "token_id": tid,
                        "entry_ask": ask,
                        "shares": shares,
                        "stake": stake,
                        "p_hat": p_hat,
                        "rationale": rationale,
                    }
                if open_pos is not None:
                    print(f"[P3 STEP {step}] OPEN  | stake=${stake:.2f} | ask={ask:.3f} | p_hat={p_hat:.3f} | {q[:38]}")
            elif open_pos is not None:
                held += 1
                b_resp = await client.get(CLOB_BOOK_URL, params={"token_id": open_pos["token_id"]})
                b_resp.raise_for_status()
                book = b_resp.json() if isinstance(b_resp.json(), dict) else {}
                bids = book.get("bids") or []
                cur_bid = max((float(x["price"]) for x in bids if float(x.get("price", 0)) > 0), default=open_pos["entry_ask"])
                returned = open_pos["shares"] * cur_bid
                pnl = returned - open_pos["stake"]
                status = "WIN" if pnl > 0 else "LOSS"
                if held >= hold_cycles:
                    rec = {
                        "event": "PHASE3_TRADE_CLOSED",
                        "status": status,
                        "stake": round(open_pos["stake"], 4),
                        "returned": round(returned, 4),
                        "pnl": round(pnl, 4),
                        "p_hat": round(open_pos["p_hat"], 4),
                        "market_prob": round(open_pos["entry_ask"], 4),
                        "rationale": open_pos["rationale"],
                        "question": open_pos["question"],
                        "ts": time.time(),
                    }
                    with out_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec) + "\n")
                    print(f"[P3 STEP {step}] CLOSE | {status} | ${open_pos['stake']:.2f} -> ${returned:.2f} (pnl={pnl:+.4f})")
                    open_pos = None
                    held = 0
                else:
                    print(f"[P3 STEP {step}] HOLD  | held={held}/{hold_cycles} | now=${returned:.2f} ({pnl:+.4f})")
            else:
                print(f"[P3 STEP {step}] WAIT  | no liquid YES/NO market in sample")

            if cycles == 0 or step < cycles:
                await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stake", type=float, default=3.0)
    parser.add_argument("--hold-cycles", type=int, default=2)
    parser.add_argument("--cycles", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--out", type=str, default="data/shadow/phase3_trades.jsonl")
    parser.add_argument("--max-spread", type=float, default=0.04)
    parser.add_argument("--min-edge", type=float, default=0.01)
    args = parser.parse_args()
    asyncio.run(run_phase3(args.stake, args.hold_cycles, args.cycles, args.interval, Path(args.out), args.max_spread, args.min_edge))


if __name__ == "__main__":
    main()
