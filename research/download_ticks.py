"""Download tick history for the bot's symbol. Read-only: sends ticks_history requests, never buys.

Usage (token from DERIV_PAT, or the systemd credential on the VM):
    python research/download_ticks.py 2026-11-09 2026-12-05T17:05 [research/data/ticks.json]

Times are UTC. Deriv returns at most 2,000 ticks per request, so a month (~2.3M ticks on a
1-second index) takes about 15 minutes. Progress is saved to <out>.partial every 20 requests.
"""
import asyncio, json, sys, time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402  (bot config, token loading and authentication)
import websockets  # noqa: E402


def utc_epoch(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


async def download(start, end, out):
    cfg = main.Config.load()
    url = await asyncio.to_thread(main.get_authenticated_ws_url, cfg)
    ticks, request_id, started = {}, 0, time.time()
    async with websockets.connect(url, open_timeout=10, max_size=2**24) as ws:
        while end > start:  # Page backwards from the end time.
            request_id += 1
            await ws.send(json.dumps({"ticks_history": cfg.symbol, "start": start, "end": end,
                                      "count": 5000, "style": "ticks", "req_id": request_id}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), 30))
                if message.get("req_id") == request_id:
                    break
            if "error" in message:
                raise SystemExit(f"API error: {message['error'].get('message')}")
            history = message["history"]
            if not history["times"]:
                break
            ticks.update((int(e), p) for e, p in zip(history["times"], history["prices"]))
            end = int(history["times"][0]) - 1
            if request_id % 20 == 0:
                oldest = datetime.fromtimestamp(min(ticks), timezone.utc)
                print(f"{len(ticks):,} ticks, back to {oldest:%d %b %H:%M} UTC "
                      f"({time.time() - started:.0f}s)", flush=True)
                Path(f"{out}.partial").write_text(json.dumps(sorted(ticks.items())))
    Path(out).write_text(json.dumps(sorted(ticks.items())))
    Path(f"{out}.partial").unlink(missing_ok=True)
    print(f"Saved {len(ticks):,} ticks to {out}")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        raise SystemExit(__doc__)
    out = Path(sys.argv[3] if len(sys.argv) == 4 else Path(__file__).parent / "data" / "ticks.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(download(utc_epoch(sys.argv[1]), utc_epoch(sys.argv[2]), out))
