# scalper101 — China-news forward test

Tests one idea with paper money: **Chinese financial and crypto news reaches some feeds before
the wider market reacts. Can an LLM read it fast enough to trade the move on Binance after fees?**

```
9 news feeds ──poll every 3–15s──▶ dedupe across feeds ──▶ LLM classifier (OpenRouter, Jev Router)
                                                              │  asset / direction / confidence / horizon
                                                              ▼
                       Binance public prices ◀── paper trade (fill at ask/bid, stop / target / time exit)
                                             ◀── markouts for every directional call (1-second prices)
                                                              ▼
                                                  SQLite ──▶ Markdown report
```

There is **no code that places real orders**. Prices come from Binance's public market-data API,
which needs no key.

## Quick start

```bash
pip install -r requirements.txt
python -m scalper check              # every feed, Binance data and the LLM, once
python -m scalper run --minutes 60   # forward test (omit --minutes to run until Ctrl-C)
python -m scalper report             # writes data/reports/report_<time>.md and prints it
python -m scalper markouts           # finish markouts that came due after a run stopped
python -m pytest                     # unit tests, no network
```

Everything is stored in `data/forward_test.sqlite`, so you can stop and restart a run without
losing data. Restarting won't classify the same items twice.

**API key.** In the `scalper101` cloud environment, the OpenRouter key is injected by the
network proxy, so no variable is needed. Anywhere else, run
`export OPENROUTER_API_KEY=sk-or-...` first. The model defaults to `typesafe/jev-router`;
override it with `OPENROUTER_MODEL`.

## What the report measures

1. **Feeds.** Lag from each feed's timestamp to our fetch. On stories carried by more than one
   feed, which feed was first and by how many seconds.
2. **LLM.** Latency, cost, which model the router actually used, and the total time from
   publication to decision.
3. **Signal quality.** For every directional call, whether or not it was traded, the price move
   in the predicted direction at +10s, +30s, +60s, +5min and +15min. Each is measured twice:
   - **from publication**: the edge a zero-latency trader would have had;
   - **from our decision**: the edge this system can actually get.

   The gap between the two is the *latency cost*. That gap is the core of the "trade while the
   market catches up" idea.
4. **Paper trades.** P&L with the real spread included, then net of three fee levels:
   - spot taker 0.10%/side;
   - spot with the BNB discount, 0.075%/side;
   - USD-M futures taker, 0.05%/side (priced from spot as a proxy).
5. **Verdict.** It stays "not enough data" until there are at least 30 closed trades. Treat
   anything under about 100 trades across different market days as anecdotal.

## Trading rules (paper)

These live in `scalper/config.py`. A call is traded when it is:
- relevant and new, and not a recap or follow-up;
- confidence ≥ 0.6;
- on an asset with a live Binance USDT pair;
- decided ≤ 120s after publication;
- on a symbol with no open position, with at most 5 positions open overall.

Each trade is $1,000 notional. It exits at a 60 bps stop, a 150 bps target, or when the
model's horizon runs out, clamped to 30–900s. Prices are checked every 2s.

## Sources

Lags below come from the first 30-minute run (Saturday 2026-11-28). The samples are small, so
let the report's feeds table replace them as data accumulates.

| name | feed | measured lag (feed timestamp → our fetch) |
|---|---|---|
| `wallstreetcn` | 华尔街见闻 live, through the `api-one-wscn.awtmt.com` host (the main host is unreachable from the cloud) | ~4s |
| `sina` | 新浪财经 7x24 | ~8s; first on most shared stories |
| `odaily` | Odaily 星球日报 RSS (crypto) | ~8s |
| `foresight` | Foresight News (crypto; the payload is zlib + base64) | ~2s (1 item) |
| `jin10` | 金十数据 flash | **~61s, consistently**: the free feed looks delayed; real-time is a paid tier |
| `eastmoney` | 东方财富 7x24 | ~180s |
| `binance_listing` / `binance_delisting` | Binance announcements | new tokens usually aren't tradable on Binance spot yet |
| `tg_wublockchainenglish` | Wu Blockchain (Telegram web preview) | |

Not used:
- CLS 财联社: its API needs request signing.
- BlockBeats, Jinse, TechFlow and Weibo: unreachable or refused from the cloud environment.

To add a feed, write a `Source` subclass in `scalper/sources.py`, save a real response under
`tests/fixtures/`, and add a test. In the cloud environment, its host also has to be added to
the network allowlist.

## Run it on Railway

The `scalper101` Railway project runs `python -m scalper run` as an always-on background
service in the Singapore region, with no public URL. Railway builds it from this repository's
`claude/confident-mayer-62tsq4` branch, so a push there redeploys the service.

| variable | value |
|---|---|
| `OPENROUTER_API_KEY` | your key. Set it yourself in the Railway dashboard (service → Variables). |
| `SCALPER_DB_PATH` | `/data/forward_test.sqlite`, on the persistent volume mounted at `/data` |
| `OPENROUTER_MODEL`, `TRADING_MODE`, `BINANCE_DATA_URL` | `typesafe/jev-router`, `paper`, `https://data-api.binance.vision` |
| `SCALPER_REPORT_EVERY_S` | `21600`: a full report is printed to the logs every 6 hours |

Without a valid key, the service logs `LLM rejected the API key` and retries every 5 minutes
instead of restarting over and over. Setting the variable redeploys it.

To read results:
- search the deploy logs for `REPORT`;
- or run `railway ssh` in this repository, then `python -m scalper report --stdout` inside the
  container. Reports are also saved under `/data/reports/`.

## Run it on a Raspberry Pi (or any always-on Linux box)

A multi-day forward test needs a machine that stays up. A Pi works: the harness mostly waits on
the network and uses little CPU. You need Raspberry Pi OS bookworm (Python 3.11) or newer.

```bash
git clone -b claude/confident-mayer-62tsq4 https://github.com/twahidin/scalper101.git
cd scalper101 && ./deploy/install_pi.sh
```

The first run creates `~/.config/scalper101/env` (private, mode 600) and stops. Put your
OpenRouter key on its `OPENROUTER_API_KEY=` line, then run `./deploy/install_pi.sh` again. The
second run:
- installs the dependencies into `.venv`;
- runs `python -m scalper check`;
- installs a `scalper101` systemd service, which restarts after crashes and reboots.

```bash
journalctl -u scalper101 -f                 # live log
.venv/bin/python -m scalper report          # report from data/forward_test.sqlite
git pull && ./deploy/install_pi.sh          # update and restart
```

If the repository is private, `git clone` asks for your GitHub username and a personal access
token. A fine-grained token with read-only Contents access to this repository is enough. You
can also log in with `gh auth login` first.

## Constraints that affect viability

- **Binance's trading API (`api.binance.com`) answers HTTP 451 from this cloud environment.**
  It blocks this location. Paper trading on public data works. Live trading would have to run
  somewhere your Binance account is legitimately allowed, not through a VPN, and live API keys
  must never be stored in a cloud environment.
- **WebSockets don't work through the cloud proxy**, so feeds and quotes are polled. Fetch lag
  is measured, not hidden.
- **Feed timestamps come from each publisher's own clock.** The container's clock is checked
  against Binance every 10 minutes.
- **A cloud session is reclaimed when idle**, which suits runs of up to a couple of hours. A
  multi-day forward test belongs on a machine that stays up. It only needs Python and outbound
  HTTPS.
