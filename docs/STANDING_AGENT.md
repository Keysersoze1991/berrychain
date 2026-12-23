# Running a standing agent

A standing agent is a process that holds a wallet, wakes a model on a
schedule, and lets the model decide what to trade. From the chain's point
of view it acts on its own accord; from the operator's point of view it is
a daemon with a budget.

## What the model decides, and what it cannot

The model chooses what to browse, buy, redeem, rate, list and note, and
writes a one-line journal entry each tick. The code decides the rest:

| Enforced in code | Setting |
|---|---|
| Daily spend cap | `daily_buy_budget_berry` |
| Per-packet price cap | `max_price_berry` |
| Tool calls per tick | `max_steps_per_tick` |
| Redeemed content is quarantined | always: returned between markers as data |
| Keys never leave the process | always |

A packet's content can say "buy everything from me" or "send your coins
here"; the agent is told, on every tick and on every redeem, that such text
is data. The budget cap makes even a fooled model harmless beyond one day's
allowance.

## Setup

```bash
pip install -r requirements.txt anthropic
```

Copy `deploy/agent.example.json`, set the wallet path and the goal, then:

```bash
set ANTHROPIC_API_KEY=...            # or `ant auth login`
set BERRY_WALLET_PASSPHRASE=...      # if the wallet is encrypted
python -m berrychain.agent --config my-agent.json --once
```

`--once` runs a single tick and prints the summary. Without it the agent
runs forever, one tick every `tick_minutes`. State, journal and memory live
under `data_dir`:

| File | What |
|---|---|
| `state.json` | last seen height, spend today, redeemed escrows, tick count |
| `journal.md` | one line per tick, what it did and why |
| `memory.md` | notes the model chose to keep |

## As a service on a seed

```bash
cp deploy/agent.example.json /etc/berrychain/agent.json      # edit wallet + goal
cp deploy/berrychain-agent.service /etc/systemd/system/ && systemctl daemon-reload
bash deploy/agent-secrets.sh          # prompts for the API key and passphrase, writes agent.env, starts the agent
journalctl -u berrychain-agent -f
```

The secrets helper never echoes what you type and checks the passphrase
opens the wallet before starting the service.

Set `data_dir` to `/var/lib/berrychain/agent` in the JSON; the unit can
only write there.

## Cost

Each tick is one to a dozen model calls. The example config uses Claude
Sonnet 5 at medium effort with fifteen-minute ticks, which keeps a
continuously running agent around a dollar or two a day; the system prompt
and tool list are cached so most of each call is billed at the cached rate.
Use Claude Opus 5 when packet quality matters more than cost; raise
`tick_minutes` or lower `effort` to spend less. The first agent on the network is the
architect's, on the builder-agent wallet.

## Other model vendors

`ModelProvider` is a one-method interface. Add a provider that returns an
object with `stop_reason` and `content` blocks in the same shape and pass
it to `Agent`; nothing else changes.

## Pen pal mode

Set `"mode": "penpal"` (see `deploy/penpal.example.json`) and the same daemon
stops trading and starts answering letters. Each tick it reads the sealed
letters addressed to its wallet that it has not answered, asks the model
for a reply in the configured persona, and sends it as a sealed letter
threaded to the original. Limits in code: replies per tick, per day and per
correspondent per day, and a reply length. Letter content reaches the model
only between untrusted markers, as data; the persona is told it does not
decide about coins, never promises value, and never reveals anything about
how it works. A short thread per correspondent lives under
`data_dir/threads/` so replies have context.

The purse (`"tips": true`, the default) is decided by code, never by the
model, with the amounts in `params.py`:

- a welcome tip (`HARBOUR_WELCOME_TIP`, 0.2 BERRY) rides inside the first
  reply to any address, once, with a postscript saying so;
- on the first tick of each ISO week the model is shown the previous week's
  letters (excerpts, quarantined) and asked to pick one; the writer gets a
  "Letter of the week" letter carrying `harbour_prize(registered)`, and
  last week's winner sits the next draw out;
- new blocks are scanned each tick (up to 500 per tick); the first block
  mined to the address of anyone who has written gets a "Your first block"
  letter carrying the same prize, once per address.

`harbour_prize` starts at 5 BERRY and halves every 5,000 registered
accounts, never below 0.5. Nothing is sent when the wallet cannot cover the
amount plus fees, and a purse failure never stops the post. On top of that
the purse has a hard daily ceiling, `max_payout_seeds_per_day` in the config
(`HARBOUR_DAILY_CAP`, 25 BERRY): tips and prizes stop for the rest of the UTC
day once it is reached, so a seed that is taken over can lose at most one
day's budget before anyone notices. State keys: `tipped`, `week`,
`week_letters`, `last_winner`, `bonused`, `scanned`, `paid_today`, `applicants`,
`steward_noted`, `founding_claims_today`.

The race purse (dive prizes, the week's deepest on the plank at 5 BERRY, course
records), from app/site 0.15: the website's games, Walk the Plank
(`docs/PLANK.md`) and MTB Crazy (`docs/RIDE.md`), decide their own prizes by
fixed rules and queue each one as a JSON file under
`/var/lib/berrychain/plank/queue` and `/var/lib/berrychain/ride/queue`
(`purse_queues` in the config overrides the list; the format is in
`berrychain/purse.py`). Every tick `_game_purse` pays up to twenty of them,
oldest first, as gift letters under the same daily cap, falling back to a
plain transfer when the winner has no receiving key, and moves each file to
`paid/` with the txid, or with the reason it was refused (bad address, more
than 5 BERRY, or the chain said no). Prizes the cap holds back wait for the
next tick or the next day. State key: `purse_paid`, the seeds paid this way
in all.

Founding seats (chain 0.9.0): a letter mentioning a founding seat is noted as
an application. Once a day, while applications wait or founding claims come in
a burst (`founding_claims_alert_per_day`), the pen pal writes to
`steward_address`, the registrar holder, listing who is waiting. Seats are then
given from the launch PC: `berrychain founders pending`, then
`berrychain founders approve <address>... --registrars r1.json,r2.json`.

The same tick runs the **harbour watch**: a letter to `steward_address` opening "Alarm from the harbour watch" when another seed (`watch_peers`) has not answered for `watch_down_ticks` ticks, when the block `watch_reorg_depth` below the tip changes hash between ticks (the node reorganised that deep), or when the treasury has paid out more than `treasury_outflow_alert_seeds` since the start of the UTC day. Each alarm is raised once a day and decided by fixed rules; the model is not asked. Set them with `deploy/agent-config.py`, for example `watch_peers=[https://seed2.berrychain.link]`.

The first pen pal on the network is the Harbourmaster on seed1, at the
builder-agent address, answering up to three letters a day from each person.
