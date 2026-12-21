#!/usr/bin/env python3
"""TokenScout — a small ReAct-style Solana token scout agent, traced with Sentry.

What it does: given a Solana token mint, the agent (GLM-5.3-flash via NVIDIA NIM,
free OpenAI-compatible endpoint) decides which tools to call, then gives a verdict:
LOOK / WATCH / SKIP, with reasons.

Tools (all real, free, no keys):
  - token_overview: DexScreener token pairs for the mint
  - safety_report: RugCheck risk report for the mint
  - sol_price:   CoinGecko SOL/USD price

Tracing: sentry_sdk with OpenAIIntegration. Model calls are auto-traced as
gen_ai.chat spans (with token usage); each tool runs inside a
gen_ai.execute_tool span; the whole run is a gen_ai.invoke_agent transaction.
DSN comes from $SENTRY_DSN — if unset, Sentry sends nothing but the agent still
runs and every call is recorded in a local JSONL run log (latency, tokens, bytes)
so the numbers are real either way.

LLM key: read at runtime from ~/workspace/makefun/nvidia-nim-key.txt (never
printed, never copied). Model is free on NVIDIA NIM, so cost is $0.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

import sentry_sdk
from sentry_sdk.integrations.openai import OpenAIIntegration
from openai import APIConnectionError, APITimeoutError, OpenAI

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
NIM_MODEL = "z-ai/glm-5.3-flash"
KEY_FILE = os.path.expanduser("~/workspace/makefun/nvidia-nim-key.txt")
MAX_TOOL_CALLS = 6
RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs")

SYSTEM_PROMPT = """You are TokenScout, a cautious Solana token scout. A user asks whether a \
token is worth spending time on. Use the available tools to gather facts, then give a \
verdict: LOOK (worth a closer look), WATCH (interesting but wait), or SKIP (not worth it).
Rules: always check token_overview and safety_report before deciding. Be concrete: cite \
liquidity, price change, and the top safety risks. Keep the final verdict under 120 words."""

TOOLS = [
    {"type": "function", "function": {
        "name": "token_overview",
        "description": "Get DexScreener trading pairs, price, liquidity, volume and price change for a Solana token mint.",
        "parameters": {"type": "object", "properties": {
            "mint": {"type": "string", "description": "Solana token mint address"}},
            "required": ["mint"]}}},
    {"type": "function", "function": {
        "name": "safety_report",
        "description": "Get the RugCheck safety report for a Solana token mint: risk score, top risks, honeypot/mint/freeze authority flags.",
        "parameters": {"type": "object", "properties": {
            "mint": {"type": "string", "description": "Solana token mint address"}},
            "required": ["mint"]}}},
    {"type": "function", "function": {
        "name": "sol_price",
        "description": "Get the current SOL price in USD from CoinGecko.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]


class RunLog(list):
    """A run log that also streams every record to disk immediately, so a crash
    (e.g. a model-call timeout) does not lose the records collected so far."""

    def __init__(self, fh):
        super().__init__()
        self.fh = fh

    def append(self, record):
        super().append(record)
        if self.fh is not None:
            self.fh.write(json.dumps(record) + "\n")
            self.fh.flush()


def _chat_create(client, run_log, **kwargs):
    """One chat completion with a single retry on timeout/connection errors.

    The free NIM endpoint is slow (observed model calls up to ~410s) and can
    time out; a failed attempt is logged as a model record with an error, then
    retried once. If the retry also fails, the error propagates.
    """
    for attempt in (1, 2):
        t0 = time.time()
        try:
            return client.chat.completions.create(**kwargs)
        except (APITimeoutError, APIConnectionError) as e:
            run_log.append({"kind": "model", "model": NIM_MODEL,
                            "latency_s": round(time.time() - t0, 2),
                            "prompt_tokens": None, "completion_tokens": None,
                            "total_tokens": None,
                            "error": f"{type(e).__name__} attempt {attempt}"})
            if attempt == 2:
                raise
            time.sleep(10)


def _sentry_dsn() -> str | None:
    """DSN from $SENTRY_DSN, else from a local .env next to this file.

    The .env file is git-ignored and never printed; without a DSN the agent
    still runs and only the local JSONL run log is written.
    """
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if dsn:
        return dsn
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("SENTRY_DSN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _nim_key() -> str:
    key = os.environ.get("NIM_API_KEY", "").strip()
    if key:
        return key
    with open(KEY_FILE) as f:
        return f.read().strip()


def _curl_json(url: str, timeout: int = 25):
    """Fetch JSON with curl (DexScreener's big responses truncate under urllib)."""
    t0 = time.time()
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "-H", "Accept: application/json", url],
            capture_output=True, text=True, timeout=timeout + 5)
        dt = time.time() - t0
        if out.returncode != 0:
            return {"_error": f"curl exit {out.returncode}: {out.stderr.strip()[:200]}",
                    "_latency_s": round(dt, 2), "_bytes": 0, "_http": 0}
        return {"_data": json.loads(out.stdout), "_latency_s": round(dt, 2),
                "_bytes": len(out.stdout.encode()), "_http": 200}
    except Exception as e:  # noqa: BLE001 - tool errors are data, not crashes
        return {"_error": f"{type(e).__name__}: {e}", "_latency_s": round(time.time() - t0, 2),
                "_bytes": 0, "_http": 0}


def _coingecko_sol_price():
    t0 = time.time()
    try:
        req = urllib.request.Request(
            "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
            headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode()
        return {"_data": json.loads(body), "_latency_s": round(time.time() - t0, 2),
                "_bytes": len(body.encode()), "_http": 200}
    except Exception as e:  # noqa: BLE001
        return {"_error": f"{type(e).__name__}: {e}", "_latency_s": round(time.time() - t0, 2),
                "_bytes": 0, "_http": 0}


def run_tool(name: str, args: dict, run_log: list):
    """Execute one tool inside a Sentry tool span; return (raw result, summary text).

    Only the SUMMARY is fed back to the model (see summarize_* below) — the raw
    RugCheck report can be megabytes of holder/market noise.
    """
    with sentry_sdk.start_span(
        name=f"execute_tool {name}",
        attributes={"sentry.op": "gen_ai.execute_tool",
                    "gen_ai.tool.name": name,
                    "gen_ai.tool.input": json.dumps(args)[:500]},
    ) as span:
        if name == "token_overview":
            res = _curl_json(f"https://api.dexscreener.com/tokens/v1/solana/{args['mint']}")
        elif name == "safety_report":
            res = _curl_json(f"https://api.rugcheck.xyz/v1/tokens/{args['mint']}/report")
        elif name == "sol_price":
            res = _coingecko_sol_price()
        else:
            res = {"_error": f"unknown tool {name}", "_latency_s": 0, "_bytes": 0, "_http": 0}
        span.set_attribute("gen_ai.tool.output_bytes", res.get("_bytes", 0))
        span.set_attribute("gen_ai.tool.http_status", res.get("_http", 0))
        if "_error" in res:
            span.set_attribute("gen_ai.tool.status", "error")
        summary = summarize_tool_result(name, res)
        span.set_attribute("gen_ai.tool.fed_chars", len(summary))
        run_log.append({"kind": "tool", "name": name, "args": args,
                        "latency_s": res.get("_latency_s"), "bytes": res.get("_bytes"),
                        "fed_chars": len(summary),
                        "http": res.get("_http"), "error": res.get("_error")})
        return res, summary


def summarize_token_overview(data) -> str:
    """Top 3 pairs by liquidity, key fields only. (DexScreener tokens/v1 is small,
    but a token can still have many pairs — cap the noise all the same.)"""
    pairs = data if isinstance(data, list) else []
    rows = []
    for p in sorted(pairs, key=lambda x: (x.get("liquidity") or {}).get("usd", 0), reverse=True)[:3]:
        tx = (p.get("txns") or {}).get("h24") or {}
        rows.append({"dex": p.get("dexId"), "priceUsd": p.get("priceUsd"),
                     "liquidityUsd": (p.get("liquidity") or {}).get("usd"),
                     "volume24h": (p.get("volume") or {}).get("h24"),
                     "change24h": (p.get("priceChange") or {}).get("h24"),
                     "change1h": (p.get("priceChange") or {}).get("h1"),
                     "buys24h": tx.get("buys"), "sells24h": tx.get("sells"),
                     "marketCap": p.get("marketCap"), "fdv": p.get("fdv")})
    return json.dumps({"pairs_total": len(pairs), "top_pairs": rows})


def summarize_safety_report(data: dict) -> str:
    """Only the fields a verdict needs. The raw report is ~2.5 MB for BONK —
    1,286 markets, insider networks, events — none of which the model cites."""
    holders = data.get("topHolders") or []
    return json.dumps({
        "score_normalised": data.get("score_normalised"),
        "score": data.get("score"),
        "rugged": data.get("rugged"),
        "mintAuthority": data.get("mintAuthority"),
        "freezeAuthority": data.get("freezeAuthority"),
        "risks": [{"name": r.get("name"), "level": r.get("level"),
                   "score": r.get("score"), "description": r.get("description")}
                  for r in (data.get("risks") or [])],
        "topHolders": [{"address": h.get("address"), "pct": h.get("pct")}
                       for h in holders[:5]],
        "totalHolders": data.get("totalHolders"),
        "totalMarketLiquidity": data.get("totalMarketLiquidity"),
        "markets_count": len(data.get("markets") or []),
        "insiderNetworks": len(data.get("insiderNetworks") or []),
        "graphInsidersDetected": data.get("graphInsidersDetected"),
        "launchpad": data.get("launchpad"),
    })


def summarize_tool_result(name: str, res: dict) -> str:
    """Turn a raw tool result into the (small) text fed back to the model."""
    if "_error" in res:
        return f"[{name} FAILED: {res['_error']}]"
    if name == "safety_report":
        return summarize_safety_report(res["_data"])
    if name == "token_overview":
        return summarize_token_overview(res["_data"])
    return json.dumps(res["_data"])[:2000]


def run_agent(mint: str, label: str, run_log: list) -> dict:
    client = OpenAI(base_url=NIM_BASE_URL, api_key=_nim_key(), timeout=600)
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Should I spend time on this Solana token? Mint: {mint}"}]
    tool_calls = 0
    with sentry_sdk.start_span(
        name="invoke_agent token-scout",
        attributes={"sentry.op": "gen_ai.invoke_agent",
                    "gen_ai.agent.name": "token-scout",
                    "gen_ai.agent.mint": mint,
                    "gen_ai.agent.label": label},
    ) as txn:
        trace_id = txn.trace_id
        while tool_calls < MAX_TOOL_CALLS:
            t0 = time.time()
            resp = _chat_create(client, run_log,
                                model=NIM_MODEL, messages=messages, tools=TOOLS,
                                tool_choice="auto", temperature=0.2, max_tokens=12000)
            dt = time.time() - t0
            usage = resp.usage
            run_log.append({"kind": "model", "model": NIM_MODEL, "latency_s": round(dt, 2),
                            "prompt_tokens": usage.prompt_tokens if usage else None,
                            "completion_tokens": usage.completion_tokens if usage else None,
                            "total_tokens": usage.total_tokens if usage else None})
            msg = resp.choices[0].message
            if not msg.tool_calls:
                txn.set_attribute("gen_ai.agent.verdict", (msg.content or "")[:200])
                return {"verdict": msg.content, "tool_calls": tool_calls, "run_log": run_log,
                        "trace_id": trace_id}
            messages.append(msg)
            for tc in msg.tool_calls:
                tool_calls += 1
                args = json.loads(tc.function.arguments or "{}")
                res, summary = run_tool(tc.function.name, args, run_log)
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": summary})
        # hit the cap: force a verdict
        t0 = time.time()
        resp = _chat_create(client, run_log,
                            model=NIM_MODEL,
                            messages=messages + [{"role": "user", "content": "You hit the tool-call limit. Give your final verdict now (LOOK/WATCH/SKIP) with reasons, under 120 words."}],
                            temperature=0.2, max_tokens=12000)
        usage = resp.usage
        run_log.append({"kind": "model", "model": NIM_MODEL, "latency_s": round(time.time() - t0, 2),
                        "prompt_tokens": usage.prompt_tokens if usage else None,
                        "completion_tokens": usage.completion_tokens if usage else None,
                        "total_tokens": usage.total_tokens if usage else None})
        return {"verdict": resp.choices[0].message.content, "tool_calls": tool_calls,
                "run_log": run_log, "capped": True, "trace_id": trace_id}


def main():
    if len(sys.argv) < 2:
        print("usage: scout_agent.py <mint> [label]", file=sys.stderr)
        sys.exit(2)
    mint, label = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else sys.argv[1][:8]
    dsn = _sentry_dsn()
    sentry_sdk.init(dsn=dsn, traces_sample_rate=1.0, environment="sentry-challenge",
                    integrations=[OpenAIIntegration()])
    os.makedirs(RUNS_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    log_path = os.path.join(RUNS_DIR, f"run-{ts}-{label}.jsonl")
    log_fh = open(log_path, "w")
    run_log = RunLog(log_fh)
    t0 = time.time()
    try:
        result = run_agent(mint, label, run_log)
    except Exception:
        log_fh.close()  # partial run records are already on disk
        raise
    total = time.time() - t0
    model_tokens = sum(r.get("total_tokens") or 0 for r in run_log if r["kind"] == "model")
    tool_bytes = sum(r.get("bytes") or 0 for r in run_log if r["kind"] == "tool")
    summary = {"label": label, "mint": mint, "duration_s": round(total, 2),
               "model_calls": sum(1 for r in run_log if r["kind"] == "model"),
               "tool_calls": result["tool_calls"], "total_tokens": model_tokens,
               "tool_output_bytes": tool_bytes, "cost_usd": 0.0,
               "cost_note": "NVIDIA NIM GLM-5.3-flash free tier",
               "sentry_dsn_set": bool(dsn),
               "sentry_trace_id": result.get("trace_id"),
               "verdict": result["verdict"]}
    run_log.append({"kind": "summary", **summary})
    log_fh.close()
    if dsn:
        # Make sure the span envelope actually leaves before exit; the trace
        # id above is what to search for in Sentry (AI Agents / Traces).
        sentry_sdk.flush(timeout=20)
    print(json.dumps(summary, indent=2))
    print("\n--- VERDICT ---\n" + (result["verdict"] or ""))


if __name__ == "__main__":
    main()
