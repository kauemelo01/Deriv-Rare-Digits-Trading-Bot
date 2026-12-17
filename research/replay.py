"""Replay digit strategies on downloaded tick history, at Deriv's real payouts.

    python research/replay.py [research/data/ticks.json] [--split 2026-11-25] [--check-log log.csv]

Why this works: a 1-tick digit contract bought on the signal tick is decided by the last digit of
the very next tick (checked against the live log with --check-log). So every strategy can be
tested on history in seconds, with no account and no money, instead of weeks of demo trading.

Each strategy is tested twice: on the EXPLORE period (before --split) and the CONFIRM period
(from --split on). Pick ideas by looking at EXPLORE only; trust one only if CONFIRM agrees.
To add an idea, write a function in STRATEGIES below: it receives a Context for the current
tick and returns the bets to place on it as (contract, barrier) pairs.
"""
import argparse, csv, json, math
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path

STAKE = 200.0
# Payout per 1 unit staked, by win probability in tenths, quoted for 1HZ50V on 2026-12-05.
# Deriv prices each digit contract as if it were 1.2 points more likely to win than it is.
# Refresh with research/quotes.py.
PAYOUT = {9: 1.0965, 8: 1.23155, 7: 1.4045, 6: 1.634, 5: 1.95315,
          4: 2.4272, 3: 3.20515, 2: 4.717, 1: 8.9272}
WINDOWS = (10, 15, 20, 25, 30, 40, 50)


def wins(contract, barrier, digit):
    if contract in ("EVEN", "ODD"):
        return digit % 2 == (0 if contract == "EVEN" else 1)
    return {"DIFFERS": digit != barrier, "MATCHES": digit == barrier,
            "OVER": digit > barrier, "UNDER": digit < barrier}[contract]


def win_tenths(contract, barrier):
    if contract in ("EVEN", "ODD"):
        return 5
    return {"DIFFERS": 9, "MATCHES": 1, "OVER": 9 - barrier, "UNDER": barrier}[contract]


class Context:
    """Digits up to the current tick, plus rolling windows like the bot's DigitWindow."""
    def __init__(self):
        self.digits = deque(maxlen=max(WINDOWS) + 2)
        self.windows = {w: deque() for w in WINDOWS}
        self.counts = {w: Counter() for w in WINDOWS}
        self._vanished = {w: [] for w in WINDOWS}
        self.epoch = 0

    def add(self, digit, epoch):
        self.digits.append(digit)
        self.epoch = epoch
        for w in WINDOWS:
            window, count = self.windows[w], self.counts[w]
            full = len(window) == w
            before = {d: count[d] for d in range(10)} if full else None
            if full:
                count[window.popleft()] -= 1
            window.append(digit)
            count[digit] += 1
            self._vanished[w] = ([d for d in range(10) if before[d] == 1 and count[d] == 0]
                                 if full else [])

    @property
    def digit(self):
        return self.digits[-1]

    @property
    def previous(self):
        return self.digits[-2] if len(self.digits) > 1 else None

    @property
    def hour(self):
        return datetime.fromtimestamp(self.epoch, timezone.utc).hour

    def vanished(self, w=25):
        """Digits that just disappeared from the last w ticks: the bot's strategy 1 signal."""
        return self._vanished[w]

    def full(self, w=25):
        return len(self.windows[w]) == w

    def absent(self, w=25):
        return [d for d in range(10) if self.full(w) and self.counts[w][d] == 0]

    def only(self, w, pick):
        """The single hottest (pick=max) or coldest (pick=min) digit in the window, if unique."""
        if not self.full(w):
            return []
        target = pick(self.counts[w][d] for d in range(10))
        found = [d for d in range(10) if self.counts[w][d] == target]
        return found if len(found) == 1 else []


def likelier_side(d):
    """The higher-probability OVER/UNDER bet that loses if digit d repeats."""
    return ("OVER", d) if d <= 4 else ("UNDER", d)


def covers_repeat(d):
    """The OVER/UNDER bet that wins if digit d repeats (a 'hedge')."""
    return ("UNDER", d + 1) if d <= 4 else ("OVER", d - 1)


STRATEGIES = {
    **{f"DIFFERS digit that vanished from last {w}": (lambda c, w=w: [("DIFFERS", d) for d in c.vanished(w)])
       for w in WINDOWS},
    "DIFFERS any digit absent from last 25": lambda c: [("DIFFERS", d) for d in c.absent(25)],
    "DIFFERS coldest digit in last 25": lambda c: [("DIFFERS", d) for d in c.only(25, min)],
    "DIFFERS hottest digit in last 25": lambda c: [("DIFFERS", d) for d in c.only(25, max)],
    "DIFFERS current digit": lambda c: [("DIFFERS", c.digit)],
    "DIFFERS after a repeated digit": lambda c: [("DIFFERS", c.digit)] if c.digit == c.previous else [],
    "MATCHES digit that vanished from last 25": lambda c: [("MATCHES", d) for d in c.vanished(25)],
    "OVER/UNDER current digit, likelier side": lambda c: [likelier_side(c.digit)],
    "DIFFERS + OVER/UNDER on current digit": lambda c: [("DIFFERS", c.digit), likelier_side(c.digit)],
    "DIFFERS + hedge that wins on a repeat": lambda c: [("DIFFERS", c.digit), covers_repeat(c.digit)],
    "EVEN every tick": lambda c: [("EVEN", None)],
    **{f"DIFFERS vanished-25, hour {h:02d} UTC": (lambda c, h=h: [("DIFFERS", d) for d in c.vanished(25)]
                                                  if c.hour == h else []) for h in range(24)},
}


def load_ticks(path):
    raw = json.loads(Path(path).read_text())
    return [int(e) for e, _ in raw], [int(round(float(p) * 100)) % 10 for _, p in raw], dict(raw)


def randomness(epochs, digits):
    n = len(digits)
    count = Counter(digits)
    stat = sum((count[d] - n / 10) ** 2 / (n / 10) for d in range(10))
    pairs = [(digits[i], digits[i + 1]) for i in range(n - 1) if epochs[i + 1] - epochs[i] == 1]
    repeat = sum(a == b for a, b in pairs) / len(pairs)
    print(f"{n:,} ticks, {datetime.fromtimestamp(epochs[0], timezone.utc):%d %b %H:%M} to "
          f"{datetime.fromtimestamp(epochs[-1], timezone.utc):%d %b %H:%M} UTC")
    print("Digit frequencies: " + "  ".join(f"{d}:{100 * count[d] / n:.2f}%" for d in range(10))
          + f"   (chi-square {stat:.1f} on 9 df; above ~16.9 would be suspicious)")
    print(f"Next digit equals current digit: {100 * repeat:.3f}% (chance: 10%)\n")


def replay(epochs, digits, split):
    # per strategy and period: bets, net result, expected wins, variance of wins, actual wins
    totals = {name: [[0, 0.0, 0.0, 0.0, 0] for _ in range(2)] for name in STRATEGIES}
    context = Context()
    for i in range(len(digits) - 1):
        context.add(digits[i], epochs[i])
        if epochs[i + 1] - epochs[i] != 1:
            continue  # A gap in the feed: the next tick is not the deciding one.
        outcome, period = digits[i + 1], 0 if epochs[i] < split else 1
        for name, strategy in STRATEGIES.items():
            for contract, barrier in strategy(context):
                t = totals[name][period]
                tenths = win_tenths(contract, barrier)
                won = wins(contract, barrier, outcome)
                t[0] += 1
                t[1] += STAKE * (PAYOUT[tenths] - 1) if won else -STAKE
                t[2] += tenths / 10
                t[3] += tenths / 10 * (1 - tenths / 10)
                t[4] += won
    return totals


def report(totals, split):
    def cell(t):
        if not t[0]:
            return f"{'-':>30}"
        z = (t[4] - t[2]) / math.sqrt(t[3]) if t[3] else 0.0
        return f"{t[0]:>10,} {t[1] / t[0]:>+9.2f} {z:>+8.2f}"
    day = datetime.fromtimestamp(split, timezone.utc).strftime("%d %b")
    print(f"Average result per ${STAKE:.0f} bet, and z = how far wins are from pure chance "
          "(|z| < 2 is ordinary noise).")
    print(f"{'':<46}{'EXPLORE: before ' + day:^30} | {'CONFIRM: ' + day + ' on':^30}")
    print(f"{'strategy':<46}{'bets':>10} {'avg':>9} {'z':>8} | {'bets':>10} {'avg':>9} {'z':>8}")
    for name, (explore, confirm) in totals.items():
        print(f"{name:<46}{cell(explore)} | {cell(confirm)}")


def check_log(path, ticks):
    """Confirm the outcome rule: each logged trade was decided by the tick right after its signal."""
    matched = checked = 0
    for row in csv.DictReader(open(path, newline="")):
        if row["event"] != "trade" or not row["entry_tick"] or "Recovered" in row["detail"]:
            continue
        signal = int(datetime.strptime(f"{datetime.now(timezone.utc).year} {row['signal_time']}",
                                       "%Y %d %b %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp())
        if signal + 1 not in ticks:
            continue
        checked += 1
        decider = int(round(float(ticks[signal + 1]) * 100)) % 10
        lost = decider == int(row["barrier"])
        matched += (float(ticks[signal + 1]) == float(row["entry_tick"])
                    and lost == (row["status"] == "lost"))
    print(f"Log check: {matched:,} of {checked:,} logged trades were decided by the tick right after "
          "the signal, with the same result.\n")


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("ticks", nargs="?", default=here / "data" / "ticks.json")
    parser.add_argument("--split", default="2026-11-25", help="UTC date where CONFIRM starts")
    parser.add_argument("--check-log", help="bot log.csv to validate the outcome rule against")
    args = parser.parse_args()
    epochs, digits, ticks = load_ticks(args.ticks)
    split = int(datetime.fromisoformat(args.split).replace(tzinfo=timezone.utc).timestamp())
    randomness(epochs, digits)
    if args.check_log:
        check_log(args.check_log, {int(e): p for e, p in ticks.items()})
    report(replay(epochs, digits, split), split)
