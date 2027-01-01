#!/usr/bin/env python3
"""
Agent Quota Dashboard — runs 100% locally on your Mac.

Reads (read-only):
  ~/.claude/projects/**/*.jsonl     Claude Code session logs (token usage per message)
  ~/.claude/stats-cache.json        Claude Code aggregate stats (if present)
  ~/.codex/sessions/**/*.jsonl      Codex rollout logs (token_count + rate_limits snapshots)
  plus any sibling profile dirs:    ~/.claude-* / ~/.codex-*  (multi-account setups)

Writes (only inside this app folder):
  data/accounts.json    account registry you edit in the UI
  data/snapshots.json   manual /usage (Claude) and /status (Codex) snapshots you enter

No network calls. No credentials are read: auth.json / .credentials.json are never opened.
Stdlib only — no pip install needed.  Run:  python3 server.py   →  http://127.0.0.1:8765
"""
import json, os, glob, re, sys, csv, io, threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone
from collections import defaultdict

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "data")
STATIC_DIR = os.path.join(APP_DIR, "static")
PORT = int(os.environ.get("AQD_PORT", "8765"))
HOME = os.path.expanduser("~")

# ---------------------------------------------------------------- pricing (USD per 1M tokens, list-price estimates, editable in config)
# PER MODEL VERSION (USD per 1M tokens). Anthropic + OpenAI official pricing
# pages, verified 2026-11-24. Longest-prefix match wins.
# Anthropic tuple: (input, output, cache_write_5m, cache_write_1h, cache_read)
ANTHROPIC_PRICING = [
    ("claude-fable-5.2",  (8.0, 40.0, 10.0, 16.0, 0.80)),
    ("claude-fable-5",    (10.0, 50.0, 12.5, 20.0, 1.00)),
    ("claude-mythos-5.2", (8.0, 40.0, 10.0, 16.0, 0.80)),
    ("claude-opus-5.5",   (4.0, 20.0, 5.0, 8.0, 0.40)),
    ("claude-opus-5",     (5.0, 25.0, 6.25, 10.0, 0.50)),
    ("claude-opus-4.8",   (5.0, 25.0, 6.25, 10.0, 0.50)),
    ("claude-opus-4.7",   (5.0, 25.0, 6.25, 10.0, 0.50)),
    ("claude-opus-4.6",   (5.0, 25.0, 6.25, 10.0, 0.50)),
    ("claude-opus-4.5",   (5.0, 25.0, 6.25, 10.0, 0.50)),
    ("claude-opus-4.1",   (15.0, 75.0, 18.75, 30.0, 1.50)),
    ("claude-opus-4",     (15.0, 75.0, 18.75, 30.0, 1.50)),
    ("claude-sonnet-5.5", (2.0, 10.0, 2.50, 4.0, 0.20)),
    ("claude-sonnet-5",   (2.0, 10.0, 2.50, 4.0, 0.20)),
    ("claude-sonnet-4.6", (3.0, 15.0, 3.75, 6.0, 0.30)),
    ("claude-sonnet-4.5", (3.0, 15.0, 3.75, 6.0, 0.30)),
    ("claude-sonnet-4",   (3.0, 15.0, 3.75, 6.0, 0.30)),
    ("claude-haiku-5.5",  (0.10, 0.50, 0.125, 0.20, 0.01)),
    ("claude-haiku-4.5",  (1.0, 5.0, 1.25, 2.0, 0.10)),
    ("claude-haiku-4",    (1.0, 5.0, 1.25, 2.0, 0.10)),
]
# OpenAI tuple: (input, output, cached_input) — input_tokens already include cached
OPENAI_PRICING = [
    ("gpt-6.2-astra", (8.0, 40.0, 0.40)),
    ("gpt-6.2-sol",   (2.0, 10.0, 0.10)),
    ("gpt-6.1-sol",   (2.0, 10.0, 0.10)),
    ("gpt-6.1-terra", (1.0, 5.0, 0.05)),
    ("gpt-6-astra",   (10.0, 50.0, 1.00)),
    ("gpt-6-sol",     (2.0, 10.0, 0.20)),
    ("gpt-6-luna",    (0.10, 0.50, 0.01)),
    ("gpt-6",         (5.0, 30.0, 0.50)),
    ("gpt-5",         (1.25, 10.0, 0.125)),
    ("codex",         (1.25, 10.0, 0.125)),
    ("gpt",           (5.0, 30.0, 0.50)),
]

def _lookup(table, model):
    # log model ids use dashes (claude-opus-4-5), price tables use dots (4.5)
    m = re.sub(r"-(\d+)-(\d+)", r"-\1.\2", (model or "").lower())
    best = None
    for prefix, p in table:
        if m.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, p)
    return best[1] if best else None

def cost_claude(model, inp, out, cw5, cw1, cw_total, cr):
    pi, po, pcw5, pcw1, pcr = _lookup(ANTHROPIC_PRICING, model) or (3.0, 15.0, 3.75, 6.0, 0.30)
    cw_cost = (cw5 * pcw5 + cw1 * pcw1) if (cw5 or cw1) else cw_total * pcw5
    return (inp * pi + out * po + cw_cost + cr * pcr) / 1_000_000.0

def cost_codex(model, inp_incl_cached, out, cached):
    pi, po, pcached = _lookup(OPENAI_PRICING, model) or (5.0, 30.0, 0.50)
    uncached = max(inp_incl_cached - cached, 0)
    return (uncached * pi + cached * pcached + out * po) / 1_000_000.0

# (prefix, (input $/M, output $/M, cached input $/M)) — Google list prices
GOOGLE_PRICING = [
    ("gemini-3-pro",        (2.0, 12.0, 0.20)),
    ("gemini-3.5-flash",    (1.50, 7.50, 0.15)),
    ("gemini-3-flash",      (1.50, 7.50, 0.15)),
    ("gemini-2.5-pro",      (1.25, 10.0, 0.125)),
    ("gemini-2.5-flash",    (0.30, 2.50, 0.03)),
    ("gemini-2.0-flash",    (0.10, 0.40, 0.01)),
    ("gemini",              (1.25, 10.0, 0.125)),
]

def cost_gemini(model, inp_incl_cached, out, cached):
    pi, po, pcached = _lookup(GOOGLE_PRICING, model) or (1.25, 10.0, 0.125)
    uncached = max(inp_incl_cached - cached, 0)
    return (uncached * pi + cached * pcached + out * po) / 1_000_000.0

def parse_gemini_file(path, home_label, project_label):
    """Legacy Gemini CLI chat file: one JSON doc; 'gemini' messages carry tokens.
    These logs are the API-key/enterprise Gemini CLI track only — AI Pro
    personal coding moved to Antigravity (agy) on 2026-06-18."""
    events = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            doc = json.load(f)
    except Exception:
        return events, {}
    sid = doc.get("sessionId") or os.path.basename(path)
    for msg in doc.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("type") != "gemini":
            continue
        tk = msg.get("tokens") or {}
        if not tk:
            continue
        try:
            ts = datetime.fromisoformat((msg.get("timestamp") or "").replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        inp = tk.get("input") or 0
        out = (tk.get("output") or 0) + (tk.get("thoughts") or 0)
        cached = tk.get("cached") or 0
        model = msg.get("model") or "gemini"
        events.append({
            "ts": ts, "provider": "gemini", "account": home_label,
            "project": project_label, "session": sid, "model": model,
            "input": inp, "output": out,
            "cache_write": 0, "cache_read": cached,
            "total": inp + out, "cost": cost_gemini(model, inp, out, cached),
        })
    return events, {}

# ---------------------------------------------------------------- discovery of profile homes
def discover_homes(kind):
    """kind = 'claude' or 'codex'. Returns list of profile dirs."""
    env = os.environ.get("AQD_%s_HOMES" % kind.upper())
    if env:
        return [p for p in env.split(":") if p]
    homes = []
    base = os.path.join(HOME, "." + kind)
    marker = {"claude": "projects", "codex": "sessions", "gemini": "tmp"}[kind]
    if os.path.isdir(os.path.join(base, marker)):
        homes.append(base)
    for p in sorted(glob.glob(os.path.join(HOME, "." + kind + "-*"))):
        if os.path.isdir(os.path.join(p, marker)):
            homes.append(p)
    # common multi-auth locations for codex
    if kind == "codex":
        for pat in (os.path.join(HOME, ".config", "codex-*"),
                    os.path.join(HOME, "codex-accounts", "*")):
            for p in sorted(glob.glob(pat)):
                if os.path.isdir(os.path.join(p, "sessions")) and p not in homes:
                    homes.append(p)
    return homes

# ---------------------------------------------------------------- parsing (with per-file cache)
_cache = {}   # path -> (mtime, size, events, extra)
_lock = threading.Lock()

def _cached(path, parser):
    try:
        st = os.stat(path)
    except OSError:
        return [], {}
    key = path
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2], hit[3]
    events, extra = parser(path)
    with _lock:
        _cache[key] = (st.st_mtime, st.st_size, events, extra)
    return events, extra

def parse_claude_file(path, home_label, project_label):
    events, seen = [], set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                msg = rec.get("message") or {}
                usage = msg.get("usage") or rec.get("usage")
                if not usage:
                    continue
                mid = msg.get("id") or rec.get("requestId")
                if mid:
                    if mid in seen:
                        continue
                    seen.add(mid)
                ts = parse_ts(rec.get("timestamp"))
                if not ts:
                    continue
                inp = usage.get("input_tokens", 0) or 0
                out = usage.get("output_tokens", 0) or 0
                cw = usage.get("cache_creation_input_tokens", 0) or 0
                cc = usage.get("cache_creation") or {}
                cw5 = cc.get("ephemeral_5m_input_tokens", 0) or 0
                cw1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
                cr = usage.get("cache_read_input_tokens", 0) or 0
                model = msg.get("model") or rec.get("model") or "claude"
                cwd = rec.get("cwd") or ""
                project = os.path.basename(cwd.rstrip("/")) if cwd else project_label
                events.append({
                    "ts": ts, "provider": "claude", "account": home_label,
                    "project": project or project_label, "session": rec.get("sessionId") or os.path.basename(path)[:-6],
                    "model": model, "input": inp, "output": out,
                    "cache_write": cw, "cache_read": cr,
                    "total": inp + out + cw + cr,
                    "cost": cost_claude(model, inp, out, cw5, cw1, cw, cr),
                })
    except OSError:
        pass
    return events, {}

def parse_codex_file(path, home_label):
    events, extra = [], {"rate_limits": None, "plan_type": None, "session_meta": None}
    last_total = None
    current_model = None   # model lives in turn_context records, not in token_count
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"token_count"' not in line and '"session_meta"' not in line and '"rate_limits"' not in line and '"turn_context"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = parse_ts(rec.get("timestamp"))
                payload = rec.get("payload") or {}
                rtype = rec.get("type")
                if rtype == "turn_context" or payload.get("type") == "turn_context":
                    if payload.get("model"):
                        current_model = payload["model"]
                    continue
                if rtype == "session_meta" or payload.get("type") == "session_meta":
                    meta = payload if payload.get("id") or payload.get("cwd") else rec
                    extra["session_meta"] = {
                        "id": meta.get("id"), "cwd": meta.get("cwd"),
                        "cli_version": meta.get("cli_version"),
                    }
                    if meta.get("model"):
                        current_model = meta["model"]
                    continue
                if payload.get("type") == "token_count" or rtype == "token_count" or "rate_limits" in payload:
                    info = payload.get("info") or {}
                    rl = payload.get("rate_limits") or info.get("rate_limits")
                    if rl:
                        extra["rate_limits"] = {"ts": ts.isoformat() if ts else None, "data": rl}
                        if rl.get("plan_type"):
                            extra["plan_type"] = rl["plan_type"]
                    usage = None
                    if info.get("last_token_usage"):
                        usage = info["last_token_usage"]
                    elif info.get("total_token_usage") and last_total is not None:
                        tt = info["total_token_usage"]
                        usage = {k: max(0, (tt.get(k, 0) or 0) - (last_total.get(k, 0) or 0))
                                 for k in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")}
                    if info.get("total_token_usage"):
                        last_total = info["total_token_usage"]
                    if usage and ts:
                        inp = usage.get("input_tokens", 0) or 0
                        out = usage.get("output_tokens", 0) or 0
                        cached = usage.get("cached_input_tokens", 0) or 0
                        model = info.get("model") or payload.get("model") or current_model or "gpt-codex"
                        meta = extra["session_meta"] or {}
                        # The rate_limits snapshot attached to THIS event belongs to the
                        # account that served this request. With multi-auth proxy rotation
                        # several ChatGPT accounts share one ~/.codex, so we fingerprint
                        # the serving account by its weekly reset instant (mod 7 days):
                        # each account's weekly reset weekday+time is fixed.
                        rl_snap = None
                        if rl:
                            prim, sec = rl.get("primary") or {}, rl.get("secondary") or {}
                            s_reset = sec.get("resets_at")
                            # resets_at jitters by seconds (and occasionally minutes)
                            # between snapshots of the SAME account, so the fingerprint
                            # buckets it to the nearest hour of the week.
                            bucket = None
                            if s_reset:
                                bucket = int(round(float(s_reset) / 3600.0) * 3600) % 604800
                            rl_snap = {
                                "p_pct": prim.get("used_percent"), "p_reset": prim.get("resets_at"),
                                "s_pct": sec.get("used_percent"), "s_reset": s_reset,
                                "plan": rl.get("plan_type"),
                                "cluster": ("wk:%d" % bucket) if bucket is not None else None,
                            }
                        events.append({
                            "ts": ts, "provider": "codex", "account": home_label,
                            "project": os.path.basename((meta.get("cwd") or "").rstrip("/")) or "codex",
                            "session": meta.get("id") or os.path.basename(path),
                            "model": model, "input": inp, "output": out,
                            "cache_write": 0, "cache_read": cached,
                            "total": inp + out,
                            "cost": cost_codex(model, inp, out, cached),
                            "rl": rl_snap,
                        })
    except OSError:
        pass
    return events, extra

def parse_ts(s):
    if not s:
        return None
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(s, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None

def home_label(path, kind, idx):
    base = os.path.basename(path.rstrip("/"))
    return base.lstrip(".") if base != "." + kind else kind + ("-%d" % (idx + 1) if idx else "")

def collect():
    """Scan all profile homes; return events, codex_rate_limits, homes info."""
    all_events, rate_limits, homes_info = [], {}, []
    for kind in ("claude", "codex", "gemini"):
        homes = discover_homes(kind)
        for idx, home in enumerate(homes):
            label = home_label(home, kind, idx)
            homes_info.append({"provider": kind, "label": label, "path": home})
            if kind == "gemini":
                for proj_dir in sorted(glob.glob(os.path.join(home, "tmp", "*"))):
                    if not os.path.isdir(proj_dir):
                        continue
                    project = "gemini-cli-legacy " + os.path.basename(proj_dir)[:6]
                    for fp in glob.glob(os.path.join(proj_dir, "chats", "*.json")):
                        ev, _ = _cached(fp, lambda p, h=label, pr=project: parse_gemini_file(p, h, pr))
                        all_events.extend(ev)
            elif kind == "claude":
                for proj_dir in sorted(glob.glob(os.path.join(home, "projects", "*"))):
                    if not os.path.isdir(proj_dir):
                        continue
                    project = decode_project(proj_dir)
                    for fp in glob.glob(os.path.join(proj_dir, "*.jsonl")):
                        ev, _ = _cached(fp, lambda p, h=label, pr=project: parse_claude_file(p, h, pr))
                        all_events.extend(ev)
            else:
                latest_rl = None
                for fp in glob.glob(os.path.join(home, "sessions", "**", "*.jsonl"), recursive=True):
                    ev, extra = _cached(fp, lambda p, h=label: parse_codex_file(p, h))
                    all_events.extend(ev)
                    rl = extra.get("rate_limits")
                    if rl and (latest_rl is None or (rl.get("ts") or "") > (latest_rl.get("ts") or "")):
                        latest_rl = rl
                        if extra.get("plan_type"):
                            latest_rl = dict(latest_rl, plan_type=extra["plan_type"])
                if latest_rl:
                    rate_limits[label] = latest_rl
    all_events.sort(key=lambda e: e["ts"])
    return all_events, rate_limits, homes_info

def decode_project(proj_dir):
    name = os.path.basename(proj_dir)
    # claude encodes /Users/x/Documents/growth_mind as -Users-x-Documents-growth-mind
    parts = [p for p in name.split("-") if p]
    for root in ("Documents", "Projects", "Downloads", "Desktop"):
        if root in parts:
            rest = parts[parts.index(root) + 1:]
            if rest:
                return "-".join(rest)
    return parts[-1] if parts else name

# ---------------------------------------------------------------- 5-hour blocks (Claude-style session blocks)
def five_hour_blocks(events):
    blocks = []
    cur = None
    for e in events:
        if cur is None or e["ts"] >= cur["end"]:
            if cur:
                blocks.append(cur)
            start = e["ts"].replace(minute=0, second=0, microsecond=0) if False else e["ts"]
            cur = {"start": start, "end": start + timedelta(hours=5),
                   "provider": e["provider"], "account": e["account"],
                   "tokens": 0, "cost": 0.0, "messages": 0}
        if e["provider"] != cur["provider"] or e["account"] != cur["account"]:
            # separate block per account: flush handled by caller grouping; here keep per-event check simple
            pass
        cur["tokens"] += e["total"]; cur["cost"] += e["cost"]; cur["messages"] += 1
    if cur:
        blocks.append(cur)
    return blocks

def blocks_by_account(events):
    grouped = defaultdict(list)
    for e in events:
        grouped[(e["provider"], e["account"])].append(e)
    out = []
    for (prov, acct), evs in grouped.items():
        for b in five_hour_blocks(evs):
            b["provider"], b["account"] = prov, acct
            out.append(b)
    out.sort(key=lambda b: b["start"], reverse=True)
    return out

# ---------------------------------------------------------------- persistent user data
def load_json(name, default):
    p = os.path.join(DATA_DIR, name)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(name, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    p = os.path.join(DATA_DIR, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)

DEFAULT_ACCOUNTS = [
    {"id": "claude-main", "provider": "claude", "label": "claude", "name": "Claude Pro",
     "plan": "Pro", "monthly_usd": 20, "profile_dir": "~/.claude",
     "weekly_reset": "", "note": "Claude Code + claude.ai share one quota pool; official % via /usage or the statusLine capture (see README)"},
    {"id": "codex-1", "provider": "codex", "label": "codex", "name": "Codex Plus",
     "plan": "Plus", "monthly_usd": 20, "profile_dir": "~/.codex",
     "weekly_reset": "", "note": "Official % is read automatically from rate_limits snapshots in the rollout logs"},
    {"id": "codex-2", "provider": "codex", "label": "codex-2", "name": "Codex Plus (2nd account)",
     "plan": "Plus", "monthly_usd": 20, "profile_dir": "",
     "weekly_reset": "", "note": "For multi-account setups that share one ~/.codex (e.g. proxy rotation): usage is split per account by the weekly-reset fingerprint, not by directory"},
    {"id": "google-ai-pro", "provider": "gemini", "label": "gemini", "name": "Google AI Pro",
     "plan": "AI Pro", "monthly_usd": 19.99, "profile_dir": "~/.gemini",
     "weekly_reset": "", "note": "Coding on AI Pro is Antigravity (agy CLI + IDE) since 2026-06-18; Gemini CLI no longer serves AI Pro/Ultra personal logins. Antigravity quota is compute-based (refreshes every 5h up to a weekly limit) and is not written to local logs — entitlement only, not measurable locally"},
]

def get_accounts(homes_info):
    saved = load_json("accounts.json", None)
    accounts = saved if isinstance(saved, list) and saved else [dict(a) for a in DEFAULT_ACCOUNTS]
    known_labels = {a.get("label") for a in accounts}
    for h in homes_info:
        if h["label"] not in known_labels:
            accounts.append({"id": h["label"], "provider": h["provider"], "label": h["label"],
                             "name": h["label"], "plan": "", "monthly_usd": 0,
                             "profile_dir": h["path"], "weekly_reset": "", "note": "自动发现的 profile"})
    return accounts

# ---------------------------------------------------------------- summary assembly
def summarize(days=30):
    events, rate_limits, homes_info = collect()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)) if days else None

    def in_range(e):
        return cutoff is None or e["ts"] >= cutoff
    accounts = get_accounts(homes_info)
    snaps = load_json("snapshots.json", [])
    latest_snap = {}
    for s in sorted(snaps, key=lambda x: x.get("ts", "")):
        latest_snap[s.get("account_label") or s.get("account")] = s

    def agg(evs):
        return {"tokens": sum(e["total"] for e in evs),
                "input": sum(e["input"] for e in evs),
                "output": sum(e["output"] for e in evs),
                "cache_read": sum(e["cache_read"] for e in evs),
                "cache_write": sum(e["cache_write"] for e in evs),
                "cost": round(sum(e["cost"] for e in evs), 2),
                "messages": len(evs)}

    windows = {}
    for name, delta in (("5h", timedelta(hours=5)), ("24h", timedelta(hours=24)),
                        ("7d", timedelta(days=7)), ("30d", timedelta(days=30))):
        windows[name] = agg([e for e in events if e["ts"] >= now - delta])
    windows["all"] = agg(events)
    windows["range"] = agg([e for e in events if in_range(e)])

    # daily series over the selected range (all = back to the earliest event)
    if days:
        span = days
    elif events:
        span = min(730, (now - min(e["ts"] for e in events)).days + 1)
    else:
        span = 30
    daily = defaultdict(lambda: {"claude": 0, "codex": 0, "gemini": 0, "cost": 0.0})
    for e in events:
        if e["ts"] >= now - timedelta(days=span):
            d = e["ts"].astimezone().strftime("%Y-%m-%d")
            daily[d][e["provider"]] += e["total"]
            daily[d]["cost"] += e["cost"]
    daily_series = [{"date": (now - timedelta(days=i)).astimezone().strftime("%Y-%m-%d"),
                     **daily.get((now - timedelta(days=i)).astimezone().strftime("%Y-%m-%d"),
                                  {"claude": 0, "codex": 0, "gemini": 0, "cost": 0.0})}
                    for i in range(span - 1, -1, -1)]
    for d in daily_series:
        d["cost"] = round(d["cost"], 2)

    by_project = defaultdict(lambda: {"tokens": 0, "cost": 0.0, "messages": 0, "provider": ""})
    for e in events:
        if in_range(e):
            k = (e["provider"], e["project"])
            by_project[k]["tokens"] += e["total"]; by_project[k]["cost"] += e["cost"]
            by_project[k]["messages"] += 1; by_project[k]["provider"] = e["provider"]
    by_project_list = [{"provider": k[0], "project": k[1], **v, "cost": round(v["cost"], 2)}
                       for k, v in sorted(by_project.items(), key=lambda kv: -kv[1]["tokens"])]

    by_model = defaultdict(lambda: {"tokens": 0, "cost": 0.0, "messages": 0})
    for e in events:
        if in_range(e):
            by_model[e["model"]]["tokens"] += e["total"]
            by_model[e["model"]]["cost"] += e["cost"]; by_model[e["model"]]["messages"] += 1
    by_model_list = [{"model": k, **v, "cost": round(v["cost"], 2)}
                     for k, v in sorted(by_model.items(), key=lambda kv: -kv[1]["tokens"])]

    blocks = blocks_by_account(events)
    blocks_out = [{"start": b["start"].isoformat(), "end": b["end"].isoformat(),
                   "provider": b["provider"], "account": b["account"],
                   "tokens": b["tokens"], "cost": round(b["cost"], 2), "messages": b["messages"],
                   "active": b["start"] <= now < b["end"]}
                  for b in blocks[:60]]

    # sessions audit table
    sess = {}
    for e in events:
        k = (e["provider"], e["account"], e["session"])
        s = sess.setdefault(k, {"provider": e["provider"], "account": e["account"],
                                "session": e["session"], "project": e["project"],
                                "start": e["ts"], "end": e["ts"], "tokens": 0,
                                "cost": 0.0, "messages": 0, "models": set()})
        s["start"] = min(s["start"], e["ts"]); s["end"] = max(s["end"], e["ts"])
        s["tokens"] += e["total"]; s["cost"] += e["cost"]; s["messages"] += 1
        s["models"].add(e["model"])
    sessions_out = [{"provider": s["provider"], "account": s["account"], "session": s["session"],
                     "project": s["project"], "start": s["start"].isoformat(),
                     "end": s["end"].isoformat(), "tokens": s["tokens"],
                     "cost": round(s["cost"], 2), "messages": s["messages"],
                     "models": sorted(s["models"])}
                    for s in sorted(sess.values(), key=lambda x: x["end"], reverse=True)[:300]]

    # ---- codex account clusters (multi-auth: several accounts share one home) ----
    clusters_by_home = defaultdict(list)
    raw_clusters = {}
    for e in events:
        if e["provider"] != "codex":
            continue
        rl = e.get("rl")
        if not rl or not rl.get("cluster"):
            continue
        key = (e["account"], rl["cluster"])
        c = raw_clusters.setdefault(key, {"home": e["account"], "cluster": rl["cluster"],
                                          "events": [], "latest": None, "latest_ts": None})
        c["events"].append(e)
        if c["latest_ts"] is None or e["ts"] >= c["latest_ts"]:
            c["latest_ts"] = e["ts"]; c["latest"] = rl
    for (home_label_, _), c in raw_clusters.items():
        evs = c["events"]
        clusters_by_home[home_label_].append({
            "cluster": c["cluster"],
            "latest": c["latest"], "latest_ts": c["latest_ts"].isoformat() if c["latest_ts"] else None,
            "last_activity": evs[-1]["ts"].isoformat() if evs else None,
            "usage_7d": agg([e for e in evs if e["ts"] >= now - timedelta(days=7)]),
            "usage_range": agg([e for e in evs if in_range(e)]),
            "sessions": len({e["session"] for e in evs}),
        })
    cluster_labels = load_json("cluster_labels.json", {})
    history_by_home = {}
    for home_label_ in clusters_by_home:
        # A weekly window re-anchors after an idle gap, so the SAME account
        # appears under a new fingerprint in a later epoch. Epochs whose
        # window already expired and that saw no activity in 7 days are
        # history, not extra accounts.
        def is_current(c):
            s_reset = (c["latest"] or {}).get("s_reset")
            if s_reset and int(s_reset) > now.timestamp():
                return True
            la = c["last_activity"]
            return bool(la) and datetime.fromisoformat(la) >= now - timedelta(days=7)
        cur = [c for c in clusters_by_home[home_label_] if is_current(c)]
        old = [c for c in clusters_by_home[home_label_] if not is_current(c)]
        cur.sort(key=lambda c: c["last_activity"] or "", reverse=True)
        for i, c in enumerate(cur):
            c["alias"] = chr(ord("A") + i)
            c["label"] = cluster_labels.get("%s|%s" % (home_label_, c["cluster"]), "")
            s_reset = (c["latest"] or {}).get("s_reset")
            if s_reset:
                lt = datetime.fromtimestamp(int(s_reset)).astimezone()
                c["weekly_reset_parts"] = {"weekday": lt.weekday(), "hh": lt.hour, "mm": lt.minute}
        clusters_by_home[home_label_] = cur
        if old:
            tot = {"tokens": 0, "cost": 0.0, "messages": 0}
            for c in old:
                tot["tokens"] += c["usage_range"]["tokens"]
                tot["cost"] += c["usage_range"]["cost"]
                tot["messages"] += c["usage_range"]["messages"]
            tot["cost"] = round(tot["cost"], 2)
            history_by_home[home_label_] = {
                "epochs": len(old), "usage_range": tot,
                "last_activity": max((c["last_activity"] or "") for c in old) or None}

    # per-data-source cards (one per discovered home; registry-only accounts
    # no longer render as empty cards)
    registry_by_label = {a.get("label"): a for a in accounts}
    cards = []
    for h in homes_info:
        label = h["label"]
        reg = registry_by_label.get(label) or {}
        evs = [e for e in events if e["account"] == label]
        cur_block = next((b for b in blocks_out if b["account"] == label and b["active"]), None)
        card = {"id": reg.get("id") or label, "provider": h["provider"], "label": label,
                "name": reg.get("name") or label, "plan": reg.get("plan") or "",
                "profile_dir": h["path"], "note": reg.get("note") or "",
                "monthly_usd": reg.get("monthly_usd") or 0}
        if h["provider"] == "codex" and sum(1 for a in accounts if a.get("provider") == "codex") > 1:
            card["name"] = "Codex (Multi-Auth, 2 accounts)"
            card["plan"] = "Plus × 2"
        if h["provider"] == "codex":
            # all codex registry entries (both ChatGPT accounts) ride on the
            # discovered homes via multi-auth; show their combined fee here
            card["monthly_usd"] = sum((a.get("monthly_usd") or 0) for a in accounts
                                       if a.get("provider") == "codex")
            card["clusters"] = clusters_by_home.get(label, [])
            card["clusters_history"] = history_by_home.get(label)
        card["usage_5h"] = agg([e for e in evs if e["ts"] >= now - timedelta(hours=5)])
        card["usage_7d"] = agg([e for e in evs if e["ts"] >= now - timedelta(days=7)])
        card["usage_range"] = agg([e for e in evs if in_range(e)])
        # per-model split — quota burn is model-weighted, so this is the lens
        # that explains why a window fills faster or slower
        def model_split(sub):
            mm = defaultdict(lambda: {"tokens": 0, "output": 0, "cache_read": 0, "cost": 0.0, "messages": 0})
            for e in sub:
                m = mm[e["model"]]
                m["tokens"] += e["total"]; m["output"] += e["output"]
                m["cache_read"] += e["cache_read"]; m["cost"] += e["cost"]; m["messages"] += 1
            tot = sum(v["tokens"] for v in mm.values()) or 1
            return [{"model": k, **v, "cost": round(v["cost"], 2),
                     "share_pct": round(v["tokens"] / tot * 100, 1)}
                    for k, v in sorted(mm.items(), key=lambda kv: -kv[1]["tokens"])
                    if v["tokens"] > 0]
        card["by_model_5h"] = model_split([e for e in evs if e["ts"] >= now - timedelta(hours=5)])
        card["by_model_range"] = model_split([e for e in evs if in_range(e)])
        # per-day tokens for the last 7 days — the weekly window's graph when
        # no official % exists (Claude)
        d7 = {}
        for i in range(6, -1, -1):
            day = (now - timedelta(days=i)).astimezone().strftime("%Y-%m-%d")
            d7[day] = 0
        for e in evs:
            if e["ts"] >= now - timedelta(days=7):
                k = e["ts"].astimezone().strftime("%Y-%m-%d")
                if k in d7:
                    d7[k] += e["total"]
        card["daily_7d"] = [{"date": k, "tokens": v} for k, v in d7.items()]
        card["current_block"] = cur_block
        card["last_activity"] = evs[-1]["ts"].isoformat() if evs else None
        card["codex_rate_limits"] = rate_limits.get(label)
        card["latest_snapshot"] = latest_snap.get(label) or latest_snap.get(reg.get("name"))
        # Live official Claude limits, captured by the statusLine hook
        # (statusline.sh saves the rate_limits payload Claude Code hands it).
        card["claude_rate_limits"] = None
        if h["provider"] == "claude":
            raw = load_json("claude_rate_limits.json", None)
            if isinstance(raw, dict) and raw.get("five_hour") or isinstance(raw, dict) and raw.get("seven_day"):
                def _w(w):
                    if not isinstance(w, dict):
                        return None
                    ra = w.get("resets_at")
                    return {"used_percentage": w.get("used_percentage"),
                            "resets_at": datetime.fromtimestamp(ra, tz=timezone.utc).isoformat()
                            if isinstance(ra, (int, float)) else ra}
                card["claude_rate_limits"] = {"ts": raw.get("ts"),
                                              "five_hour": _w(raw.get("five_hour")),
                                              "seven_day": _w(raw.get("seven_day"))}
        # Google AI Pro coding = Antigravity (agy CLI + IDE) since 2026-06-18.
        # Gemini CLI stopped serving AI Pro/Ultra/free personal logins on that
        # date; it remains only for Code Assist Standard/Enterprise licences
        # and paid API keys. Antigravity quota is compute-based (refreshes
        # every 5h up to a weekly limit) — Google publishes no daily request
        # cap and Antigravity writes no usable usage log locally, so this
        # card is entitlement-only. Any ~/.gemini/tmp logs are LEGACY Gemini
        # CLI sessions (API-key/enterprise track), not AI Pro agy usage.
        card["gemini_quota"] = None
        card["antigravity"] = None
        if h["provider"] == "gemini":
            today_local = now.astimezone().date()
            legacy = {
                "legacy_gemini_cli_requests_today": sum(1 for e in evs if e["ts"].astimezone().date() == today_local),
                "legacy_gemini_cli_sessions_total": len({e["session"] for e in evs}),
            }
            card["antigravity"] = {
                "tool": "Antigravity (agy CLI + IDE)",
                "serves_ai_pro": True,
                "gemini_cli_serves_ai_pro": False,
                "gemini_cli_cutoff": "2026-06-18",
                "quota_model": "compute-based",
                "refresh": "every 5 hours",
                "weekly_limit": True,
                "daily_cap": None,
                "measurable_locally": False,
                **legacy,
            }
            # Back-compat alias: same object, no daily_cap semantics.
            card["gemini_quota"] = card["antigravity"]
        # Claude's weekly reset is a fixed weekday+time per account. Sources,
        # in order: a /usage snapshot's reset date (projected forward), or a
        # weekday+time the user set once on the card (data/weekly_resets.json).
        card["next_weekly_reset"] = None
        crl = card.get("claude_rate_limits") or {}
        if (crl.get("seven_day") or {}).get("resets_at"):
            card["next_weekly_reset"] = crl["seven_day"]["resets_at"]
        sn = card["latest_snapshot"]
        if not card["next_weekly_reset"] and sn and sn.get("weekly_reset"):
            try:
                wr = datetime.fromisoformat(sn["weekly_reset"].replace("Z", "+00:00"))
                while wr <= now:
                    wr += timedelta(days=7)
                card["next_weekly_reset"] = wr.isoformat()
            except Exception:
                pass
        wr_setting = load_json("weekly_resets.json", {}).get(label)
        card["weekly_reset_setting"] = wr_setting
        if not card["next_weekly_reset"] and wr_setting and not (crl.get("seven_day") or {}).get("resets_at"):
            try:
                lt_now = now.astimezone()
                cand = lt_now.replace(hour=int(wr_setting["hh"]), minute=int(wr_setting["mm"]),
                                      second=0, microsecond=0)
                cand += timedelta(days=(int(wr_setting["weekday"]) - cand.weekday()) % 7)
                if cand <= lt_now:
                    cand += timedelta(days=7)
                card["next_weekly_reset"] = cand.isoformat()
            except Exception:
                pass
        cards.append(card)
    # Muse (this assistant): no local logs exist — Muse itself reports a
    # usage brief (% of weekly allowance + reset) which is dropped into
    # data/muse_usage.json; render it as a card when present.
    mu = load_json("muse_usage.json", None)
    if isinstance(mu, dict) and mu.get("used_pct") is not None:
        zero = agg([])
        cards.append({
            "provider": "muse", "label": "muse", "name": "Muse",
            "plan": mu.get("plan") or "", "monthly_usd": mu.get("monthly_usd") or 0,
            "profile_dir": "Meta Muse (cloud)",
            "usage_5h": zero, "usage_7d": zero, "usage_range": zero,
            "by_model_5h": [], "by_model_range": [], "daily_7d": [],
            "current_block": None, "last_activity": mu.get("ts"),
            "codex_rate_limits": None, "latest_snapshot": None,
            "claude_rate_limits": None, "gemini_quota": None, "antigravity": None,
            "clusters": [], "clusters_history": None,
            "next_weekly_reset": mu.get("weekly_reset"),
            "muse_usage": {"used_pct": mu.get("used_pct"),
                           "weekly_reset": mu.get("weekly_reset"),
                           "has_subscription": bool(mu.get("has_subscription")),
                           "ts": mu.get("ts"), "note": mu.get("note")},
        })
    registry_only = [a for a in accounts
                     if a.get("label") and a.get("label") not in {h["label"] for h in homes_info}]

    return {"now": now.isoformat(), "homes": homes_info, "windows": windows,
            "daily_series": daily_series, "by_project": by_project_list,
            "by_model": by_model_list, "blocks": blocks_out,
            "sessions": sessions_out, "accounts": cards, "registry": accounts,
            "registry_only": registry_only,
            "snapshots": sorted(snaps, key=lambda x: x.get("ts", ""), reverse=True)[:100],
            "monthly_subscription_total": sum((a.get("monthly_usd") or 0) for a in accounts),
            "range_days": days,
            "event_count": len(events)}

# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _same_origin(self):
        # Only this page may use the API. Any website the user visits can send
        # a "simple" POST here (no CORS preflight), and DNS rebinding can read
        # /api/* under a foreign Host name, so check Host and, when present,
        # Origin against the local addresses this server listens on.
        allowed = {"127.0.0.1:%d" % PORT, "localhost:%d" % PORT}
        if (self.headers.get("Host") or "").lower() not in allowed:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in {"http://" + h for h in allowed}

    def do_GET(self):
        if not self._same_origin():
            self._json({"error": "forbidden"}, 403)
            return
        u = urlparse(self.path)
        if u.path == "/api/summary":
            try:
                q = parse_qs(u.query)
                dv = (q.get("days") or ["30"])[0]
                days = None if dv == "all" else max(1, min(730, int(dv)))
                self._json(summarize(days))
            except Exception as ex:
                self._json({"error": str(ex)}, 500)
            return
        if u.path == "/api/export.csv":
            events, _, _ = collect()
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["timestamp", "provider", "account", "project", "session", "model",
                        "input", "output", "cache_write", "cache_read", "total_tokens", "est_cost_usd"])
            for e in events:
                w.writerow([e["ts"].isoformat(), e["provider"], e["account"], e["project"],
                            e["session"], e["model"], e["input"], e["output"],
                            e["cache_write"], e["cache_read"], e["total"], round(e["cost"], 4)])
            body = out.getvalue().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=audit-events.csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # static
        path = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        fp = os.path.join(STATIC_DIR, path)
        if os.path.isfile(fp) and os.path.abspath(fp).startswith(os.path.abspath(STATIC_DIR)):
            with open(fp, "rb") as f:
                body = f.read()
            ctype = "text/html; charset=utf-8" if fp.endswith(".html") else "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._same_origin():
            self._json({"error": "forbidden"}, 403)
            return
        u = urlparse(self.path)
        data = self._read_body()
        if u.path == "/api/snapshots":
            snaps = load_json("snapshots.json", [])
            data["ts"] = data.get("ts") or datetime.now(timezone.utc).isoformat()
            snaps.append(data)
            save_json("snapshots.json", snaps)
            self._json({"ok": True, "count": len(snaps)})
            return
        if u.path == "/api/snapshots/delete":
            snaps = load_json("snapshots.json", [])
            snaps = [s for s in snaps if s.get("ts") != data.get("ts")]
            save_json("snapshots.json", snaps)
            self._json({"ok": True, "count": len(snaps)})
            return
        if u.path == "/api/accounts":
            if isinstance(data.get("accounts"), list):
                save_json("accounts.json", data["accounts"])
                self._json({"ok": True})
                return
            self._json({"error": "accounts list required"}, 400)
            return
        if u.path == "/api/weekly-reset":
            acct = data.get("account")
            if not acct:
                self._json({"error": "account required"}, 400)
                return
            store = load_json("weekly_resets.json", {})
            if data.get("weekday") is None:
                store.pop(acct, None)
            else:
                store[acct] = {"weekday": int(data["weekday"]),
                               "hh": int(data.get("hh", 0)), "mm": int(data.get("mm", 0))}
            save_json("weekly_resets.json", store)
            with _lock:
                _cache.clear()
            self._json({"ok": True})
            return
        if u.path == "/api/cluster-label":
            home_, cluster = data.get("home"), data.get("cluster")
            if not home_ or not cluster:
                self._json({"error": "home and cluster required"}, 400)
                return
            labels = load_json("cluster_labels.json", {})
            key = "%s|%s" % (home_, cluster)
            if (data.get("label") or "").strip():
                labels[key] = data["label"].strip()[:80]
            else:
                labels.pop(key, None)
            save_json("cluster_labels.json", labels)
            with _lock:
                _cache.clear()
            self._json({"ok": True})
            return
        if u.path == "/api/rescan":
            with _lock:
                _cache.clear()
            self._json({"ok": True})
            return
        self._json({"error": "not found"}, 404)

def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("Agent Quota Dashboard -> http://127.0.0.1:%d  (Ctrl+C to quit)" % PORT)
    print("Scanning dirs:", discover_homes("claude"), discover_homes("codex"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
