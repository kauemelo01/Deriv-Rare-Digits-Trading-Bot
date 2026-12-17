"""Show current payouts for every 1-tick digit contract, and what each returns on average.
Read-only: sends price "proposal" requests, never "buy".

Usage: python research/quotes.py [stake]      (token from DERIV_PAT or the systemd credential)
"""
import asyncio, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import websockets  # noqa: E402

# Win probability of each contract when last digits are uniform (barrier b).
CONTRACTS = ([("DIGITDIFF", 5, 0.9), ("DIGITMATCH", 5, 0.1), ("DIGITEVEN", None, 0.5), ("DIGITODD", None, 0.5)]
             + [("DIGITOVER", b, (9 - b) / 10) for b in range(9)]
             + [("DIGITUNDER", b, b / 10) for b in range(1, 10)])


async def quotes(stake):
    cfg = main.Config.load()
    url = await asyncio.to_thread(main.get_authenticated_ws_url, cfg)
    print(f"{cfg.symbol}, 1 tick, stake {stake:g} {cfg.currency}")
    print(f"{'contract':<14}{'win chance':>11}{'payout':>10}{'returns':>9}{'avg per trade':>15}")
    async with websockets.connect(url, open_timeout=10) as ws:
        for request_id, (contract, barrier, p) in enumerate(CONTRACTS, 1):
            q = {"proposal": 1, "req_id": request_id, "amount": stake, "basis": "stake",
                 "contract_type": contract, "currency": cfg.currency, "duration": 1,
                 "duration_unit": "t", "underlying_symbol": cfg.symbol}
            if barrier is not None:
                q["barrier"] = str(barrier)
            await ws.send(json.dumps(q))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if m.get("req_id") == request_id:
                    break
            name = f"{contract} {'' if barrier is None else barrier}".strip()
            if "error" in m:
                print(f"{name:<14} error: {m['error'].get('message')}")
                continue
            payout = float(m["proposal"]["payout"])
            rtp = p * payout / stake
            print(f"{name:<14}{100 * p:>10.0f}%{payout:>10.2f}{100 * rtp:>8.2f}%{stake * (rtp - 1):>+15.2f}")


if __name__ == "__main__":
    asyncio.run(quotes(float(sys.argv[1]) if len(sys.argv) > 1 else 200.0))
