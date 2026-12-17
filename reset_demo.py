"""Reset a Deriv demo account's balance to the default ($10,000 USD).

Runs standalone, like find.py:
    python reset_demo.py              # resets the demo account in config.json, after a confirmation
    python reset_demo.py --yes        # no confirmation prompt
    python reset_demo.py ACCOUNT_ID   # a different demo account owned by the same token

The token comes from DERIV_PAT, or the systemd credential on the VM. Real accounts are refused
here before any request is made (and Deriv rejects them too).
API: POST /trading/v1/options/accounts/{account_id}/reset-demo-balance
"""
from __future__ import annotations

import json
import sys

import requests

from main import CONFIG_PATH, load_token, safe_error  # Token comes from DERIV_PAT or the systemd credential.

CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
APP_ID = CONFIG["app_id"]
PAT_TOKEN = load_token()

BASE_URL = "https://api.derivws.com"
HEADERS = {
    "Authorization": f"Bearer {PAT_TOKEN}",
    "Deriv-App-ID": APP_ID,
    "Content-Type": "application/json",
}


class _Redact:  # safe_error() only needs .token to scrub it from messages.
    token = PAT_TOKEN


def get_accounts() -> list[dict]:
    response = requests.get(f"{BASE_URL}/trading/v1/options/accounts", headers=HEADERS, timeout=30)
    response.raise_for_status()
    return response.json().get("data", [])


def describe(account: dict) -> str:
    balance = account.get("balance")
    currency = account.get("currency", "")
    shown = f"{balance} {currency}".strip() if balance is not None else "balance not reported"
    return f"{account.get('account_id')} ({account.get('account_type')}, {shown})"


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--yes"]
    account_id = args[0] if args else CONFIG["account"]["account_id"]

    try:
        accounts = {a.get("account_id"): a for a in get_accounts()}
    except Exception as exc:
        print("Could not list accounts:", safe_error(exc, _Redact))
        return 1

    account = accounts.get(account_id)
    if account is None:
        print(f"Account {account_id} is not one of this token's accounts: {', '.join(accounts) or 'none'}")
        return 1
    if account.get("account_type") != "demo":
        print(f"Refusing: {describe(account)} is not a demo account.")
        return 1

    print("Before:", describe(account))
    if "--yes" not in sys.argv[1:]:
        if input(f"Reset {account_id} to the default demo balance? Type 'yes': ").strip().lower() != "yes":
            print("Cancelled.")
            return 1

    try:
        response = requests.post(
            f"{BASE_URL}/trading/v1/options/accounts/{account_id}/reset-demo-balance",
            headers=HEADERS,
            timeout=30,
        )
    except Exception as exc:
        print("Reset request failed:", safe_error(exc, _Redact))
        return 1

    print("RESET STATUS:", response.status_code)
    if response.status_code != 200:
        print(response.text[:500])
        return 1

    try:
        after = {a.get("account_id"): a for a in get_accounts()}.get(account_id)
        print("After: ", describe(after) if after else "account not listed")
    except Exception as exc:
        print("Reset done; could not re-read the balance:", safe_error(exc, _Redact))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
