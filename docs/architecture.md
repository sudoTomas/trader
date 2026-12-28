# Salamander — Architecture

Salamander (package and CLI: `trader`) is an agentic-first autonomous trading agent. Greenfield successor to **trading-agent** (v1),
which is frozen as a private reference archive. This document is the source of truth for the
design; where a decision was learned the hard way, the lesson is catalogued in
[`lessons.md`](lessons.md) and linked by slug.

## Prime directive

**The LLM proposes, the deterministic RiskGuard disposes, the broker executes.** The only
path from an idea to a submitted order runs through the RiskGuard chain in pure Python. No
LLM output, no MCP tool, and no API caller can place an order any other way.

## Principles

1. **Deterministic safety chain.** Every order intent passes one ordered, fail-closed
   `RiskGuard`. Limits are code, never prompt text.
2. **No market-data storage.** The live loop fetches bars on demand and computes indicators
   in-process. A small immutable `bars` cache exists only for replay-shaped work. (v1 stored
   full candle windows per tick → a 3.6 GB table and 19 GiB loads;
   [no-market-data-storage](lessons.md#no-market-data-storage).)
3. **One service layer, three surfaces.** Every capability is a command or query registered
   once in `surfaces/services.py` and exposed identically via REST API, MCP server, and CLI.
   Agentic-first means the MCP tools and the API are first-class, not afterthoughts.
4. **Per-role model routing.** A registry maps each LLM role → (provider, model, credential).
   The money-path decide runs on any OpenAI-compatible endpoint (`TRADER_DECIDE_*`) or the
   self-hosted Nemotron preset; research/compiler roles run on Grok (or `TRADER_RESEARCH_*`).
   No global endpoint assumption. (v1 had one hardcoded URL + `api_key="EMPTY"`.)
5. **Paper-only, hard-gated.** Live trading is impossible unless an explicit env flag is set;
   the default build cannot construct a live client.
6. **Everything auditable.** Every state-changing action writes an append-only `audit_events`
   row. Every decision journals the exact context version it saw (research, prompt, output).

## What we deliberately did NOT carry from v1

- **LangGraph.** The pipeline is linear and deterministic; a StateGraph bought nothing but
  14 GB of never-resumed Postgres checkpoints. Future desk fan-out is `asyncio.gather`;
  human-in-the-loop is an approvals table, not a graph interrupt
  ([no-langgraph-checkpoints](lessons.md#no-langgraph-checkpoints)).
- **The evolution / strategy-discovery engine.** Mothballed in v1; its fitness signal was
  computed on corrupt data anyway ([no-market-data-storage](lessons.md#no-market-data-storage)).
  Discovery, if it returns, is a separate offline service over the bars cache — parametric
  families first.
- **IBKR / IB Gateway.** Its auth/session model dominated its integration cost (daily
  re-login, gateway container, autoheal; [ibkr-deferred](lessons.md#ibkr-deferred)).
  Abandoned for now. To add it back: implement the `Broker` protocol against v1's
  `apps/agent/src/trading_agent/adapters/broker/ibkr.py` and its reconcile
  (`.../adapters/broker/reconcile.py`) — the reference is preserved.
- **macro-lab.** Retired in v1; forecasts lost to a naive baseline 25/26, VaR was
  `np.random`, regime was degenerate ([macro-lab-retired](lessons.md#macro-lab-retired)).
  Macro context now comes from the
  operator-curated Research Desk, not a forecasting service.

## Package layout

```
src/trader/
├── core/       # domain types (Symbol, AssetClass, Decision, OrderIntent, Position, Bar);
│               # market calendars (always_open, nyse). Pure, no I/O.
├── data/       # MarketData protocol; alpaca_data (primary), twelve_data (fallback), fred;
│               # local indicators (RSI/SMA/EMA/realized-vol); bars read-through cache.
├── llm/        # provider registry {role→(provider,model,credential)}; nemotron client
│               # (MUST send chat_template_kwargs.enable_thinking=false — lessons.md);
│               # xai device-code OAuth (+ XAI_API_KEY fallback); usage metering.
├── brokers/    # Broker protocol; alpaca/ (REST + trade-updates stream). ibkr = docs only.
├── risk/       # RiskGuard ordered chain; account breakers; approvals; kill switches; kelly.
├── loop/       # SignalScheduler → ContextBuilder → Decider → Executor → Journal.
├── research/   # brief generator (Grok); x_sentiment (x_search, degraded-honest);
│               # Research Desk (notes store, Grok macro-view compiler, md-mirror export);
│               # screener (M5).
├── store/      # db.py; repos; ONE baseline migration.
├── surfaces/   # services.py (command/query registry) → api/ (FastAPI) + mcp/ (FastMCP
│               # streamable HTTP /mcp) + cli/ (typer). Health identical on all three.
└── ops/        # config (pydantic-settings); structlog; lifespan; /health.
```

## The money path (crypto slice = first vertical)

```
SignalScheduler → ContextBuilder → (analyst desk) → Decider → (Confirm) → (critic)
  → RiskGuard → Executor → Journal
```

- **SignalScheduler** — event-driven wakeups: heartbeat, price-move, vol-spike, sentiment,
  position-risk. Per-asset-class cadence and calendar gating (crypto = always_open; equities
  = nyse). Cooldowns start on dispatch, not evaluation
  ([cooldowns-start-on-dispatch](lessons.md#cooldowns-start-on-dispatch)).
- **ContextBuilder** — fetch ~100 bars/interval from Alpaca Data, compute indicators locally,
  attach the recent journal, and read every **Source** the Bot version subscribes to, each in
  its own budgeted lane. No LLM tool calls in this hot path (v1 bound 28 MCP tools here →
  120 s timeouts;
  [indicators-over-mcp-returned-null](lessons.md#indicators-over-mcp-returned-null)).
- **Sources** (#124, `loop/sources.py`) — `read(symbol, as_of=None, params) -> SourceSlice`.
  `macro_view`, `brief`, `fred`, `sentiment`, `held_position` (the exit-review block,
  which carries the latest sentiment) and the OpenBB three, `earnings`, `options` and
  `fundamentals` (#141). A Source only reads what a producer already wrote
  (the compilers, the sentiment poller, the OpenBB producer, FRED on use, the positions
  row), so the live path stores no market data. `as_of=None` reads current; a timestamp pins the read to the state
  that existed then. Each slice carries a **Source version**: `macro_views.version`,
  `briefs.version`, `sentiment_scores.id`, `openbb_snapshots.id`, `series@obs_date` for
  FRED, a content hash for the held position. A Bot's spec lists `sources: [{source, params}]`; Bot #1's comes from
  the lane flags (FRED and the Macro View always, the brief with `TRADER_BRIEFS_ENABLED`, the
  held position with `TRADER_EXIT_REVIEW_ENABLED`). RiskGuard never imports Sources
  (asserted by test). The sentiment poller scores held symbols only; a store-defined Bot's
  sentiment subscription may set `params.poll_unheld` (default off, `set_sentiment_poll`
  on every door and the desk's Bots page) to have its unheld symbols scored too, at the same
  cadence. Bots under the Supervisor share one poll stamp per symbol, so the polled set is
  held ∪ opted-in Bots' symbols, each once per cadence.
- **OpenBB producer** (#141, `research/openbb.py`) — OpenBB (Apache-2.0) runs as its own
  `openbb-api` sidecar (own venv or container, pinned, `infra/openbb/`); the trader only
  calls its REST routes (`data/openbb.py`), never imports it. `refresh_openbb` (every door;
  `trader-openbb-refresh.timer`) asks keyless providers for every Bot's US stocks and
  appends one compact dated summary per kind to `openbb_snapshots`: the next earnings
  report (Nasdaq calendar) and last surprise, ATM IV / implied move / put-call skew (Cboe,
  Nasdaq as fallback), and price targets, ratios, insider trades and short interest
  (Nasdaq, SEC, FINRA). A breaker per provider skips one that failed three times running
  for 6 h; a failed fetch writes nothing, so the Source shows its last row with its age
  (flagged `STALE` past 3 d / 2 d / 10 d). A sidecar that is down only means no new rows.
  A row has no older vintage (a consensus or a chain is only known as of its read), so its
  availability time is its fetch: replay, and the earnings blackout in replay, see it only
  from then on.
- **Point in time** (#142, `loop/pit.py`) — every slice carries its **availability time**
  (when the newest thing in it became public), and the ContextBuilder reads every Source
  through one guard: in replay a read is clamped to `as_of` (a clock past it is served as of
  it) and a slice dated after `as_of`, or undated, is refused. FRED prints count from the end
  of their day, so an 11:00 step reads yesterday's VIX close. Look-ahead tests cover every
  subscribable Source (asserted).
- **Vendor Sources** (#142, `loop/vendor_sources.py`; producers in `research/edgar.py`,
  `polymarket.py`, `retail.py`, run by `research/vendors.py`) — `sec_filings` (recent
  8-K/10-Q/10-K and as-filed fundamentals; needs `TRADER_SEC_EDGAR_USER_AGENT`),
  `polymarket` (market-wide odds on Fed decisions, CPI, recession) and `retail_sentiment`
  (StockTwits message and label counts, Reddit post counts; its own lane beside X sentiment).
  Each producer writes `vendor_reads` rows (the id is the Source version) only while some
  Bot subscribes, at its own cadence, in the background of the tick. EDGAR items carry their
  acceptance times, so a later row serves the past item by item, restatements at the vintage
  then on file; Polymarket and retail counts have no vintage and serve replay only from
  their fetch on. All three are off until a Bot subscribes, and blind replay drops them.
  `TRADER_POLYMARKET_IN_MACRO_VIEW` (a gate, off) also feeds the latest odds to the Macro
  View compiler, citable as `[poly:<id>]`. Doors: `vendor_reads`, `collect_vendor`.
- **Shadow signals** (#144) — two more Sources, `kronos` and `crypto_derivatives`, scored
  before any Bot reads them. `kronos` sends the symbol's last 400 1h bars to the Kronos-small
  sidecar (`infra/kronos/`, its own GPU container, `TRADER_KRONOS_URL`) and keeps N sampled
  paths apart: share of paths up, median, p10 and p90 return `TRADER_SIGNAL_HORIZON_BARS`
  ahead. `crypto_derivatives` reads BTC/ETH perp funding, open interest and its 24h change,
  and mark-vs-index basis from Binance, Bybit and OKX through ccxt public endpoints. Both
  fetch on use and store nothing; every reading lands in `decisions.signals`. A
  subscription reaches the prompt only with `params.in_prompt` (default off;
  `set_signal_prompt` on every door); Bot #1 subscribes journal-only with
  `TRADER_SHADOW_SIGNALS_ENABLED`. `signal_scores` scores the journal against later bars
  (Kronos band coverage and hit rate, funding/OI rank IC). Kronos replays point-in-time
  (bars from the replay's frozen provider); the derivatives Source reads nothing in replay.
  Runbook: `runbooks/shadow-signals.md`.
- **Telegram channel calls** (`trader.calls`, `TRADER_CALLS_ENABLED`, off) — not a Source:
  no Bot reads it. Inside the API process a poller reads one Telegram channel with a stored,
  Fernet-sealed session (read-only: never sends or marks read) into `channel_posts`, edits
  as versions. The `calls` Role parses each post once into a call, an update or other
  (`call_parses`), updates link to their call by reply chain (else the coin's newest recent
  call), and a scorer replays each call's exit ladder over 15-minute bars fetched on demand
  (`call_scores`, results only). The scorecard and its gate are a report; Phase 1 places no
  orders and imports no executor, broker or RiskGuard. Doors: `channel_posts`,
  `channel_calls`, `call_scorecard`, `calls_poll`, `calls_backfill` (`/calls*`; 409 while
  off or with no session; while Telegram is not connected the reads answer and poll and
  backfill answer 503). The poller connects in the background with backoff and reconnects
  after a drop; `backfill` stores the history and processes it as a background task.
  Runbook: `runbooks/telegram-calls.md`; spec:
  `superpowers/specs/2026-11-12-telegram-signals-bot-design.md`.
- **Decider** — one Nemotron completion, JSON-schema-validated, 1 retry with the validation
  errors fed back. Transient (infra) vs crash errors classified so infra blips don't arm
  backoff ([transient-vs-crash-backoff](lessons.md#transient-vs-crash-backoff)). Runs in
  **shadow mode** first: journal the decision, submit nothing. Its output is the
  **Draft**: action, side, notional, cited rationale (a hold is a Draft with no order).
- **Confirm** (`confirm` role, `TRADER_CONFIRM_*`, absent unless configured) — Jev, a
  judgment model, answers atomic Noul judgments (p(true) each) about every open or close
  Draft over a named JSON state (`symbol`, `draft`, `market`, `research`, `position`):
  whether the rationale is grounded in what the state shows, whether it names a catalyst,
  whether research points against the side, and for a close whether the opening thesis is
  broken. It always judges the raw Draft, before the critic. The questions, thresholds and
  veto rule live together in `loop/confirm_questions.py`; code, not Jev, decides. Only an
  **open** can be vetoed (`TRADER_CONFIRM_VETO_ENABLED`, default on): a vetoed open becomes
  a hold; off, the rule's outcome is still recorded as `would_veto`. A close is judged and
  recorded, never vetoed. The record lands in the decision's `confirm` column (`answers`,
  `rule`, `would_veto`, `veto_reason`, `vetoed`, `verdict` veto / pass / recorded,
  `questions_version`, `cost_usd`); rows from the journal-only stage (#99) keep their old shape.
  Unreachable, slow, HTTP error or malformed answers journal a skip with the status text,
  never a veto, and the Draft proceeds; a blind replay step is never sent. A Confirm can
  never open a trade the Draft did not propose or change its notional.
- **Critic** (desk, `TRADER_DESK_ENABLED`) — a cross-model second opinion that can only
  approve, shrink or veto the Draft; fails open to a journaled pass-through.
- **RiskGuard** — ordered, fail-closed chain; each check returns allow / deny(reason) /
  clamp(size, reason): paper-gate → kill switches (trading paused, drift) → per-class policy
  (crypto long-only, equity shortability, session open) → min hold (exits only: the
  model's close of a position its Bot opened less than `TRADER_RISK_MIN_HOLD_SECONDS`,
  default 4 h, ago is denied; only a Draft is held, never the stop;
  `reports/2026-10-30-sentiment-churn.md`) → stop cooldown (no opens on a
  symbol the stop just closed) → earnings blackout (no opens or adds on a US stock from
  `TRADER_RISK_EARNINGS_BLACKOUT_DAYS`, default 1, sessions before its report through the
  report session, from the OpenBB producer's calendar row; no row or a stale one fails
  open with a warning in the verdict) → sizing clamps (max position frac,
  notional floor, kelly cap) → no-trade band (an open or add below
  `TRADER_RISK_NO_TRADE_BAND_FRAC`, default 1%, of the Bot's Sleeve after the clamps is
  denied; trims, closes and the stop never reach it) → concurrency + trades/day → daily-loss + weekly-drawdown
  breakers → approval threshold (large orders park as pending) → full close (an exit for at
  least 98% of the holding's value closes the held qty, so a dollar-rounded close leaves no
  dust) → whole shares (a symbol the
  venue will not fill fractionally gets a share count, rounded down; its `fractionable` and
  `tradable` flags come from Alpaca's assets endpoint when the loop starts, and a failed
  lookup fails closed to whole shares). Unreadable input = deny.
  (Consolidates what v1 scattered across sleeve/translator/tournament;
  [risk-chain-consolidated](lessons.md#risk-chain-consolidated).)
- **Stop-loss** (#74) — deterministic, in the loop, before the model: a held position whose
  loss against its entry reaches its stop on two ticks in a row is closed in full. The stop
  is `TRADER_RISK_STOP_VOL_MULT` (default 2) of the symbol's typical daily moves (its 1h
  mark vol scaled to a day), capped at `TRADER_RISK_STOP_LOSS_FRAC` (default 8%), which is
  also the stop when no vol is known (`risk/limits.py::stop_loss_frac_for`; the multiplier
  is chosen in `reports/2026-10-22-bot-1-exits.md`). It is closed by quantity, through the
  same RiskGuard chain, journaled with trigger `stop_loss`. Pause and drift still block it; a blocked stop retries every tick and journals
  once per outcome. A position with no entry price is journaled as unprotected.
- **Executor** — Alpaca paper only. Idempotent `client_order_id`; persist the order row
  before submit; trade-updates WebSocket → fills ledger. Closes must eventually land; opens
  are best-effort + journaled ([closes-must-land](lessons.md#closes-must-land),
  [crypto-fees-from-asset](lessons.md#crypto-fees-from-asset)).
- **Journal** — every wakeup (including suppressed/shadow) writes a row: trigger, full
  prompt, raw output, risk verdicts, desk verdicts, the Confirm, `macro_view_version` and
  `brief_version`, `source_versions` (`{source: {version, as_of}}` for every Source read),
  `signals` (every shadow-signal reading, in the prompt or not), cost, latency, `bot_id` and `bot_version`. Replay-ready: replay reads the same Sources
  pinned to each step and records the same `source_versions` on the step.
- **Replay** (`eval/replay.py`) — reruns the decide stage over a window into
  `eval_runs`/`eval_steps`, with a crude one-position book that runs the live stop, its
  cooldown, the min hold, the earnings blackout (from the calendar row fetched by each
  step) and the no-trade band. Every replayed fill pays the cost model in
  `eval/costs.py` (#139): half the quoted spread, else 5 bp equities/ETFs or 10 bp crypto;
  a 2 bp fee plus Alpaca's 25 bp crypto taker fee; square-root impact
  (coefficient × daily vol × √(order / average daily dollar volume), from the step's 1h
  bars). The summary reports `gross_pnl` and `net_pnl` side by side (`TRADER_REPLAY_*`,
  each 0 = off). Replay only: live fills are the venue's. A **blind** run (#140,
  `eval/blind.py`, `blind` on every surface) withholds the ticker (alias `ASSET_A`),
  calendar dates (`bar t-k`) and dollar values (a price index, first bar = 100; sizes as
  % of the Sleeve) from every prompt it renders, drops the free-text Sources (Macro View,
  briefs) and maps the model's %-size back to dollars before the book. Named vs blind over
  one window (`scripts/replay_blind_compare.py`) measures how much replay P&L is recall.
- **Bots** (#123, `loop/bots.py`) — the loop runs as **Bot #1** (`bot-1`). A Bot's spec
  (each symbol with its Symbol mode — `live`, or `shadow` under `TRADER_SHADOW_MODE` /
  `TRADER_SHADOW_SYMBOLS` — the trigger config, its Sources, the desk lane, the decide
  prompt's digest and `account_id`) lives in `bots` and append-only `bot_versions`. Bot #1's
  spec is derived from Settings and seeded at boot: a new, audited version only when it
  differs. Every decision (stop-loss and shadow rows included), order and parked approval
  carries `bot_id`; decisions also carry `bot_version`. Rows from before Bots are backfilled
  to Bot #1 with no version; `eval_runs` and `usage_daily` have the column but new rows are
  not stamped yet. Read on every surface: `trader bot list|show`, `/bots`, MCP
  `get_bots`/`get_bot` ([ADR 0003](adr/0003-bots-share-one-account-through-sleeves.md)).
  Every other Bot is defined in the store only (#126): `create_bot`, `new_bot_version`
  (symbols with their Symbol modes — `replay`, `shadow`, `live` — Sources, prompt variant,
  trigger overrides, a fixed `sleeve.capital_usd`) and `set_symbol_mode`, each a new
  append-only, audited version; the version commands refuse Bot #1, which follows Settings.
  **The Owner rule**: a write (Bot #1's boot seed included) that would make a second Bot
  live on a symbol is refused, under one advisory lock so two writes cannot race.
- **Prompt variants** (#126, `loop/decider.py` `PROMPT_VARIANTS`) — the decide rules are
  named variants in code; a Bot spec's `prompt.variant` selects one and `prompt.sha256`
  records its digest, so a text change is a new Bot version. `default` is Bot #1's rules
  byte for byte; `equity-largecap` (Bot #2) requires a confirmed uptrend before an open
  (price above sma_20 and ema_12, no falling closes), prefers `hold` on mixed evidence and
  reads sentiment, the brief and the Macro View explicitly. The Confirm judges by the
  same variant. Same output schema for every variant.
- **Supervisor** (#126, `loop/supervisor.py`) — runs every Bot, Bot #1 (built from
  Settings) first, the rest loaded from the store and rebuilt from the next tick when their
  version moves. It owns what the Bots share: market data read through a per-tick,
  in-memory cache (each symbol's quote and bars fetched once per tick however many Bots
  read it; nothing stored), the one LLM registry, a semaphore so at most
  `TRADER_LOOP_MAX_CONCURRENT_DECIDES` (default 2) Bots call the decide model at once, the
  one executor and its one fills stream. Each tick runs the due Bots with `asyncio.gather`.
  Each **BotRunner** (`loop/runner.py`; `LoopRunner` is its old name) keeps its own
  triggers and cooldowns, journal history (its own rows on the symbol), single-flight
  lock, crash backoff, pause, Sources, prompt and Sleeve: a fixed-Sleeve Bot marks, stops
  and prompts on its own ledger and its Sleeve's equity, never another Bot's holding. Only
  Bot #1 rolls the account's breakers. A Bot with no live symbol gets no executor; replay
  symbols are not run. `loop_status` / `wake_trader` take an optional `bot` (default
  Bot #1). Bot #2 (`bot-2-largecap`, six large caps in shadow) is created once by an
  operator command: `docs/runbooks/second-bot.md`.
- **Sleeves** (#125, `risk/sleeves.py`) — each Bot trades a Sleeve: `sleeve.capital_usd`
  in its spec (a fixed dollar amount, or null = the whole account, which is Bot #1's) and
  `bot_positions`, folded from fills through `orders.bot_id` by the same delta the account
  takes (an unattributed order is Bot #1's), with realized P&L. RiskGuard reads it as data
  (`RiskContext.sleeve`): sizing and Kelly against the Sleeve's equity (capital + realized +
  marked; the account's for a whole-account Sleeve), "is this reducing", full close, the
  position cap and the executor's crypto held-qty clamp against the Sleeve's position (a Bot
  cannot close another Bot's holding), concurrency and trades/day for the Bot and for the
  account, in-flight orders and stop cooldown per (Bot, symbol). `risk_state` is scoped:
  `account` (pause, drift, breakers: the **Account halt**, every Bot) and `bot:<id>` (that
  Bot's pause, and breakers on a fixed Sleeve's equity; a whole-account Sleeve's breakers
  are the account's). `pause`/`resume`/`resume_breaker` take an optional `bot`; the Bot read
  shows its Sleeve (capital, positions, risk). Reconcile also checks that the Sleeves sum to
  `positions`; a mismatch sets drift (Account halt), and adopting the venue puts each
  difference into the one Sleeve that holds the symbol, else Bot #1's.

### Universe

The seed registry (`core/symbols.py`) lists BTC/USD and ETH/USD (crypto, always open),
SPY (US equity, long-only until shortability earns its own gate), and the commodity ETF
slice GLD / SLV / USO (`COMMODITY_ETF`: long-only by class default, NYSE calendar,
fractionable, Alpaca spells them like equities so they ride the equities data chain —
SIP bars behind the delayed end, IEX quotes — and the same notional day orders). A
symbol is class defaults plus overrides; a new ticker joins `TRADER_LOOP_SYMBOLS` and
`TRADER_SHADOW_SYMBOLS` together and earns its flip in the journal
([per-symbol-shadow](lessons.md#per-symbol-shadow)).

## Operator Research Desk

Lets the operator feed hand-picked macro/market research the trader weighs when deciding.
Design informed by the ai-quoting LLM-wiki audit (borrow the consumption discipline, avoid
the unversioned out-of-repo maintenance).

- **`research_notes`** — immutable markdown notes (title, body, tags, target asset
  classes/symbols, source, status `active|disputed|retired`). **Auto-stale** after a default
  window unless pinned/evergreen. Captured from anywhere via `submit_research_note` (MCP),
  `POST /research/notes` (API), `trader note add` (CLI).
- **`macro_views`** — a **versioned compiled digest**. A Grok "compiler" role recompiles
  (debounced) on note change: a global thesis + per-asset-class sections. Rules (from the
  ai-quoting anti-slop pattern): every claim cites note ids; contradictions preserved as
  `disputed`, never LLM-resolved; **price levels frozen as example-not-current — the pattern
  is the knowledge** (flows and aggregates in millions or more are dated facts and stay
  unstamped); stale/retired notes drop out. Sections are keyed by the traded asset
  classes only (`crypto`, `us_equity`, `commodity_etf`), and every entry is written to fit
  the lane: a thesis cap plus a section cap that together fit its budget, one fix-up round
  trip when the model overshoots, and whatever still does not fit drops whole at write
  time (#187). Nemotron fallback if xAI is quarantined.
- **Advisory firewall (structural, not just prompt).** The decide prompt receives a budgeted
  Macro View slice in its **own lane** — operator judgment and market facts starve
  independently; entries drop whole, never truncated mid-thought; empty → the block is
  omitted. **RiskGuard never reads the Macro View**: research shapes direction and conviction,
  never sizing or breakers. Every decision journals its `macro_view_version`.
- **Read-only markdown mirror.** Notes + the current view export one-way to a git-tracked
  `research/` folder for Obsidian-style browsing. Edits there do NOT flow back (single owner).
- **Hermes is a capture client, never a dependency.** A Hermes skill can distill a forwarded
  article or voice memo and call `submit_research_note` — but the trader never calls outward,
  and capture works from CLI/API with Hermes absent.
- **Graduation path.** A claim that recurs and is quantifiable ("VIX > 30 → halve crypto
  exposure") graduates from advisory prose into a deterministic, backtestable RiskGuard/config
  parameter and leaves the Desk's advisory role.

## Screener (M5)

`research/screener.py` reduces a **static universe shipped in the repo**
(`data/universe.py`: the S&P 100, source and date cited in the file) to a bounded
shortlist. Data path: one or two Alpaca free-tier multi-symbol daily-bars requests
(`AlpacaData.get_daily_bars_multi`, `feed=sip` with a delayed `end`, `next_page_token`
followed), fetched on each query and never stored — the `bars` cache is not involved
([no-market-data-storage](lessons.md#no-market-data-storage)). The ranker is pure and
deterministic, no LLM: 20d and 60d momentum, 20d annualized realized vol (from
`data/indicators.py`), 20d average dollar volume; the score is risk-adjusted momentum
(mean of the two returns over the vol), dollar volume is a liquidity floor
(`TRADER_SCREENER_MIN_DOLLAR_VOLUME_USD`), the loop's own `TRADER_LOOP_SYMBOLS` are
excluded, ties break on the ticker, and every candidate carries its metrics and a
plain-language reason. It is one query on three doors — `GET /screener`, the
`get_screener` MCP tool, `trader screener run` — and is **not wired into the decide
loop**: a name earns its place in `TRADER_LOOP_SYMBOLS` (shadow first) by the operator's
hand, never by the screener.

## LLM layer

- **Provider registry**: `{role → (provider, model, credential_source)}`. Roles: `decide`
  (`TRADER_DECIDE_*`, else the Nemotron preset), `brief` / `compiler` / `sentiment` (Grok,
  else `TRADER_RESEARCH_*`), with per-role fallback. `confirm` is Jev alone
  (`TRADER_CONFIRM_*`): Jev answers question sets, never a JSON schema, so it is never a
  decide, analyst or research backstop.
- **Providers** (model picker, #102; slice #103): hosted and local model servers stored as
  data (`llm_providers`), added from presets on every surface (`trader provider …`,
  `/providers`, MCP). Keys are Fernet-encrypted with `TRADER_SECRETS_KEY`, write-only
  (`••••last4`), operator key only, audited without the value
  ([ADR 0002](adr/0002-provider-keys-in-postgres.md)). A Provider on a loopback or private
  address is local. A Provider a current Chain uses cannot be removed.
- **Anthropic adapter** (#104, `llm/anthropic.py`): Claude serves any chat Role through the
  official `anthropic` SDK (1.x, built on httpx2), never an OpenAI-compatible shim. System
  → `system`, a schema → `output_config.format` after `anthropic.transform_schema` (bounds
  the API does not take become description hints; callers still validate with pydantic).
  Model lists come from the Models API; a Chain entry with no model gets
  `claude-opus-5-5`. No SDK retries (the Chain falls through), status-only errors, and a
  reply cut off at `max_tokens` or refused is an error, not a half answer. A free-form map
  in a schema (the compiler's `sections`) is closed to `{}` on the wire, so a Claude
  compiler writes the global thesis only.
- **Profiles** (#107): named, renamable combinations of Chains (`llm_profiles`,
  append-only `llm_profile_versions`), one active. Its current version overrides the
  `.env` chain per Role, per call: the process builds ONE registry (`create_app`) that asks
  the Profile store for each call's Chain, so a switch reaches the loop, desk, compiler,
  briefs and replays on their next call with no restart; a Role the Profile leaves out
  keeps `.env`. The Role filter: decide/analyst/critic/brief/compiler take chat Providers,
  sentiment xAI only (x_search), confirm Jev only or an empty Chain (off). Saving a Chain,
  activating and reverting the active Profile run the **Probe** first (`llm/probe.py`): one
  unmetered call per entry in the Role's real contract on a synthetic context; a failing
  first entry refuses the change, a failing fallback saves with a warning
  ([ADR 0001](adr/0001-instant-decide-model-swap.md)). Every journaled decision records
  `profile_version` (NULL on `.env`) and `served_by` (`provider:model`, fallback included).
  Changes are audited with the caller and surface (`api`/`cli`/`desk`/`mcp`). The Nemotron
  thinking guard follows the URL: a Provider at `TRADER_NEMOTRON_BASE_URL` gets it, no
  other does. Surfaces: `trader profile …`, `/profiles`, `/roles`, MCP.
- **Pricing** (#105, `llm/pricing.py`): every (Provider, model) prices from, first hit
  wins: local Provider → $0 (whatever the model; the same open-weight id on a hosted
  Provider is paid); a manual override (`llm_price_overrides`, any surface, audited);
  the Provider's own list (OpenRouter; xAI and Together unconfirmed, not used); LiteLLM's
  public catalog (Provider-prefixed id first); else unknown ($0, logged once). Remote
  sources are fetched at most once a day per URL and a failed fetch keeps the last copy.
  Model lists and `/roles` show each price with its source; Profile-served clients are
  priced at build, so `usage_daily` meters what the picker shows. `.env`-served roles
  keep the `PRICES` table in `llm/usage.py`.
- **Spend caps** (#108, `llm/caps.py`): a daily USD cap per Role (`llm_spend_caps`), apart
  from Profiles, so a switch never lifts one; the critic's default is
  `TRADER_DESK_CRITIC_DAILY_USD` (the old desk budget, now enforced here). Before each
  call the shared registry checks the Role's spend today in `usage_daily`; at the cap its
  paid models (non-zero metered price) sit out the UTC day and a free one later in the
  Chain serves. The first hit a day is logged and audited. With nothing free left the
  Role fails as in an outage (decide: journaled error, transient backoff). Saving a Chain
  returns an estimate (7-day average token volume × the first model's price), and a
  hosted model with no price is refused in a capped Role. Surfaces: `trader cap …`,
  `/caps`, MCP.
- **Nemotron preset** (`TRADER_NEMOTRON_BASE_URL`, default `http://localhost:8009/v1` — a
  vLLM you host): every request MUST send `chat_template_kwargs: {enable_thinking: false}`
  or throughput collapses to ~0.35 tok/s
  ([nemotron-thinking-off](lessons.md#nemotron-thinking-off)); the preset bakes it in and a
  generic URL equal to the preset's gets the same flag, but it is never sent to a vendor
  API. A self-hosted endpoint typically has no auth — that is network trust, so it stays
  on a LAN. A shared instance should keep the decide loop off contention (research roles
  live on Grok partly for this reason).
- **xAI / Grok** via SuperGrok **device-code OAuth** (RFC 8628, `auth.x.ai`): persist the
  rotating refresh token BEFORE serving the access token (single-use), lock-serialized
  refresh, 403 = entitlement (quarantine, no retry). `XAI_API_KEY` is a first-class fallback.
  An `xai` Provider added without a key signs with that same login (one manager per
  process), so a Profile can put Grok on any chat Role, decide included; with no login
  and no `XAI_API_KEY` its Probe fails and a Chain falls through.
  Endpoint surface settled by a spike (`/v1/responses` hosts x_search regardless).
- **Usage metering**: real token counts surfaced from every provider (vLLM returns them),
  priced per model; budget gates see actual spend. (v1 recorded `None` locally → budgets
  always read $0.)

## Data layer

- **Alpaca Data** primary (crypto + US equities, free with broker keys), **Twelve Data**
  fallback, **FRED** for macro series (VIX etc.). REST for the engine; providers' MCP servers
  are for agent research only, never the hot path.
- **Indicators** computed locally from fetched bars (RSI/SMA/EMA/realized-vol) — ~30 lines of
  numpy, no network. (v1 fetched these over MCP and got null for 987/987 decisions.)
- **`bars` cache**: immutable `(symbol, interval, ts) → OHLCV`, read-through, MB-scale,
  bounded retention. Not a live-path dependency; for replay/screener only.

## Surfaces (agentic-first)

`surfaces/services.py` is the single registry of commands (state-changing) and queries
(read-only). API routes, MCP tools, and CLI subcommands are thin adapters over it — one
capability, defined once, three doors.

- **REST API** (FastAPI): mandatory API-key auth; startup fails without a key unless
  `AUTH_DISABLED=true` (explicit dev opt-out). (v1 silently disabled auth when the var was
  unset.)
- **MCP server** (FastMCP, streamable HTTP at `/mcp`): ~19 tools generated from the service
  registry. Deliberately **no raw place-order tool** — orders exist only through the
  RiskGuarded loop. Tools: health, portfolio, positions, decisions, wake_trader,
  pause/resume, risk status, resume_breaker, approvals (list/approve/deny), briefs, sentiment,
  bars, usage, research (submit/list/retire note, get_macro_view), bots (read, create, new
  version, set Symbol mode), flatten_all (confirm-gated).
- **CLI** (typer, `trader ...`): wraps the same services over the API for operator use.

## Safety invariants (summary)

- Live client construction refuses unless `ALPACA_LIVE_ENABLED=true` (default absent).
- No order path exists outside RiskGuard; unreadable risk input = deny, never allow.
- Breaker + pause state is DB-backed and survives restart, per scope (account, each Bot).
- A Bot can reduce or close only what its own Sleeve holds; the Sleeves sum to the
  account positions, which match the venue, or the account halts.
- `audit_events` is append-only (no UPDATE/DELETE in code).
- API auth mandatory outside explicit dev mode.
- Blocking I/O (broker/data fetches) runs off the event loop so `/health` stays responsive
  ([sync-tick-blocked-health](lessons.md#sync-tick-blocked-health) — a sync tick blocked the loop
  and autoheal restart-looped the container).

## Deployment

Two supported shapes, one runbook ([`docs/runbooks/deploy.md`](runbooks/deploy.md)):
**compose** — Postgres 16 + the published image `ghcr.io/sudotomas/trader` (reference,
`infra/docker-compose.yml`) — or the API as a **host systemd user unit** over the compose
db (`infra/systemd/` templates). Configuration is entirely `.env`; the decide model is
whatever `TRADER_DECIDE_*` names, or a self-hosted Nemotron at `TRADER_NEMOTRON_BASE_URL`.
The machine the project was developed on (a GPU box sharing memory with vLLM, hence the
compose memory cap) is an appendix, [`docs/deploy/dgx-spark.md`](deploy/dgx-spark.md),
not a requirement.

## Milestones

M0 Foundation (scaffold, CI, service layer + 3 surfaces, store + auth) · M1 Market data ·
M2 LLM layer · M3 Money path crypto (shadow → gated live-paper) · M4 Research (Desk + briefs
+ sentiment) · M5 Expansion (equities, commodity ETFs, screener, desk, replay eval, IBKR
add-back). Tracked on GitHub: [sudoTomas/trader/issues](https://github.com/sudoTomas/trader/issues)
([`docs/tracker.md`](tracker.md)).
