# TokenScout

A small ReAct-style Solana token scout agent, traced with Sentry Agent Tracing.
Built for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)
(DEV Community, Dec 2026).

Give it a Solana mint address and it gathers facts — trading pairs and liquidity
from DexScreener, a safety report from RugCheck, the SOL price from CoinGecko —
then gives a verdict: **LOOK** / **WATCH** / **SKIP**, with reasons.

- **Demo (working link):** https://putra-123-beep.github.io/token-scout/ —
  replays the real traced runs (span waterfall, before/after token fix)
- **Code:** https://github.com/putra-123-beep/token-scout

## Stack

- **Model:** `z-ai/glm-5.3-flash` via NVIDIA NIM (free, OpenAI-compatible endpoint)
- **Harness:** plain Python, hand-rolled tool loop (max 6 tool calls/run), OpenAI
  function calling — no agent framework
- **Tracing:** `sentry-sdk` 3.0.2 + `OpenAIIntegration`
  - one `gen_ai.invoke_agent` span per run
  - model calls auto-traced as `gen_ai.chat` spans (with token usage)
  - every tool call in a `gen_ai.execute_tool` span (tool name, input, output
    bytes, HTTP status)
  - `traces_sample_rate=1.0`

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install sentry-sdk openai
# LLM key (NVIDIA NIM, free): export it — the agent reads $NIM_API_KEY first,
# then falls back to a local key file (see _nim_key() in scout_agent.py).
export NIM_API_KEY="nvapi-..."
# Optional: send traces to Sentry
export SENTRY_DSN="https://...@o...ingest.sentry.io/..."
.venv/bin/python scout_agent.py <solana-mint> [label]
```

Without `SENTRY_DSN` the agent still runs and writes a full local run log
(`runs/run-<timestamp>-<label>.jsonl`) with per-call latency, tokens and bytes.

## Real numbers (smoke test, Wrapped SOL, 10 Dec 2026)

| Step | Latency | Tokens / size |
| --- | --- | --- |
| Model call #1 (pick tools) | 410.42 s | 426 in / 123 out |
| `token_overview` (DexScreener) | 7.56 s | 1,398 bytes |
| `safety_report` (RugCheck) | 4.95 s | 1,634 bytes |
| Model call #2 (verdict) | 75.99 s | 1,888 in / 464 out |
| **Whole run** | **499.11 s** | **2,901 tokens, $0.00** |

Cost is $0 (NVIDIA NIM free tier). Verdict was correct: SKIP — Wrapped SOL is
just SOL in wrapped form, no edge to find, however safe (RugCheck risk 1/100).

## Files

- `scout_agent.py` — the agent
- `runs/` — local run logs (JSONL, one record per model/tool call + summary)
- `PROGRESS.md` — build log
- `draft-post.md` — DEV submission draft (English)
