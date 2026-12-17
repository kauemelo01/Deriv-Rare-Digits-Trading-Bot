# Deriv "Rare Digits" Trading Bot

## Research findings (9 Nov – 5 Dec 2026)

**Summary: no digit strategy on Volatility indexes can be profitable. On average the bot loses about $2.63 
per $200 trade, whatever signal it uses.** The bot runs on a demo account.

### Live log
- 4,344 trades of $200 DIFFERS, 1 tick: 405 losses (9.32%), total P&L −$4,977.
- A win pays $19.30 and a loss costs $200, so the bot needs a loss rate of **8.80% or less** to break even.
  On a random digit, DIFFERS loses **10%** of the time.
- With no edge, the expected result for these trades was about −$11,400. The −$4,977 was better than average,
  which happens by luck about 7% of the time.
- No pattern predicted losses. The log was split by barrier digit, hour, weekday, date, latency, late fills,
  restarts, position in the session, time since the last trade and the previous result.
  The few leads (barrier 2 or 9, 00–04 UTC, the first 30 s after a start) were not significant
  given how many splits were tested, and they did not repeat on tick history.
- Losses do not cluster: after a loss the next trade lost 9.2% of the time, against 9.3% after a win.

### Tick history (2.3 million ticks, `research/replay.py`)
- Each 1-tick contract is decided by the **tick right after the signal**. This held for all 4,147 logged trades
  checked, so strategies can be replayed exactly on history.
- The digits are random: each appears 10.00% of the time, and the next digit equals the current one
  10.002% of the time.
- The bot's signal (a digit that just vanished from the last 25 ticks) lost 10.02% of the time
  before 25 Nov and 10.03% from 25 Nov on, over 165,629 signals.
  Windows of 10–50 ticks, the coldest or hottest digit, repeated digits and single hours all landed near 10%.
  Every lead that looked good in one period faded in the other.

### Payouts (`research/quotes.py`, $200 stake)
| Contract | Win chance | Returns on average | Average per trade |
|---|---|---|---|
| DIFFERS, OVER 0, UNDER 9 | 90% | 98.69% | −$2.63 |
| OVER/UNDER at 80% | 80% | 98.52% | −$2.95 |
| EVEN/ODD | 50% | 97.66% | −$4.69 |
| Rise/Fall | ~50% | ~94.2% | ~−$11.70 |
| MATCHES | 10% | 89.27% | −$21.46 |

Deriv prices every digit contract as if it were 1.2 points more likely to win than it is.
That costs least on the most likely bet, so DIFFERS is already the cheapest.
Combining contracts cannot help, because the averages simply add.
For example, DIFFERS plus OVER/UNDER on the current digit averages −$3.00 to −$3.14 per $200,
and adding a bet that wins on a repeat averages about −$6.30.

---

## Research tools (`research/`)

Test an idea on history before running it on the demo account. History replays in about a minute; the demo
bot makes about 160 trades a day. These scripts only read data and prices; they never buy.

```bash
export DERIV_PAT=...   # or run on the VM with the systemd credential
python research/download_ticks.py 2026-11-09 2026-12-05T17:05   # ~15 min/month -> research/data/ticks.json
python research/replay.py --split 2026-11-25 --check-log log.csv  # replay every strategy in STRATEGIES
python research/quotes.py 200                                     # live payouts for every digit contract
```

- `research/data/` is ignored by git (a month of ticks is about 57 MB).
- **To test a new idea**, add a function to `STRATEGIES` in `research/replay.py`.
  It receives the current tick's context and returns the bets to place, such as `[("DIFFERS", 5)]`.
- **How to read the results:** choose ideas by looking only at the EXPLORE period. Trust an idea only if the
  CONFIRM period agrees and the loss rate is clearly below 8.80% over thousands of bets.
  |z| below 2 is ordinary noise, and with dozens of strategies a few will pass 2 by chance.

---

## To connect via SSH:

### Direct Connection
```bash
ssh -i ~/.ssh/id_ed25519 <vm-user>@<server-ip>
```

### Quick Shortcut Connection (Recommended)
If you configure your local `~/.ssh/config` file, you can connect simply by running:
```bash
ssh gcp-free
```

---

## Configuration and API token

`config.json` is not tracked: copy `config.example.json` to `config.json` and fill in the app and account IDs.
Each bot runs exactly one account, set in the single `account` object. To trade a second account, run a second copy
of the bot in its own folder (with its own `config.json`, `state.json` and `log.csv`).
The API token is never stored in `config.json` or the repo.

On the VM, the token lives in `/etc/deriv-bot/token` (owned by root, mode 600), and systemd passes it to
the service with `LoadCredential=deriv-pat:/etc/deriv-bot/token`
(drop-in: `/etc/systemd/system/deriv-bot.service.d/credentials.conf`).

To replace the token on the VM (paste it, press Enter, then Ctrl-D):
```bash
sudo sh -c 'umask 077; cat > /etc/deriv-bot/token'
sudo systemctl restart deriv-bot.service
```

Scripts run by hand on the VM read the root-only token file through `sudo -n`, so they work directly:
```bash
source venv/bin/activate
python3 find.py
python3 reset_demo.py              # reset the demo balance to $10,000 (asks first; --yes to skip)
python3 research/quotes.py 200
```

To run locally, set the token in the environment: `read -rs DERIV_PAT && export DERIV_PAT && python main.py`.

---

## Commands to start/stop/restart/status app:

```bash
# Start the bot
sudo systemctl start deriv-bot.service
sudo systemctl stop deriv-bot.service
sudo systemctl restart deriv-bot.service
sudo systemctl status deriv-bot.service
```

---

## Browse journals:

### View live streaming logs (Real-time tracking)
```bash
sudo journalctl -u deriv-bot.service -f
```

### View the last 50 lines without paging truncation
```bash
sudo journalctl -u deriv-bot.service -n 50 --no-pager
```

---

## Exporting logs to text files:

### Export last 500 lines/boot/since:
```bash
sudo journalctl -u deriv-bot.service -n 500 --no-pager > logs.txt
sudo journalctl -u deriv-bot.service -b --no-pager > logs.txt
sudo journalctl -u deriv-bot.service --since "2026-11-07 00:00:00" --no-pager > logs.txt
```

---

## To copy logs from VM to local machine:

*Note: Always run these `scp` commands from your **local machine's terminal**, not inside the VM.*

### Using the SSH Config Shortcut (Easiest)
```bash
scp gcp-free:~/Deriv-Rare-Digits-Trading-Bot/log.csv ~/Downloads/
```

### Using the Direct Key Path and Static IP
```bash
scp -i ~/.ssh/id_ed25519 <vm-user>@<server-ip>:~/Deriv-Rare-Digits-Trading-Bot/log.csv ~/Downloads/
```

---

## Infrastructure Maintenance Utilities:

### Check Network Bandwidth (1 GB Always Free Limit Monitor)
```bash
bash check_bandwidth.sh
```

### Live Background Process Traffic Audit
```bash
sudo nethogs
```
