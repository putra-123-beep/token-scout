---
title: "My Token Scout Agent Was 82% Idle: What Sentry Traces Showed"
published: false
tags: devchallenge, sentrychallenge
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

TokenScout is a small ReAct-style agent that answers one question: *should I spend
time on this Solana token?* Give it a mint address and it gathers facts — trading
pairs and liquidity from DexScreener, a safety report from RugCheck, the SOL price
from CoinGecko — then gives a verdict: **LOOK** (worth a closer look), **WATCH**
(interesting but wait), or **SKIP** (not worth it), with reasons.

- **Model:** `z-ai/glm-5.3-flash` via NVIDIA NIM (free, OpenAI-compatible)
- **Harness:** plain Python, hand-rolled tool loop (max 6 tool calls per run),
  OpenAI function calling — no agent framework
- **Who it's for:** anyone who scouts early Solana tokens and wants a fast,
  evidence-based first pass instead of reading raw API dumps

## Demo

Working link: **https://putra-123-beep.github.io/token-scout/** — it replays the
agent's real traced runs: the BONK span waterfall (model/tool spans with latency,
tokens and bytes), the before/after token-waste fix, and every run's verdict.
The full run logs behind those numbers are in the repo under `runs/`, and the
agent itself runs with two commands (see Code).

## Code

https://github.com/putra-123-beep/token-scout

One file, `scout_agent.py`: the hand-rolled tool loop, the three tools
(`token_overview`, `safety_report`, `sol_price`), the tool-output summarizer,
and all the Sentry instrumentation.

```bash
git clone https://github.com/putra-123-beep/token-scout
cd token-scout
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export NIM_API_KEY="nvapi-..."   # free NVIDIA NIM key
export SENTRY_DSN="https://...@o...ingest.sentry.io/..."   # optional, enables tracing
.venv/bin/python scout_agent.py DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 bonk
```

## How I Traced My Agent with Sentry

TokenScout uses the Sentry Python SDK (`sentry-sdk` 3.0.2) with the
`OpenAIIntegration`. Every run is one `gen_ai.invoke_agent` span; every model
call is auto-traced as a `gen_ai.chat` span (with prompt/completion token counts
from the API response); every tool call runs inside a `gen_ai.execute_tool`
span carrying the tool name, input, output size in bytes, and HTTP status.
`traces_sample_rate=1.0` — every run is captured, because each run is expensive
in wall time (see below) and I wanted all of them.

I look at the traces in Dashboards → AI Agents (Overview, Models, Tools), the
AI Spans view of a single trace, and Conversations.

## What the Traces Showed

### 1. How the agent performs

Real numbers from the runs (10 Dec 2026), all from the Sentry traces and the
matching local run logs. Cost is $0 throughout — the model runs on NVIDIA
NIM's free tier (40 RPM / 10,000 req/day).

**Smoke test — Wrapped SOL:** 499.11 s total, 2 model calls, 2,901 tokens.
Model call #1 took 410.42 s (prompt 426 / completion 123); the tools were fast
(DexScreener 7.56 s / 1,398 bytes, RugCheck 4.95 s / 1,634 bytes); the verdict
call took 75.99 s (prompt 1,888 / completion 464). The verdict was correct:
SKIP, because Wrapped SOL is just SOL in wrapped form — no edge to find,
however safe it is (RugCheck risk 1/100).

**BONK, before the fix:** 326.15 s total, 9,100 tokens. The verdict call's
prompt was **7,844 tokens** — 17.7× the 444-token prompt of the first call.

| Step (BONK, before) | Latency | Prompt tokens / size |
| --- | --- | --- |
| Model call #1 (pick tools) | 245.61 s | 444 in / 176 out |
| `token_overview` (DexScreener) | 9.91 s | 1,560 bytes fetched |
| `safety_report` (RugCheck) | 11.34 s | **2,552,840 bytes fetched** |
| Model call #2 (verdict) | 58.92 s | **7,844 in** / 636 out |

### 2. What went wrong

The agent was feeding the model raw API output. That sounds harmless until you
look at what RugCheck actually returns for a popular token: **2.55 MB** for
BONK — 1,286 markets, insider networks, events, thousands of holder entries.
My code capped the dump at 12,000 characters, which sounds safe, but the first
12,000 characters of that JSON are almost entirely holder-list noise. Two
things went wrong at once:

1. **Wasted tokens.** The verdict call's prompt ballooned 444 → 7,844 tokens,
   and ~6,000 of those tokens were holder addresses and numbers the verdict
   never cited. The verdict only ever used about ten fields: the risk score,
   the mint/freeze authorities, one risk, and the top holders.
2. **Buried signal.** Because the cap kept the *first* 12,000 characters, the
   fields that actually matter for a safety verdict — insider networks, total
   liquidity — were cut off. The "before" verdict never mentioned them, not
   because they weren't there, but because they were past the truncation point.

I found this in the trace, not by guessing: the `gen_ai.execute_tool` span for
`safety_report` showed 2,552,840 output bytes, and the very next `gen_ai.chat`
span showed a 7,844-token prompt. The two spans sit next to each other in the
trace, and the cause and effect are visible in one screenshot.

### 3. How you fixed it

I added a summarizer between the tool and the model. Each tool result is now
reduced to the fields a verdict needs *before* it enters the conversation:

- `safety_report` → 850 characters: normalized score, rugged flag, mint/freeze
  authorities, the risks list, top 5 holders, total holders, total liquidity,
  market count, insider-network count, graph-insiders-detected.
- `token_overview` → top 3 pairs by liquidity with price, liquidity, volume,
  price change, buys/sells, market cap (~240 characters for BONK).

Re-running the exact same BONK scenario after the fix:

| | Before | After |
| --- | --- | --- |
| Verdict-call prompt tokens | 7,844 | **1,226 (−84%)** |
| Total tokens per run | 9,100 | **2,562 (−72%)** |
| Tool-output characters fed to the model | 13,560 | **1,089 (−92%)** |
| Raw bytes still fetched (unchanged) | 2,554,400 | 2,555,715 |

The verdict changed from LOOK to WATCH — same core facts, plus the signal the
old truncation had hidden: one insider network flagged (48 graph insiders) and
the top 3 wallets holding ~26%. Less noise in, better judgement out.

**Fresh pump.fun mint, after the fix:** 686.92 s total, 2,144 tokens. Model call
#1 took 614.74 s (prompt 439); the tools took 1.31 s and 2.25 s; the verdict
call took 68.37 s with a **1,096-token prompt**. Verdict WATCH: clean safety
(1/100), but only ~$19K liquidity, a $55K market cap, and one wallet holding
20.4% of supply. Note the fresh token's raw RugCheck report is small (9,741
bytes) — the 2.55 MB case is specific to popular tokens like BONK, which is
exactly when the summarizer earns its keep.

One honest caveat: model latency varies a lot run to run on the free NIM tier
(call #1 took 245.61 s before the fix and 81.64 s after, with the identical
444-token prompt; across all four runs call #1 ranged 81.64–614.74 s), so I am
**not** claiming the fix made the model faster. The token reduction is the
fix's effect; the latency is the free tier's.

While fixing this I also hit a second, smaller issue: the after-fix re-run
crashed on an `APITimeoutError` because the model client had a 180 s timeout
and a slow call exceeded it — and the crash discarded the whole run log,
because logs were only written at the end. I raised the timeout to 600 s, added
one retry on timeouts, and made the run log stream each record to disk as it
happens. The re-run then completed cleanly.

## Traces and Screenshots

The agent now sends real traces to Sentry (org *Sumbar Pdg*, project
*token-scout*, environment `sentry-challenge`). Three traced runs on
12 Dec 2026, each one `gen_ai.invoke_agent` span containing two
`gen_ai.chat` spans (auto-traced by `OpenAIIntegration`, with token usage)
and two `gen_ai.execute_tool` spans (`token_overview`, `safety_report`):

| Run (12 Dec 2026, UTC) | Trace ID | Duration | Tokens | Verdict |
| --- | --- | --- | --- | --- |
| BONK, 02:32 | `ef1d297c270147dd992b9907e335755e` | 102.77 s | 2,469 | WATCH |
| WIF, 02:34 | `57fba8bdc1f24466ad29fe4cc06da8bb` | 10.68 s | 1,571 | SKIP |
| USDC, 02:35 | `1eaeea07ad1542f3b947f1b32dbc290a` | 114.57 s | 2,366 | SKIP |

The traced BONK run reproduces the fix end-to-end inside Sentry: the
`safety_report` tool span shows 2,552,643 raw bytes fetched but only 848
characters fed to the model, and the verdict call's `gen_ai.chat` span shows
a **1,159-token prompt** — against 7,844 tokens for the same scenario before
the summarizer (−85%). Total run tokens: 2,469, against 9,100 before (−73%).

One trace also caught a data problem worth seeing: in the WIF run,
DexScreener returned an empty pair list (2 bytes) and RugCheck returned
almost nothing (47 bytes), so the agent correctly answered SKIP on missing
data rather than inventing a market. The tool spans make that obvious at a
glance — both HTTP 200, both nearly empty.

[TODO — Sentry screenshots: AI Agents overview, the BONK trace's AI Spans
view showing model + tool spans, Conversations view. Traces are live in the
project above; screenshots to be captured from the dashboard before
submission.]

## Bonus

Yes — wasted tokens, found via the traces (see "What went wrong" above):
the verdict call's prompt went from 7,844 tokens to 1,226 (−84%) after
summarizing tool output, and the fix also surfaced insider-network signal the
old truncation had hidden. No broken tool calls were found in these runs — all
three tools returned HTTP 200 in every run — so there is nothing to report
there, and I would rather say that than invent one.
