#!/bin/sh
# Agent Quota Dashboard statusLine hook for Claude Code.
# Claude Code passes a JSON payload on stdin that includes the account's
# official rate_limits (five_hour / seven_day used_percentage + resets_at).
# This script saves them for the dashboard, then prints a compact status line.
# It never reads any credential file — Claude Code hands the data over itself.
OUT="${AQD_RL_FILE:-$HOME/agent-quota-dashboard/data/claude_rate_limits.json}"
INPUT=$(cat)
AQD_OUT="$OUT" AQD_INPUT="$INPUT" python3 -c '
import os, json, datetime
out = os.environ.get("AQD_OUT", "")
try:
    data = json.loads(os.environ.get("AQD_INPUT", "") or "{}")
except Exception:
    data = {}
rl = data.get("rate_limits") or {}
if rl and out:
    try:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        payload = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                   "five_hour": rl.get("five_hour"), "seven_day": rl.get("seven_day")}
        tmp = out + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, out)
    except Exception:
        pass
model = (data.get("model") or {}).get("display_name") or "Claude"
ctx = (data.get("context_window") or {}).get("used_percentage")
parts = [model]
if ctx is not None:
    parts.append("ctx %s%%" % round(ctx))
fh = rl.get("five_hour") or {}
sd = rl.get("seven_day") or {}
if fh.get("used_percentage") is not None:
    parts.append("5h %s%%" % round(fh["used_percentage"]))
if sd.get("used_percentage") is not None:
    parts.append("7d %s%%" % round(sd["used_percentage"]))
print(" | ".join(parts))
' 2>/dev/null || echo "Claude"
