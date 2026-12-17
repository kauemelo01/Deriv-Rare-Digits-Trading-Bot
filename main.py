import requests    # pip install requests
import websockets  # pip install websockets
import asyncio, csv, json, os, shutil, subprocess, time  # Standard libraries
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from collections import deque, Counter
from pathlib import Path
from io import StringIO

# ── User settings ─────────────────────────────────────────────────────────────
# Tick receipt is elapsed millisecond ZERO, regardless of its UTC fraction.
# Ping immediately on a signal; receive its matching response within 250ms;
# start the buy within 500ms of receipt. All elapsed checks use monotonic time.
PING_RESPONSE_DEADLINE_MS = 250       # Tick receipt -> matching pong, inclusive.
PING_SEND_DEADLINE_MS     = PING_RESPONSE_DEADLINE_MS  # Do not send a stale ping.
BUY_SEND_DEADLINE_MS      = 500       # Tick receipt -> buy-send start, inclusive.
LATE_FILL_LIMIT_MS        = 250       # Buy-send start -> reply.
# A late fill also occurs if the reply OR server purchase crosses into a later
# calendar second than signal_time. This is independent of the elapsed budget.
LATE_FILL_REFERENCE_MS    = BUY_SEND_DEADLINE_MS + LATE_FILL_LIMIT_MS
FEED_CYCLE_BUDGET_MS      = 2000      # Mirror the combined buy/response allowance.
DEAD_TIMEOUT              = (FEED_CYCLE_BUDGET_MS - LATE_FILL_REFERENCE_MS) / 1000
# Defaults: (2000 - 750) / 1000 = 1.25s. A 400ms response limit gives 1.10s.
RUNTIME_TIMEOUT           = 2.0       # Shared: each HTTP request and first tick.
TRADE_TIMEOUT             = 10.0      # Separate buy-confirmation/settlement waits.
WS_OPEN_TIMEOUT           = 5.0       # WebSocket connection establishment.
WINDOW                    = 25        # Tick window displayed on render.
LOSS_SLEEP                = 10        # Minutes; 0 disables ordinary loss cooldown.
HIBERNATE_AT              = 2         # Consecutive losses triggering hibernation.
HIBERNATE                 = 12        # Hours; 0 disables hibernation.
ROLLING_WINDOW            = 10        # Retain this many trade profit/loss values.
ROLLING_TRIGGER           = 2         # Hibernate at rolling P&L <= -STAKE * this.
LOG_MAX_KB                = 2048      # KiB: cap includes the CSV header.
BASE_URL                  = "https://api.derivws.com"
BASE_DIR                  = Path(__file__).resolve().parent
CONFIG_PATH               = BASE_DIR / "config.json"
STATE_PATH                = BASE_DIR / "state.json"
LOG_PATH                  = BASE_DIR / "log.csv"
NS_PER_MS, NS_PER_SECOND  = 1_000_000, 1_000_000_000

# ── Controlled shutdown and UTC timestamps ─────────────────────────────────────
class StopBot(Exception):
    """Stop trading while preserving any pending contract for recovery."""

class Pause(StopBot):
    """Close every connection and sleep until a saved end time; main() then exits and
    systemd starts the bot fresh. Nothing runs while paused: no feed, no logging."""
    def __init__(self, seconds, message):
        super().__init__(message)
        self.seconds = seconds

class Hibernate(Pause):
    def __init__(self, seconds):
        super().__init__(seconds, f"Hibernating for {seconds / 3600:.4g} hours")

class Cooldown(Pause):
    def __init__(self, seconds):
        super().__init__(seconds, f"Loss cooldown: sleeping {seconds / 60:.3g} minutes")

def timestamp():
    # UTC is for readable logs; elapsed trading latency uses monotonic_ns instead.
    now = datetime.now(timezone.utc)
    return now.strftime("%d %b %H:%M:%S.") + f"{now.microsecond // 1000:03d}"

def format_epoch_ns(value):
    seconds, remainder = divmod(int(value), NS_PER_SECOND)
    return (datetime.fromtimestamp(seconds, timezone.utc).strftime("%d %b %H:%M:%S.")
            + f"{remainder // NS_PER_MS:03d}")

# ── Tick receipt: elapsed zero plus a frozen UTC calendar reference ─────────────
class Signal:
    # Use receipt time for both signal_time and elapsed zero, not the tick's
    # server epoch. Retain tick_epoch only as the market tick's server metadata.
    # Freeze the clock pair: later ticks or UTC changes cannot extend deadlines.
    def __init__(self, barrier, tick_epoch, received_ns, wall_ns=None, stamp=None):
        self.barrier, self.tick_epoch = barrier, int(tick_epoch)
        self.received_ns = received_ns
        self.wall_ns = time.time_ns() if wall_ns is None else wall_ns
        self.second = self.wall_ns // NS_PER_SECOND
        self.stamp = stamp or format_epoch_ns(self.wall_ns)

    def deadline(self, limit_ms):
        return self.received_ns + int(limit_ms * NS_PER_MS)

    def elapsed_ms(self, now_ns):
        return (now_ns - self.received_ns) / NS_PER_MS

    def calendar_second(self, now_ns):
        # Map elapsed time back to the original UTC clock, even across rollover.
        return (self.wall_ns + now_ns - self.received_ns) // NS_PER_SECOND

# ── Configuration and authentication ───────────────────────────────────────────
TOKEN_FILE = "/etc/deriv-bot/token"  # Root-only (mode 600) on the VM.

def load_token():
    # The API token never lives in config.json. In order:
    # 1. the service: systemd's LoadCredential=deriv-pat:/etc/deriv-bot/token passes it in
    #    a private directory that only this service can read;
    # 2. the DERIV_PAT environment variable (e.g. running locally);
    # 3. scripts run by hand on the VM (python3 find.py): read the root-only token file
    #    through non-interactive sudo, so the file itself stays unreadable to the user.
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials and (Path(credentials) / "deriv-pat").is_file():
        return (Path(credentials) / "deriv-pat").read_text(encoding="utf-8").strip()
    token = os.environ.get("DERIV_PAT", "").strip()
    if not token and shutil.which("sudo"):
        try:
            result = subprocess.run(["sudo", "-n", "cat", TOKEN_FILE], capture_output=True,
                                    text=True, timeout=10)
            token = result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            token = ""
    if not token:
        raise StopBot(f"No API token: set DERIV_PAT, or on the VM put it in {TOKEN_FILE}")
    return token

class Config:
    def __init__(self, app_id, account_id, token, name, currency, stake,
                 symbol, duration, duration_unit, strategy):
        self.app_id, self.account_id, self.token = str(app_id), str(account_id), token
        self.name, self.currency, self.stake = name, currency, float(stake)
        self.symbol, self.duration = symbol, int(duration)
        self.duration_unit, self.strategy = duration_unit, int(strategy)

    @classmethod
    def load(cls, path=CONFIG_PATH):
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        # Exactly one account per bot: a single "account" object, never a list.
        if "accounts" in data:
            raise StopBot('config.json uses the old "accounts" list; replace it with one '
                          '"account" object (see config.example.json)')
        account, trade = data.get("account"), data["trade"]
        if not isinstance(account, dict):
            raise StopBot('config.json needs one "account" object (see config.example.json)')
        cfg = cls(data["app_id"], account["account_id"], load_token(),
                  account["name"], account["currency"], account["stake"],
                  trade["symbol"], trade["duration"], trade["duration_unit"], trade["strategy"])
        if (not all((cfg.app_id, cfg.account_id, cfg.token)) or cfg.strategy not in (1, 2)
                or not Decimal(str(cfg.stake)).is_finite() or cfg.stake <= 0
                or cfg.duration <= 0):
            raise StopBot("Invalid account, stake, duration, or strategy in config.json")
        return cfg

def safe_error(exc, config):
    # HTTP/WebSocket exceptions can contain credentials or authenticated OTP URLs.
    message = str(exc).replace(config.token, "[token redacted]")
    return " ".join("[URL redacted]" if "://" in part else part for part in message.split())

def get_authenticated_ws_url(config):
    # Each WebSocket needs a fresh OTP. Validate the configured account every time.
    headers = {"Authorization": f"Bearer {config.token}",
               "Deriv-App-ID": config.app_id, "Content-Type": "application/json"}
    try:
        response = requests.get(f"{BASE_URL}/trading/v1/options/accounts",
                                headers=headers, timeout=RUNTIME_TIMEOUT)
        response.raise_for_status()
        if not any(a.get("account_id") == config.account_id
                   for a in response.json().get("data", [])):
            raise StopBot("Configured account not found for this PAT")
        response = requests.post(
            f"{BASE_URL}/trading/v1/options/accounts/{config.account_id}/otp",
            headers=headers, timeout=RUNTIME_TIMEOUT)
        response.raise_for_status()
        url = response.json()["data"]["url"]
        if not isinstance(url, str) or not url.startswith("wss://"):
            raise StopBot("Invalid authenticated WebSocket URL")
        return url
    except Exception as exc:
        raise StopBot(f"PAT authentication failed: {safe_error(exc, config)}") from None

# ── Bounded CSV log: keep the header and newest complete records ─────────────────
CSV_HEADERS = [
    "timestamp", "event", "signal_time", "purchase_time", "contract_id", "transaction_id",
    "symbol", "barrier", "stake", "currency", "buy_price", "entry_tick", "status", "profit",
    "signal_to_wire_ms", "wire_to_confirm_ms", "ping_send_ms", "ping_response_ms",
    "buy_send_ms", "buy_response_ms", "detail",
]

def csv_bytes(values):
    # csv.writer preserves quoted commas, embedded newlines and Unicode correctly.
    buffer = StringIO(newline="")
    csv.writer(buffer).writerow(values)
    return buffer.getvalue().encode("utf-8")

class BoundedCSVLog:
    def __init__(self, path=LOG_PATH, max_bytes=None):
        self.path = Path(path)
        self.max_bytes = int(LOG_MAX_KB * 1024 if max_bytes is None else max_bytes)
        self.header = csv_bytes(CSV_HEADERS)
        if self.max_bytes < len(self.header) + 256:
            raise StopBot("Log cap must leave room for the CSV header and a record")
        self.records, self.size = deque(), len(self.header)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            # Stream an old log, including multiline records; never load it all at once.
            with self.path.open(encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    self._retain(self._encode(row))
        self._rewrite()  # Also applies a newly lowered size cap at startup.

    def _encode(self, row):
        values = [str(row.get(h, "") if row.get(h, "") is not None else "")
                  for h in CSV_HEADERS]
        budget = self.max_bytes - len(self.header)
        encoded = csv_bytes(values)
        # A single huge API error must not defeat the file cap. Shorten its fields.
        while len(encoded) > budget:
            index = max(range(len(values)), key=lambda i: len(values[i].encode("utf-8")))
            value = values[index]
            marker = "[truncated]"
            original = value[:-len(marker)] if value.endswith(marker) else value
            values[index] = (original[:len(original) // 2] + marker
                             if len(value) > len(marker) + 2 else "")
            encoded = csv_bytes(values)
        return encoded

    def _retain(self, encoded):
        self.records.append(encoded)
        self.size += len(encoded)
        removed = False
        while self.size > self.max_bytes:
            self.size -= len(self.records.popleft())
            removed = True
        return removed

    def _rewrite(self):
        # Atomic replacement leaves no growing archives or partially rewritten CSV.
        temporary = self.path.with_name(self.path.name + ".tmp")
        with temporary.open("wb") as handle:
            handle.write(self.header)
            handle.writelines(self.records)
        os.replace(temporary, self.path)

    def write(self, event, **fields):
        row = {"timestamp": timestamp(), "event": event, **fields}
        encoded = self._encode(row)
        if self._retain(encoded):
            self._rewrite()
        else:
            # Append only when the resulting file is already known to fit the cap.
            with self.path.open("ab") as handle:
                handle.write(encoded)

# ── Persistent state and settlement parsing ─────────────────────────────────────
class StateStore:
    def __init__(self, path=STATE_PATH):
        self.path = Path(path)

    def read(self):
        defaults = {"consecutive_losses": 0, "pending_contract": None, "rolling_pnl": [],
                    "cooldown_until": 0.0, "hibernate_until": 0.0}
        if not self.path.exists():
            return defaults
        try:
            state = {**defaults, **json.loads(self.path.read_text(encoding="utf-8"))}
            if (not isinstance(state["consecutive_losses"], int)
                    or state["consecutive_losses"] < 0
                    or not isinstance(state["rolling_pnl"], list)
                    or any(not Decimal(str(p)).is_finite() for p in state["rolling_pnl"])
                    or any(isinstance(state[k], bool) or not isinstance(state[k], (int, float))
                           or not Decimal(str(state[k])).is_finite()
                           for k in ("cooldown_until", "hibernate_until"))):
                raise ValueError("Invalid loss history")
            state["rolling_pnl"] = [float(p) for p in state["rolling_pnl"]][-ROLLING_WINDOW:]
            return state
        except Exception:
            raise StopBot("Cannot read state.json; preserve and repair it before restarting") from None

    def write(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(state, allow_nan=False), encoding="utf-8")
        os.replace(temporary, self.path)

    def settle(self, status, profit):
        state = self.read()
        state["pending_contract"] = None
        state.pop("pending_detail", None)
        state["consecutive_losses"] = 0 if status == "won" else state["consecutive_losses"] + 1
        state["rolling_pnl"] = (state["rolling_pnl"] + [float(profit)])[-ROLLING_WINDOW:]
        if status != "won" and LOSS_SLEEP > 0:
            # Wall-clock end time, so the cooldown survives restarts of the process.
            state["cooldown_until"] = time.time() + LOSS_SLEEP * 60
        self.write(state)
        return state

def contract_result(poc):
    # Shared by normal settlement and recovery; preserve the price's numeric precision.
    price = ""
    for key in ("entry_tick", "entry_spot", "current_spot"):
        try:
            value = Decimal(str(poc[key]))
            if value.is_finite():
                price = format(value, "f")
                break
        except (KeyError, ValueError, InvalidOperation):
            continue
    status, profit = poc.get("status", "?"), float(poc.get("profit", 0))
    if not Decimal(str(profit)).is_finite():
        raise StopBot("Contract returned a non-finite profit")
    return status, profit, price

# ── Digit strategy: unchanged 25-tick disappearance logic ────────────────────────
class DigitWindow:
    def __init__(self, maxlen=WINDOW, strategy=1):
        self.maxlen, self.strategy = maxlen, strategy
        self.window, self.counts, self.previous = deque(maxlen=maxlen), Counter(), set()

    def reset(self):
        self.window.clear()
        self.counts.clear()
        self.previous.clear()

    def add(self, digit):
        before = self.counts.copy()
        if len(self.window) == self.maxlen:
            old = self.window[0]
            self.counts[old] -= 1
        self.window.append(digit)
        self.counts[digit] += 1
        if len(self.window) < self.maxlen:
            self.previous.clear()
            return []
        vanished = {d for d in range(10) if before[d] == 1 and self.counts[d] == 0}
        signals = vanished if self.strategy == 1 else {
            d for d in self.previous if self.counts[d] == 0}
        self.previous = vanished
        return sorted(signals)

# ── Trader: correlated messages, one operation at a time ─────────────────────────
class Trader:
    def __init__(self, config, log, state):
        self.config, self.log, self.state = config, log, state
        self.dw = DigitWindow(WINDOW, config.strategy)
        self.ws, self.task, self.failure = None, None, None
        self.in_flight, self.request_id = False, 0

    def check_cooldown(self):
        # A loss cooldown (including one from a loss settled by recover_pending) is spent
        # disconnected: raise Cooldown so both sockets close and main() sleeps it out.
        remaining = self.state.read()["cooldown_until"] - time.time()
        if remaining > 0:
            self.log.write("sleep", detail=f"Loss cooldown: {remaining / 60:.1f} minutes")
            raise Cooldown(remaining)

    def next_id(self):
        self.request_id += 1
        return self.request_id

    async def connect(self):
        # Obtain a distinct OTP for the trading connection without blocking the loop.
        url = await asyncio.to_thread(get_authenticated_ws_url, self.config)
        self.ws = await websockets.connect(url, open_timeout=WS_OPEN_TIMEOUT)

    async def receive(self, message_type, request_id, deadline):
        # Ignore stale replies without extending the original absolute deadline.
        while True:
            remaining = (deadline - time.monotonic_ns()) / NS_PER_SECOND
            if remaining <= 0:
                raise TimeoutError
            raw = await asyncio.wait_for(self.ws.recv(), timeout=remaining)
            received = time.monotonic_ns()  # Capture before parsing, logging or disk I/O.
            if received > deadline:
                raise TimeoutError
            message = json.loads(raw, parse_float=Decimal)
            if (message.get("msg_type") == message_type
                    and message.get("req_id", message.get("echo_req", {}).get("req_id")) == request_id):
                return message, received

    def slip(self, signal, reason):
        self.log.write("trade slip", signal_time=signal.stamp, symbol=self.config.symbol,
                       barrier=signal.barrier, detail=reason)
        print(f"{timestamp()} Trade slip: {reason}")

    def try_trade(self, signal):
        # A fatal result can arrive while the feed awaits a tick: reject new work
        # immediately, before the feed loop has propagated the shutdown exception.
        if self.failure is not None or self.in_flight:
            reason = "Bot stopping" if self.failure is not None else "Trade in progress"
            self.log.write("dropped", signal_time=signal.stamp, symbol=self.config.symbol,
                           barrier=signal.barrier, detail=reason)
            return "dropped"
        if time.monotonic_ns() > signal.deadline(PING_SEND_DEADLINE_MS):
            self.slip(signal, "ping_send_deadline_missed")
            return "trade slip"
        self.in_flight = True
        self.task = asyncio.create_task(self.execute(signal))
        return "queued"

    # ── Pre-buy gate: ping immediately; receive the pong by elapsed 250ms ───────
    async def ping_gate(self, signal):
        request_id = self.next_id()
        payload = json.dumps({"ping": 1, "req_id": request_id})
        sent = time.monotonic_ns()
        if sent > signal.deadline(PING_SEND_DEADLINE_MS):
            self.slip(signal, "ping_send_deadline_missed")
            return None
        try:
            await asyncio.wait_for(self.ws.send(payload), timeout=RUNTIME_TIMEOUT)
        except TimeoutError:
            self.slip(signal, "ping_send_deadline_missed")
            return None
        except Exception:
            self.slip(signal, "ping_transport_failed")
            raise
        if time.monotonic_ns() > signal.deadline(PING_SEND_DEADLINE_MS):
            self.slip(signal, "ping_send_deadline_missed")
            return None
        try:
            message, received = await self.receive("ping", request_id,
                                                  signal.deadline(PING_RESPONSE_DEADLINE_MS))
        except TimeoutError:
            self.slip(signal, "ping_response_deadline_missed")
            return None
        except Exception:
            self.slip(signal, "ping_transport_failed")
            raise
        if "error" in message or message.get("ping") != "pong":
            self.slip(signal, "invalid_ping_response")
            return None
        return {"ping_send_ms": signal.elapsed_ms(sent),
                "ping_response_ms": signal.elapsed_ms(received)}

    async def send_buy(self, payload, signal):
        # Check inside the send task too: scheduling must not authorize a stale buy.
        sent = time.monotonic_ns()
        if sent > signal.deadline(BUY_SEND_DEADLINE_MS):
            self.slip(signal, "buy_send_deadline_missed")
            return None
        await self.ws.send(payload)
        return sent

    # ── Direct buy, confirmation latency and late-fill handling ─────────────────
    async def execute(self, signal):
        try:
            metrics = await self.ping_gate(signal)
            if metrics is None:
                return
            cfg, request_id = self.config, self.next_id()
            payload = json.dumps({"buy": "1", "price": cfg.stake, "req_id": request_id,
                "parameters": {"amount": cfg.stake, "basis": "stake", "contract_type": "DIGITDIFF",
                    "currency": cfg.currency, "duration": cfg.duration,
                    "duration_unit": cfg.duration_unit, "underlying_symbol": cfg.symbol,
                    "barrier": str(signal.barrier)}})
            sent = time.monotonic_ns()  # Full monotonic value, never just a fractional second.
            if sent > signal.deadline(BUY_SEND_DEADLINE_MS):
                self.slip(signal, "buy_send_deadline_missed")
                return
            try:
                sent = await asyncio.wait_for(self.send_buy(payload, signal), timeout=TRADE_TIMEOUT)
            except TimeoutError:
                raise StopBot("Buy send timed out; purchase outcome is unknown") from None
            if sent is None:
                return
            send_overrun = time.monotonic_ns() > signal.deadline(BUY_SEND_DEADLINE_MS)
            try:
                message, received = await self.receive("buy", request_id,
                    sent + int(TRADE_TIMEOUT * NS_PER_SECOND))
            except TimeoutError:
                raise StopBot("Buy confirmation timed out; purchase outcome is unknown") from None
            if "error" in message:
                raise StopBot(f"Buy rejected: {message['error'].get('message', 'Unknown error')}")
            buy = message["buy"]
            contract_id = buy["contract_id"]
            detail = {"signal_time": signal.stamp,
                "purchase_time": format_epoch_ns(int(buy["purchase_time"]) * NS_PER_SECOND),
                "contract_id": contract_id, "transaction_id": buy.get("transaction_id", ""),
                "symbol": cfg.symbol, "barrier": signal.barrier, "stake": cfg.stake,
                "currency": cfg.currency, "buy_price": float(buy["buy_price"]),
                "signal_to_wire_ms": (sent - signal.received_ns) / NS_PER_MS,
                "wire_to_confirm_ms": (received - sent) / NS_PER_MS,
                "buy_send_ms": signal.elapsed_ms(sent),
                "buy_response_ms": signal.elapsed_ms(received), **metrics}
            # Save first: even a late fill has already purchased a real contract.
            state = self.state.read()
            state.update(pending_contract=contract_id, pending_detail=detail)
            self.state.write(state)
            if send_overrun:
                self.log.write("send_overrun", **detail,
                               detail="Buy send crossed its deadline; submitted contract remains tracked")
            # Independent late-fill rules: too much elapsed buy-response time,
            # a reply in a later UTC second, or a server purchase in a later second.
            # Compare whole epoch seconds: .152 -> next .000 is already later.
            late_reasons = []
            if received - sent > int(LATE_FILL_LIMIT_MS * NS_PER_MS):
                late_reasons.append(f"Buy response took {detail['wire_to_confirm_ms']:.3f} ms; "
                                    f"limit {LATE_FILL_LIMIT_MS} ms")
            if signal.calendar_second(received) > signal.second:
                late_reasons.append("Buy response received in a later calendar second than signal_time")
            if int(buy["purchase_time"]) > signal.second:
                late_reasons.append("Server purchase_time is in a later calendar second than signal_time")
            if late_reasons:
                self.log.write("late_fill", **detail,
                               detail="; ".join(late_reasons))
                raise StopBot("Late fill: pending contract saved for recovery")
            try:
                poc = await self.await_settlement(contract_id)
            except TimeoutError:
                raise StopBot("Settlement timed out; pending contract saved for recovery") from None
            status, profit, price = contract_result(poc)
            self.log.write("trade", **detail, entry_tick=price, status=status, profit=profit)
            self.state.settle(status, profit)
            print(f"{timestamp()} Settled: {status.upper()} | "
                  f"Tick: {price or 'N/A'} | P&L: {profit:+.2f} {cfg.currency}")
            self.check_hibernate()
            self.check_cooldown()  # After a loss: raises Cooldown (disconnect and sleep).
            self.dw.reset()  # Refill only after settlement.
        except Exception as exc:
            self.failure = exc  # The feed loop propagates this and closes both sockets.
        finally:
            self.in_flight = False

    # ── Settlement subscription and cleanup ────────────────────────────────────
    async def await_settlement(self, contract_id):
        request_id, subscription = self.next_id(), None
        deadline = time.monotonic_ns() + int(TRADE_TIMEOUT * NS_PER_SECOND)
        await self.ws.send(json.dumps({"proposal_open_contract": 1,
            "contract_id": contract_id, "subscribe": 1, "req_id": request_id}))
        try:
            while True:
                remaining = (deadline - time.monotonic_ns()) / NS_PER_SECOND
                if remaining <= 0:
                    raise TimeoutError
                raw = await asyncio.wait_for(self.ws.recv(), timeout=remaining)
                if time.monotonic_ns() > deadline:
                    raise TimeoutError
                message = json.loads(raw, parse_float=Decimal)
                if message.get("req_id") == request_id and "error" in message:
                    raise StopBot("API could not retrieve the contract")
                if message.get("msg_type") != "proposal_open_contract":
                    continue
                poc = message.get("proposal_open_contract", {})
                if str(poc.get("contract_id")) != str(contract_id):
                    continue
                subscription = message.get("subscription", {}).get("id", subscription)
                if poc.get("is_sold"):
                    return poc
        finally:
            if subscription:
                try:
                    await asyncio.wait_for(self.ws.send(json.dumps({"forget": subscription})),
                                           timeout=RUNTIME_TIMEOUT)
                except Exception:
                    pass  # Closing the connection also removes its subscriptions.

    # ── Startup recovery and persisted loss protection ─────────────────────────
    async def recover_pending(self):
        state = self.state.read()
        contract_id = state.get("pending_contract")
        if not contract_id:
            self.check_hibernate()
            return
        self.log.write("resume", contract_id=contract_id, detail="Recovering pending contract")
        try:
            poc = await self.await_settlement(contract_id)
            status, profit, price = contract_result(poc)
        except Exception as exc:
            status, profit, price = "lost", -self.config.stake, ""
            self.log.write("assumed_loss", contract_id=contract_id, profit=profit,
                detail=f"Pending result unavailable; counted as loss: {safe_error(exc, self.config)}")
        else:
            detail = state.get("pending_detail", {"contract_id": contract_id,
                "symbol": self.config.symbol, "stake": self.config.stake,
                "currency": self.config.currency})
            self.log.write("trade", **detail, entry_tick=price, status=status, profit=profit,
                           detail="Recovered after restart")
        self.state.settle(status, profit)
        self.check_hibernate()

    def check_hibernate(self):
        state, reasons = self.state.read(), []
        if state["consecutive_losses"] >= HIBERNATE_AT:
            reasons.append(f"{state['consecutive_losses']} consecutive losses")
        if state["rolling_pnl"] and sum(state["rolling_pnl"]) <= -self.config.stake * ROLLING_TRIGGER:
            reasons.append(f"rolling P&L {sum(state['rolling_pnl']):+.2f}")
        if reasons and HIBERNATE > 0:
            self.log.write("hibernate", detail="; ".join(reasons))
            # Wall-clock end time, so a restart cannot cut the hibernation short.
            state.update(consecutive_losses=0, rolling_pnl=[],
                         hibernate_until=time.time() + HIBERNATE * 3600)
            self.state.write(state)
            raise Hibernate(HIBERNATE * 3600)

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.ws:
            await self.ws.close()

# ── Market display and tick-feed watchdog ───────────────────────────────────────
def render(config, tick, digit, dw, actions):
    total, highest = len(dw.window), max(dw.counts.values(), default=1) or 1
    print(f"\n{format_epoch_ns(int(tick['epoch']) * NS_PER_SECOND)} "
          f"Quote: {tick['quote']} | Digit: {digit} | Window: {total}/{WINDOW} | Strategy: {config.strategy}")
    for d in range(10):
        count = dw.counts[d]
        pct = count / total * 100 if total else 0
        bar = "█" * int(count / highest * 20)
        print(f"  {d} {bar:<20} {count:2d} ({pct:5.1f}%){' <-' if d == digit else ''}")
    if actions:
        print(f"  Signals: {actions}")

async def tick_worker(trader):
    url = await asyncio.to_thread(get_authenticated_ws_url, trader.config)
    async with websockets.connect(url, open_timeout=WS_OPEN_TIMEOUT) as ws:
        await ws.send(json.dumps({"ticks": trader.config.symbol, "subscribe": 1}))
        subscribed, last_tick = time.monotonic_ns(), None
        last_epoch = None
        while True:
            if trader.failure is not None:
                raise trader.failure
            deadline = (subscribed + int(RUNTIME_TIMEOUT * NS_PER_SECOND) if last_tick is None
                        else last_tick + int(DEAD_TIMEOUT * NS_PER_SECOND))
            remaining = (deadline - time.monotonic_ns()) / NS_PER_SECOND
            if remaining <= 0:
                raise StopBot("No initial tick within runtime timeout" if last_tick is None
                              else "Dead feed: no market tick within watchdog timeout")
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(0.1, remaining))
            except TimeoutError:
                continue
            received = time.monotonic_ns()
            wall_received = time.time_ns()  # Pair before parsing or other processing.
            if received > deadline:
                raise StopBot("No initial tick within runtime timeout" if last_tick is None
                              else "Dead feed: no market tick within watchdog timeout")
            message = json.loads(raw, parse_float=Decimal)
            if "error" in message:
                trader.log.write("api_error", detail=safe_error(
                    Exception(message["error"].get("message", "Unknown error")), trader.config))
                continue
            if message.get("msg_type") != "tick":
                continue  # Pings and other traffic must not keep a dead feed alive.
            tick = message["tick"]
            epoch = int(tick["epoch"])
            if last_epoch is not None and epoch < last_epoch:
                trader.log.write("api_error", detail="Out-of-order tick ignored")
                continue
            last_tick, last_epoch = received, epoch
            # Preserve the original strategy's two-decimal digit calculation.
            digit = int(round(float(tick["quote"]) * 100)) % 10
            actions = [(d, trader.try_trade(Signal(d, epoch, received, wall_received)))
                       for d in trader.dw.add(digit)]
            if actions:
                await asyncio.sleep(0)  # Let the ping run before console rendering.
            render(trader.config, tick, digit, trader.dw, actions)

# ── Entry point, cleanup and hibernation ─────────────────────────────────────────
async def main_async(config, log, state):
    trader = Trader(config, log, state)
    try:
        await trader.connect()
        log.write("start", detail=f"v138 {config.name} {config.symbol}; stake={config.stake}; "
                  f"strategy={config.strategy}; tick receipt is elapsed zero")
        await trader.recover_pending()
        trader.check_cooldown()
        await tick_worker(trader)
    finally:
        await trader.close()

# ── Startup display: framed settings panel ─────────────────────────────────────
def render_startup(config):
    # Read live configuration/settings so the panel stays accurate after edits.
    unit = {"t": "tick", "s": "second", "m": "minute", "h": "hour", "d": "day"}.get(
        config.duration_unit, config.duration_unit)
    duration = f"{config.duration} {unit}{'s' if config.duration != 1 else ''}"
    cooldown = f"{LOSS_SLEEP:g} minutes" if LOSS_SLEEP > 0 else "Disabled"
    hibernate = (f"{HIBERNATE_AT} consecutive losses / {HIBERNATE:g} hours"
                 if HIBERNATE > 0 else "Disabled")
    groups = [
        [("Account", config.name), ("Symbol", config.symbol),
         ("Stake", f"{config.stake:g} {config.currency}"),
         ("Duration", duration), ("Strategy", config.strategy)],
        [("Tick receipt", "elapsed 0 ms"),
         ("Ping reply", f"within {PING_RESPONSE_DEADLINE_MS:g} ms"),
         ("Buy submission", f"within {BUY_SEND_DEADLINE_MS:g} ms"),
         ("Feed timeout", f"{DEAD_TIMEOUT:g} seconds")],
        [("Loss cooldown", cooldown), ("Hibernate", hibernate),
         ("Rolling P&L", f"last {ROLLING_WINDOW} trades; limit -{ROLLING_TRIGGER:g} x stake")],
    ]
    # Keep each setting on one line and size every border to the longest row.
    rows = [[f"{label:<14}: {str(value).replace(chr(13), ' ').replace(chr(10), ' ')}"
             for label, value in group] for group in groups]
    title, footer = " 📈📊🪙 ### Deriv.com Rare Digits Trader ### 🪙📊📈 ", "Press Ctrl+C to quit"
    width = 52  # Minimum width for the panel; longer rows will expand it automatically.
    border = "═" * (width + 2)
    separator = f"╠{border}╣"
    print(f"\n╔{border}╗")
    print(f"║ {title} ║")
    for group in rows:
        print(separator)
        for row in group:
            print(f"║ {row:<{width}} ║")
    print(separator)
    print(f"║ {footer:^{width}} ║")
    print(f"╚{border}╝", flush=True)

def main():
    config = log = None
    try:
        if not (0 < PING_SEND_DEADLINE_MS <= PING_RESPONSE_DEADLINE_MS
                <= BUY_SEND_DEADLINE_MS and LATE_FILL_LIMIT_MS > 0
                and DEAD_TIMEOUT > 0):
            raise StopBot("Timing limits must be positive and leave a positive feed timeout")
        config = Config.load()
        log, state = BoundedCSVLog(), StateStore()
        # Started during a pause (e.g. a manual restart): sleep out the rest before connecting.
        saved, now = state.read(), time.time()
        if saved["hibernate_until"] > now:
            remaining = saved["hibernate_until"] - now
            log.write("hibernate", detail=f"Hibernation resumed: {remaining / 3600:.2f} hours left")
            raise Hibernate(remaining)
        if saved["cooldown_until"] > now:
            remaining = saved["cooldown_until"] - now
            log.write("sleep", detail=f"Loss cooldown resumed: {remaining / 60:.1f} minutes left")
            raise Cooldown(remaining)
        render_startup(config)
        asyncio.run(main_async(config, log, state))
    except Pause as exc:  # Hibernation or loss cooldown.
        print(str(exc))
        try:
            asyncio.run(asyncio.sleep(exc.seconds))  # Connections are already closed.
        except KeyboardInterrupt:
            print("Pause interrupted")
        return 0  # systemd (Restart=always) starts the bot again once the pause is over.
    except KeyboardInterrupt:
        if log:
            log.write("stop", detail="Manual shutdown")
        return 0
    except Exception as exc:
        detail = (safe_error(exc, config) if config else str(exc) if isinstance(exc, StopBot)
                  else type(exc).__name__ + ": invalid configuration")
        print(f"Stopped: {detail}")
        if log:
            log.write("exit", detail=detail)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
