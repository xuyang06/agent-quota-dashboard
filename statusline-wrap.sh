#!/bin/sh
# Agent Quota Dashboard statusLine WRAPPER.
# Preserves the previously configured statusLine exactly:
#   1. the payload is also fed to the dashboard capture script (silent);
#   2. the ORIGINAL statusLine command (saved verbatim in
#      ~/.claude/aqd-original-statusline-command.txt) runs on the same
#      payload and its output is printed unchanged.
# If the original produces nothing, the dashboard's own line is the fallback.
INPUT=$(cat)
printf '%s' "$INPUT" | sh "$HOME/.claude/aqd-statusline.sh" >/dev/null 2>&1
ORIG="$HOME/.claude/aqd-original-statusline-command.txt"
OUT=""
if [ -f "$ORIG" ]; then
  OUT=$(printf '%s' "$INPUT" | eval "$(cat "$ORIG")" 2>/dev/null)
fi
if [ -n "$OUT" ]; then
  printf '%s\n' "$OUT"
else
  printf '%s' "$INPUT" | sh "$HOME/.claude/aqd-statusline.sh" 2>/dev/null || echo "Claude"
fi
