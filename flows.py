#!/usr/bin/env python3
"""
Cross-chain bridge flow tracker for Hunter's daily market briefs.

Pulls data from DefiLlama's FREE Bridges API (https://bridges.llama.fi, no key)
and writes:
  data/flows.json  - full structured data
  data/flows.md    - human-readable summary the briefs read

Direction convention (per chain):
  INFLOW  = value arriving on the chain from bridges   (DefiLlama "withdraw" on that chain)
  OUTFLOW = value leaving the chain into bridges       (DefiLlama "deposit" on that chain)
  NET     = INFLOW - OUTFLOW   (positive = capital moving onto the chain)

Only uses the Python standard library, so no pip install is needed.
"""

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://bridges.llama.fi"

# Chains to track: display name -> candidate DefiLlama chain names (first match wins)
TRACKED_CHAINS = {
    "Ethereum": ["Ethereum"],
    "Robinhood Chain": ["Robinhood Chain", "Robinhood"],
    "Base": ["Base"],
    "Arbitrum": ["Arbitrum"],
    "Solana": ["Solana"],
    "Hyperliquid": ["Hyperliquid", "Hyperliquid L1", "HyperEVM", "Hyperliquid EVM"],
}

# Token groups for the per-token breakdown (matched on symbol, case-insensitive)
TOKEN_GROUPS = {
    "ETH": {"ETH", "WETH"},
    "USDC": {"USDC", "USDC.E", "USDBC"},
    "USDG": {"USDG"},
}

# Canonical "route" bridges: matched by the start of the bridge's display name.
# For each, we report flows on every chain the bridge touches, e.g.
# Robinhood Chain Bridge on Ethereum = mainnet <-> Robinhood Chain.
ROUTE_PREFIXES = ["robinhood", "base", "arbitrum", "hyperliquid"]
ROUTE_EXCLUDE = ["nova"]  # e.g. skip "Arbitrum Nova Bridge"

LARGE_TX_MIN_USD = 1_000_000
LARGE_TX_LIMIT = 8

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


# ---------------------------------------------------------------- HTTP helpers
def get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "market-flows/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode())
            time.sleep(0.4)  # be polite to the free API
            return data
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    print(f"WARN: {url} failed: {last_err}", file=sys.stderr)
    return None


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def ts_of(row):
    return int(num(row.get("date")))


# ------------------------------------------------------------- data functions
def resolve_chains(bridges):
    """Map our display names to the chain names DefiLlama actually uses."""
    available = set()
    for b in bridges:
        for c in b.get("chains", []) or []:
            available.add(c)
        if b.get("destinationChain"):
            available.add(b["destinationChain"])
    lower = {c.lower(): c for c in available}
    resolved, missing = {}, []
    for display, candidates in TRACKED_CHAINS.items():
        hit = next((lower[c.lower()] for c in candidates if c.lower() in lower), None)
        if hit is None:  # fuzzy fallback: any available chain that starts with the first candidate
            first = candidates[0].lower()
            hit = next((orig for low, orig in lower.items() if low.startswith(first)), None)
        if hit:
            resolved[display] = hit
        else:
            missing.append(display)
    return resolved, missing


def window_sums(rows, last_day_ts, days):
    start = last_day_ts - (days - 1) * 86400
    sel = [r for r in rows if start <= ts_of(r) <= last_day_ts]
    inflow = sum(num(r.get("withdrawUSD")) for r in sel)
    outflow = sum(num(r.get("depositUSD")) for r in sel)
    return {
        "inflow_usd": inflow,
        "outflow_usd": outflow,
        "net_usd": inflow - outflow,
        "inflow_txs": int(sum(num(r.get("withdrawTxs")) for r in sel)),
        "outflow_txs": int(sum(num(r.get("depositTxs")) for r in sel)),
        "days_covered": len(sel),
    }


def last_complete_day(rows):
    """Latest UTC day strictly before today (today's bucket is still filling)."""
    today0 = int(dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    days = sorted({ts_of(r) for r in rows if ts_of(r) < today0})
    return days[-1] if days else None


def chain_flows(chain, bridge_id=None):
    rows = get(f"/bridgevolume/{urllib.parse.quote(chain)}", {"id": bridge_id}) or []
    if not isinstance(rows, list) or not rows:
        return None
    day = last_complete_day(rows)
    if day is None:
        return None
    prev7 = window_sums(rows, day - 7 * 86400, 7)
    cur7 = window_sums(rows, day, 7)
    return {
        "day": dt.datetime.fromtimestamp(day, dt.timezone.utc).strftime("%Y-%m-%d"),
        "day_ts": day,
        "d1": window_sums(rows, day, 1),
        "d7": cur7,
        "d30": window_sums(rows, day, 30),
        "prev_d7_net_usd": prev7["net_usd"],
    }


def token_breakdown(chain, day_ts):
    stats = get(f"/bridgedaystats/{day_ts}/{urllib.parse.quote(chain)}")
    if not isinstance(stats, dict):
        return None

    def group(tokens):
        out = {g: 0.0 for g in TOKEN_GROUPS}
        other = {}
        for key, t in (tokens or {}).items():
            if not isinstance(t, dict):
                continue
            sym = str(t.get("symbol") or key.split(":")[-1]).upper()
            usd = num(t.get("usdValue"))
            g = next((g for g, syms in TOKEN_GROUPS.items() if sym in syms), None)
            if g:
                out[g] += usd
            else:
                other[sym] = other.get(sym, 0.0) + usd
        top_other = sorted(other.items(), key=lambda kv: kv[1], reverse=True)[:3]
        return out, top_other

    inflow, in_other = group(stats.get("totalTokensWithdrawn"))
    outflow, out_other = group(stats.get("totalTokensDeposited"))
    return {
        "by_token": {
            g: {"inflow_usd": inflow[g], "outflow_usd": outflow[g], "net_usd": inflow[g] - outflow[g]}
            for g in TOKEN_GROUPS
        },
        "top_other_inflows": in_other,
        "top_other_outflows": out_other,
    }


def find_route_bridges(bridges):
    hits = []
    for b in bridges:
        name = (b.get("displayName") or b.get("name") or "").strip()
        low = name.lower()
        if any(low.startswith(p) for p in ROUTE_PREFIXES) and not any(x in low for x in ROUTE_EXCLUDE):
            hits.append(b)
    return hits


def large_txs(bridge_id, day_ts):
    txs = get(f"/transactions/{bridge_id}", {
        "starttimestamp": day_ts, "endtimestamp": day_ts + 86400, "limit": 500,
    })
    if not isinstance(txs, list):
        return []
    out = []
    for t in txs:
        usd = num(t.get("usd_value") or t.get("usdValue"))
        if usd < LARGE_TX_MIN_USD:
            continue
        out.append({
            "usd": usd,
            "chain": t.get("chain"),
            "direction": "leaving chain" if t.get("is_deposit") else "arriving on chain",
            "token": t.get("token"),
            "tx_hash": t.get("tx_hash"),
        })
    return sorted(out, key=lambda x: x["usd"], reverse=True)[:LARGE_TX_LIMIT]


# ------------------------------------------------------------------ formatting
def usd(x):
    sign = "-" if x < 0 else ""
    x = abs(x)
    if x >= 1e9:
        return f"{sign}${x/1e9:.2f}B"
    if x >= 1e6:
        return f"{sign}${x/1e6:.1f}M"
    if x >= 1e3:
        return f"{sign}${x/1e3:.0f}K"
    return f"{sign}${x:.0f}"


def signed(x):
    return ("+" if x > 0 else "") + usd(x)


def to_markdown(result):
    L = [f"# Cross-chain bridge flows",
         f"Generated: {result['generated_utc']} UTC · Source: DefiLlama Bridges API",
         "Convention: Inflow = arriving on the chain, Outflow = leaving the chain, Net = In − Out.",
         ""]
    L += ["## Chains (last complete UTC day, and 7 days)",
          "| Chain | Day | In (1d) | Out (1d) | Net (1d) | In (7d) | Out (7d) | Net (7d) | Net prior 7d |",
          "|---|---|---|---|---|---|---|---|---|"]
    for name, c in result["chains"].items():
        if not c:
            continue
        L.append(f"| {name} | {c['day']} | {usd(c['d1']['inflow_usd'])} | {usd(c['d1']['outflow_usd'])} | "
                 f"{signed(c['d1']['net_usd'])} | {usd(c['d7']['inflow_usd'])} | {usd(c['d7']['outflow_usd'])} | "
                 f"{signed(c['d7']['net_usd'])} | {signed(c['prev_d7_net_usd'])} |")
    L.append("")

    L += ["## By token (last complete UTC day)",
          "| Chain | Token | In | Out | Net |", "|---|---|---|---|---|"]
    for name, c in result["chains"].items():
        tb = c and c.get("tokens")
        if not tb:
            continue
        for g, v in tb["by_token"].items():
            if v["inflow_usd"] or v["outflow_usd"]:
                L.append(f"| {name} | {g} | {usd(v['inflow_usd'])} | {usd(v['outflow_usd'])} | {signed(v['net_usd'])} |")
        others = ", ".join(f"{s} {usd(v)}" for s, v in tb["top_other_inflows"] if v > 0)
        if others:
            L.append(f"| {name} | other top inflows | {others} | | |")
    L.append("")

    L += ["## Routes via canonical bridges (per chain side)",
          "On a bridge's source side (e.g. Ethereum for Robinhood Chain Bridge): Out = sent from that chain into the bridge, In = returned to that chain.",
          "| Bridge | Chain side | Day | In (1d) | Out (1d) | Net (1d) | In (7d) | Out (7d) | Net (7d) |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in result["routes"]:
        for side, c in r["sides"].items():
            if not c:
                continue
            L.append(f"| {r['bridge']} | {side} | {c['day']} | {usd(c['d1']['inflow_usd'])} | {usd(c['d1']['outflow_usd'])} | "
                     f"{signed(c['d1']['net_usd'])} | {usd(c['d7']['inflow_usd'])} | {usd(c['d7']['outflow_usd'])} | {signed(c['d7']['net_usd'])} |")
    L.append("")

    big = [dict(t, bridge=r["bridge"]) for r in result["routes"] for t in r.get("large_txs", [])]
    if big:
        big.sort(key=lambda t: t["usd"], reverse=True)
        L += [f"## Largest transfers (≥ {usd(LARGE_TX_MIN_USD)}, last complete day)",
              "| Bridge | Chain | Direction | Token | USD |", "|---|---|---|---|---|"]
        for t in big[:LARGE_TX_LIMIT]:
            L.append(f"| {t['bridge']} | {t['chain']} | {t['direction']} | {t['token']} | {usd(t['usd'])} |")
        L.append("")

    if result["missing_chains"]:
        L.append(f"_Not tracked by DefiLlama yet: {', '.join(result['missing_chains'])}_")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------ main
def main():
    bridges_resp = get("/bridges", {"includeChains": "true"})
    if not isinstance(bridges_resp, dict) or not bridges_resp.get("bridges"):
        print("ERROR: could not load bridge list", file=sys.stderr)
        sys.exit(1)
    bridges = bridges_resp["bridges"]
    resolved, missing = resolve_chains(bridges)

    chains = {}
    for display, chain in resolved.items():
        c = chain_flows(chain)
        if c:
            c["defillama_name"] = chain
            c["tokens"] = token_breakdown(chain, c["day_ts"])
        chains[display] = c

    routes = []
    for b in find_route_bridges(bridges):
        sides = {}
        for ch in b.get("chains", []) or []:
            sides[ch] = chain_flows(ch, b.get("id"))
        day_ts = next((s["day_ts"] for s in sides.values() if s), None)
        routes.append({
            "bridge": b.get("displayName") or b.get("name"),
            "id": b.get("id"),
            "sides": sides,
            "large_txs": large_txs(b.get("id"), day_ts) if day_ts else [],
        })

    result = {
        "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "chains": chains,
        "routes": routes,
        "missing_chains": missing,
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "flows.json"), "w") as f:
        json.dump(result, f, indent=2)
    with open(os.path.join(OUT_DIR, "flows.md"), "w") as f:
        f.write(to_markdown(result))
    print(to_markdown(result))


if __name__ == "__main__":
    main()
