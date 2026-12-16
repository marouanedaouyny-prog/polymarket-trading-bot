import argparse
import asyncio
import json
import time
from pathlib import Path
import httpx

GAMMA_URL = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_URL = "https://clob.polymarket.com/book"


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


async def fetch_sample_markets(client: httpx.AsyncClient, limit: int = 25):
    resp = await client.get(GAMMA_URL, params={"active": "true", "closed": "false", "limit": limit})
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


async def fetch_best_ask_bid(client: httpx.AsyncClient, token_id: str):
    resp = await client.get(CLOB_BOOK_URL, params={"token_id": token_id})
    resp.raise_for_status()
    book = resp.json() if isinstance(resp.json(), dict) else {}
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    best_bid = max((float(x["price"]) for x in bids if float(x.get("price", 0)) > 0), default=0.0)
    best_ask = min((float(x["price"]) for x in asks if float(x.get("price", 0)) > 0), default=0.0)
    return best_bid, best_ask


async def run_phase1(stake: float, hold_cycles: int, cycles: int, interval: float, out_path: Path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    open_pos = None
    held = 0

    async with httpx.AsyncClient(timeout=10.0) as client:
        step = 0
        while cycles == 0 or step < cycles:
            step += 1
            markets = await fetch_sample_markets(client, limit=25)
            chosen = None
            for m in markets:
                tids = parse_list_field(m.get("clobTokenIds"))
                if tids:
                    bid, ask = await fetch_best_ask_bid(client, str(tids[0]))
                    if 0.05 <= ask <= 0.95 and bid > 0:
                        chosen = (m, str(tids[0]), bid, ask)
                        break

            if open_pos is None and chosen is not None:
                m, tid, bid, ask = chosen
                shares = stake / ask
                open_pos = {
                    "question": str(m.get("question") or m.get("title") or "Market"),
                    "token_id": tid,
                    "entry_ask": ask,
                    "shares": shares,
                    "stake": stake,
                }
                print(f"[STEP {step}] OPEN  | stake=${stake:.2f} | ask={ask:.3f} | shares={shares:.4f} | {open_pos['question'][:45]}")
            elif open_pos is not None:
                held += 1
                _, cur_ask = await fetch_best_ask_bid(client, open_pos["token_id"])
                cur_bid, _ = await fetch_best_ask_bid(client, open_pos["token_id"])
                exit_px = cur_bid if cur_bid > 0 else open_pos["entry_ask"]
                returned = open_pos["shares"] * exit_px
                pnl = returned - open_pos["stake"]
                status = "WIN" if pnl > 0 else "LOSS"

                if held >= hold_cycles:
                    rec = {
                        "event": "PHASE1_TRADE_CLOSED",
                        "status": status,
                        "stake": round(open_pos["stake"], 4),
                        "returned": round(returned, 4),
                        "pnl": round(pnl, 4),
                        "entry_ask": open_pos["entry_ask"],
                        "exit_bid": exit_px,
                        "question": open_pos["question"],
                        "ts": time.time(),
                    }
                    with out_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec) + "\n")
                    print(f"[STEP {step}] CLOSE | {status} | ${open_pos['stake']:.2f} -> ${returned:.2f} (pnl={pnl:+.4f}) | {open_pos['question'][:40]}")
                    open_pos = None
                    held = 0
                else:
                    print(f"[STEP {step}] HOLD  | held={held}/{hold_cycles} | stake=${open_pos['stake']:.2f} | now=${returned:.2f} ({pnl:+.4f})")
            else:
                print(f"[STEP {step}] WAIT  | no liquid book found in sample")

            if cycles == 0 or step < cycles:
                await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stake", type=float, default=5.0)
    parser.add_argument("--hold-cycles", type=int, default=2)
    parser.add_argument("--cycles", type=int, default=6)
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--out", type=str, default="data/shadow/phase1_trades.jsonl")
    args = parser.parse_args()
    asyncio.run(run_phase1(args.stake, args.hold_cycles, args.cycles, args.interval, Path(args.out)))


if __name__ == "__main__":
    main()