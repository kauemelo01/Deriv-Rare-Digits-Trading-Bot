from __future__ import annotations

import asyncio
import json

import requests
import websockets


from main import CONFIG_PATH, load_token  # Token comes from DERIV_PAT or the systemd credential.

APP_ID = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))["app_id"]
PAT_TOKEN = load_token()

BASE_URL = "https://api.derivws.com"


def get_demo_account_id() -> str:
    response = requests.get(
        f"{BASE_URL}/trading/v1/options/accounts",
        headers={
            "Authorization": f"Bearer {PAT_TOKEN}",
            "Deriv-App-ID": APP_ID,
            "Content-Type": "application/json",
        },
        timeout=30,
    )

    print("ACCOUNTS STATUS:", response.status_code)

    data = response.json()

    print(json.dumps(data, indent=2))

    accounts = data.get("data", [])

    for account in accounts:
        if account.get("account_type") == "demo":
            return account["account_id"]

    raise RuntimeError("No demo account found")


def get_ws_url(account_id: str) -> str:
    response = requests.post(
        f"{BASE_URL}/trading/v1/options/accounts/{account_id}/otp",
        headers={
            "Authorization": f"Bearer {PAT_TOKEN}",
            "Deriv-App-ID": APP_ID,
            "Content-Type": "application/json",
        },
        timeout=30,
    )

    print("OTP STATUS:", response.status_code)

    data = response.json()

    print(json.dumps(data, indent=2))

    return data["data"]["url"]


async def get_balance(ws_url: str) -> None:
    async with websockets.connect(ws_url) as ws:
        print("Connected to authenticated websocket")

        await ws.send(json.dumps({
            "balance": 1
        }))

        response = json.loads(await ws.recv())

        print()
        print("BALANCE RESPONSE:")
        print(json.dumps(response, indent=2))


async def main() -> None:
    account_id = get_demo_account_id()

    print()
    print("DEMO ACCOUNT:", account_id)

    ws_url = get_ws_url(account_id)

    print()
    print("WS URL:")
    print(ws_url)

    print()

    await get_balance(ws_url)


if __name__ == "__main__":
    asyncio.run(main())