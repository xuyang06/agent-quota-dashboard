#!/usr/bin/env python3
"""End-to-end audit for agent-quota-dashboard against a replica of the real
usage pattern: 2 Codex accounts behind multi-auth, an idle gap that
re-anchored both weekly windows (old epoch must NOT show as extra accounts),
second-level jitter on resets_at, Claude logs + one /usage snapshot."""
import json, os, subprocess, sys, time, urllib.request, urllib.error, datetime, signal

SRC_APP = os.path.dirname(os.path.abspath(__file__))
ROOT = "/tmp/aqd_audit"
APP = ROOT + "/app/server.py"   # isolated copy: its data/ dir is throwaway
PORT = "8799"
BASE = "http://127.0.0.1:%s" % PORT
fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)

now = datetime.datetime.now(datetime.timezone.utc)
def ago(days=0, hours=0, minutes=0):
    return now - datetime.timedelta(days=days, hours=hours, minutes=minutes)

os.system("rm -rf %s" % ROOT)
os.system("mkdir -p %s/app && cp %s/server.py %s/app/ && cp -r %s/static %s/app/ && cp %s/statusline.sh %s/app/" % (ROOT, SRC_APP, ROOT, SRC_APP, ROOT, SRC_APP, ROOT))
os.makedirs(ROOT + "/.claude/projects/-p1", exist_ok=True)
os.makedirs(ROOT + "/.codex/sessions/2026/11/24", exist_ok=True)

# ---------- codex fixtures: 2 accounts x 2 epochs ----------
def cx(ts, inp, wk_reset, pct):
    return json.dumps({"timestamp": ts.isoformat(), "type": "event_msg", "payload": {
        "type": "token_count",
        "info": {"last_token_usage": {
            "input_tokens": inp, "output_tokens": 100, "cached_input_tokens": 0,
            "total_tokens": inp + 100}},
        "rate_limits": {"primary": {"used_percent": 10, "resets_at": int(ts.timestamp()) + 3600},
                        "secondary": {"used_percent": pct, "resets_at": int(wk_reset.timestamp())},
                        "plan_type": "plus"}}})

# epoch 1: 17-16 days ago, weekly resets Thu 00:48 (X) and Thu 00:14 (Y), both long past
e1x = ago(days=17); e1y = ago(days=16)
wk_e1x = ago(days=14, hours=3); wk_e1y = ago(days=14, hours=4)
# epoch 2 (current): resets next Sunday-ish = in 4 days, 21:58 (X) and 20:49 (Y)
wk_e2x = now + datetime.timedelta(days=4, hours=1)
wk_e2y = wk_e2x - datetime.timedelta(hours=1, minutes=9)
def tc(ts, model):
    return json.dumps({"timestamp": ts.isoformat(), "type": "turn_context",
                       "payload": {"model": model, "cwd": "/x/proj"}})
lines = [
    tc(e1x, "gpt-6.2-astra"),
    cx(e1x, 10000, wk_e1x, 13), cx(e1x + datetime.timedelta(hours=1), 20000, wk_e1x + datetime.timedelta(seconds=2), 15),
    tc(e1y, "gpt-6.2-sol"),
    cx(e1y, 5000, wk_e1y, 4),
    tc(ago(hours=2), "gpt-6.2-astra"),
    cx(ago(hours=2), 30000, wk_e2x, 66), cx(ago(hours=1), 40000, wk_e2x + datetime.timedelta(seconds=3), 66),
    tc(ago(hours=3), "gpt-6.2-sol"),
    cx(ago(hours=3), 50000, wk_e2y, 77), cx(ago(minutes=30), 60000, wk_e2y - datetime.timedelta(seconds=2), 77),
]
open(ROOT + "/.codex/sessions/2026/11/24/r1.jsonl", "w").write("\n".join(lines))

# ---------- claude fixtures ----------
def cj(ts, mid, inp):
    return json.dumps({"type": "assistant", "timestamp": ts.isoformat(), "sessionId": "s1",
                       "cwd": "/x/proj", "message": {"id": mid, "model": "claude-opus-5-5",
                       "usage": {"input_tokens": inp, "output_tokens": 10,
                                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}})
open(ROOT + "/.claude/projects/-p1/s1.jsonl", "w").write("\n".join([
    cj(ago(hours=1), "m1", 100000), cj(ago(minutes=5), "m2", 200000)]))

env = dict(os.environ, HOME=ROOT, AQD_PORT=PORT)
# gemini fixture: one chat file, 2 gemini messages today with tokens
os.makedirs(ROOT + "/.gemini/tmp/abcd1234ef/chats", exist_ok=True)
gdoc = {"sessionId": "gsess1", "projectHash": "abcd1234ef", "messages": [
    {"id": "m1", "timestamp": now.isoformat(), "type": "user", "content": "hi"},
    {"id": "m2", "timestamp": now.isoformat(), "type": "gemini", "model": "gemini-3-pro",
     "tokens": {"input": 1000, "output": 200, "cached": 100, "thoughts": 50, "total": 1250}},
    {"id": "m3", "timestamp": now.isoformat(), "type": "gemini", "model": "gemini-3-pro",
     "tokens": {"input": 1000, "output": 200, "cached": 100, "thoughts": 50, "total": 1250}},
]}
with open(ROOT + "/.gemini/tmp/abcd1234ef/chats/session-1.json", "w") as f:
    json.dump(gdoc, f)

proc = subprocess.Popen([sys.executable, APP], env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    for _ in range(50):
        try:
            d = json.load(urllib.request.urlopen(BASE + "/api/summary", timeout=2)); break
        except Exception:
            time.sleep(0.2)
    else:
        raise RuntimeError("server did not come up")

    codex = [c for c in d["accounts"] if c["provider"] == "codex"][0]
    cls = codex["clusters"]
    check("exactly 2 current codex accounts", len(cls) == 2, [c["alias"] for c in cls])
    by_pct = {c["latest"]["s_pct"]: c for c in cls}
    check("account X (66%) tokens merged across jitter", by_pct.get(66, {}).get("usage_range", {}).get("tokens") == 70200,
          by_pct.get(66, {}).get("usage_30d"))
    check("account Y (77%) tokens merged across jitter", by_pct.get(77, {}).get("usage_range", {}).get("tokens") == 110200,
          by_pct.get(77, {}).get("usage_30d"))
    hist = codex.get("clusters_history") or {}
    check("old epoch folded into history (2 epochs)", hist.get("epochs") == 2, hist)
    check("history tokens = epoch1 sum", (hist.get("usage_range") or {}).get("tokens") == 35300,
          hist.get("usage_30d"))
    check("card name has no Chinese", all(not ('\u4e00' <= ch <= '\u9fff') for ch in codex["name"]), codex["name"])
    parts = by_pct[66].get("weekly_reset_parts") or {}
    check("weekly reset parts present", parts.get("hh") is not None, parts)
    cbm = {m["model"]: m for m in codex.get("by_model_range", [])}
    check("codex models read from turn_context (astra)", cbm.get("gpt-6.2-astra", {}).get("tokens") == 100400,
          {k: v["tokens"] for k, v in cbm.items()})
    check("codex models read from turn_context (sol)", cbm.get("gpt-6.2-sol", {}).get("tokens") == 115300,
          {k: v["tokens"] for k, v in cbm.items()})
    check("no gpt-codex fallback rows", "gpt-codex" not in cbm, list(cbm))
    check("astra priced at $8/M input", abs(cbm.get("gpt-6.2-astra", {}).get("cost", 0) - (100000 * 8 + 400 * 40) / 1e6) < 0.01,
          cbm.get("gpt-6.2-astra"))

    # label round-trip on a current cluster
    body = json.dumps({"home": codex["label"], "cluster": cls[0]["cluster"], "label": "audit@test.com"}).encode()
    urllib.request.urlopen(urllib.request.Request(BASE + "/api/cluster-label", data=body,
                             headers={"Content-Type": "application/json"})).read()
    d2 = json.load(urllib.request.urlopen(BASE + "/api/summary"))
    lab = [c for c in d2["accounts"] if c["provider"] == "codex"][0]["clusters"][0].get("label")
    check("cluster label persists", lab == "audit@test.com", lab)

    # claude weekly-reset manual setting (weekday+time, no snapshot needed)
    claude = [c for c in d["accounts"] if c["provider"] == "claude"][0]
    lt = now.astimezone()
    want_wd = (lt.weekday() + 2) % 7
    body = json.dumps({"account": claude["label"], "weekday": want_wd, "hh": 9, "mm": 30}).encode()
    urllib.request.urlopen(urllib.request.Request(BASE + "/api/weekly-reset", data=body,
                             headers={"Content-Type": "application/json"})).read()
    d_mid = json.load(urllib.request.urlopen(BASE + "/api/summary"))
    cm = [c for c in d_mid["accounts"] if c["provider"] == "claude"][0]
    nwr0 = cm.get("next_weekly_reset")
    ok0 = False
    if nwr0:
        dt0 = datetime.datetime.fromisoformat(nwr0).astimezone()
        ok0 = dt0.weekday() == want_wd and dt0.hour == 9 and dt0.minute == 30 and dt0 > lt
    check("claude weekly reset from weekday+time setting", ok0, nwr0)

    # claude snapshot -> weekly reset projection
    past_reset = (now - datetime.timedelta(days=10)).isoformat()
    body = json.dumps({"account_label": claude["label"], "five_hour_pct": 30,
                       "five_hour_reset": (now + datetime.timedelta(hours=2)).isoformat(),
                       "weekly_pct": 40, "weekly_reset": past_reset, "note": "audit"}).encode()
    urllib.request.urlopen(urllib.request.Request(BASE + "/api/snapshots", data=body,
                             headers={"Content-Type": "application/json"})).read()
    d3 = json.load(urllib.request.urlopen(BASE + "/api/summary"))
    cl3 = [c for c in d3["accounts"] if c["provider"] == "claude"][0]
    nwr = cl3.get("next_weekly_reset")
    ok = bool(nwr) and datetime.datetime.fromisoformat(nwr) > now and \
        datetime.datetime.fromisoformat(nwr).weekday() == (now - datetime.timedelta(days=10)).weekday()
    check("claude weekly reset projected forward, same weekday", ok, nwr)
    check("claude snapshot % on card", (cl3.get("latest_snapshot") or {}).get("weekly_pct") == 40)
    check("claude current block present", bool(cl3.get("current_block")))
    bm = {m["model"]: m for m in cl3.get("by_model_range", [])}
    check("opus-5-5 priced at $4/M input", abs(bm.get("claude-opus-5-5", {}).get("cost", 0) - (300000 * 4 + 20 * 20) / 1e6) < 0.01,
          bm.get("claude-opus-5-5"))
    d7 = cl3.get("daily_7d") or []
    check("claude daily_7d has 7 days summing to fixture tokens",
          len(d7) == 7 and sum(x["tokens"] for x in d7) == 300020,
          [(x["date"], x["tokens"]) for x in d7])

    # statusLine hook: synthetic Claude Code payload -> live rate_limits file
    import subprocess as sp
    os.makedirs(ROOT + "/app/data", exist_ok=True)
    sd_reset = int((now + datetime.timedelta(days=2)).timestamp())
    payload = json.dumps({"model": {"display_name": "Opus 5.5"},
                          "context_window": {"used_percentage": 42.4},
                          "rate_limits": {"five_hour": {"used_percentage": 33, "resets_at": int(now.timestamp()) + 3600},
                                          "seven_day": {"used_percentage": 61, "resets_at": sd_reset}}})
    r = sp.run(["sh", ROOT + "/app/statusline.sh"], input=payload, capture_output=True, text=True,
               env={**os.environ, "AQD_RL_FILE": ROOT + "/app/data/claude_rate_limits.json"})
    check("statusline prints a status line", "Opus 5.5" in r.stdout and "5h 33%" in r.stdout, r.stdout.strip())
    d4 = json.load(urllib.request.urlopen(BASE + "/api/summary"))
    cl4 = [c for c in d4["accounts"] if c["provider"] == "claude"][0]
    crl = cl4.get("claude_rate_limits") or {}
    check("dashboard shows live claude 5h %", (crl.get("five_hour") or {}).get("used_percentage") == 33, crl)
    check("live seven_day drives weekly reset",
          cl4.get("next_weekly_reset") == datetime.datetime.fromtimestamp(sd_reset, tz=datetime.timezone.utc).isoformat(),
          cl4.get("next_weekly_reset"))

    # muse card from a chat-reported snapshot file
    with open(ROOT + "/app/data/muse_usage.json", "w") as f:
        json.dump({"ts": now.isoformat(), "plan": "Free", "has_subscription": False,
                   "used_pct": 64, "weekly_reset": "2026-11-25T13:26:00-08:00"}, f)
    dm = json.load(urllib.request.urlopen(BASE + "/api/summary"))
    muc = [c for c in dm["accounts"] if c["provider"] == "muse"]
    check("muse card from snapshot file", len(muc) == 1 and (muc[0].get("muse_usage") or {}).get("used_pct") == 64,
          [(c["provider"], (c.get("muse_usage") or {}).get("used_pct")) for c in dm["accounts"]])

    # gemini card
    gem = [c for c in d["accounts"] if c["provider"] == "gemini"]
    check("gemini card exists", len(gem) == 1, [c["label"] for c in d["accounts"]])
    if gem:
        gq = gem[0].get("antigravity") or {}
        check("antigravity is the AI Pro coding tool", gq.get("serves_ai_pro") is True and "agy" in (gq.get("tool") or ""), gq)
        check("gemini CLI does NOT serve AI Pro (cutoff 2026-06-18)", gq.get("gemini_cli_serves_ai_pro") is False and gq.get("gemini_cli_cutoff") == "2026-06-18", gq)
        check("antigravity has no daily cap, not measurable locally", gq.get("daily_cap") is None and gq.get("measurable_locally") is False, gq)
        check("legacy gemini CLI requests counted from logs", gq.get("legacy_gemini_cli_requests_today") == 2, gq)
        gbm = {m["model"]: m for m in gem[0].get("by_model_range", [])}
        check("gemini tokens parsed (2 x 1250)", (gbm.get("gemini-3-pro") or {}).get("tokens") == 2500, gbm)
    check("subscription total includes AI Pro 19.99", abs(d["monthly_subscription_total"] - 79.99) < 0.01,
          d["monthly_subscription_total"])

    # range coverage beyond 30d
    dall = json.load(urllib.request.urlopen(BASE + "/api/summary?days=all"))
    check("days=all: range_days is null", dall.get("range_days") is None, dall.get("range_days"))
    check("days=all: range window == all window",
          dall["windows"]["range"]["tokens"] == dall["windows"]["all"]["tokens"],
          (dall["windows"]["range"]["tokens"], dall["windows"]["all"]["tokens"]))
    check("days=all: daily series spans back to earliest fixture (18 days)",
          len(dall["daily_series"]) == 18, len(dall["daily_series"]))
    d90 = json.load(urllib.request.urlopen(BASE + "/api/summary?days=90"))
    check("days=90: range_days=90 and daily series 90", d90.get("range_days") == 90 and len(d90["daily_series"]) == 90,
          (d90.get("range_days"), len(d90["daily_series"])))
    check("default stays 30d", d.get("range_days") == 30 and len(d["daily_series"]) == 30,
          (d.get("range_days"), len(d["daily_series"])))

    # other websites and DNS-rebound host names must not reach the API
    def status(req):
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as ex:
            return ex.code
    before = json.dumps(json.load(urllib.request.urlopen(BASE + "/api/summary"))["registry"])
    cross = urllib.request.Request(BASE + "/api/accounts", data=b'{"accounts":[{"label":"x"}]}',
                                   headers={"Origin": "https://evil.example", "Content-Type": "text/plain"})
    check("cross-site POST rejected", status(cross) == 403)
    after = json.dumps(json.load(urllib.request.urlopen(BASE + "/api/summary"))["registry"])
    check("cross-site POST changed nothing", before == after)
    check("foreign Host rejected", status(urllib.request.Request(BASE + "/api/summary",
                                           headers={"Host": "evil.example:" + PORT})) == 403)
    check("same-origin POST still allowed", status(urllib.request.Request(BASE + "/api/rescan", data=b"",
                                           headers={"Origin": BASE})) == 200)
finally:
    proc.send_signal(signal.SIGTERM)
    out = proc.communicate(timeout=5)[0]
    lines_out = [l for l in out.splitlines() if l.strip()][:2]
    check("terminal output is English", all(not ('\u4e00' <= ch <= '\u9fff') for l in lines_out for ch in l), lines_out)

print("\n%d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
