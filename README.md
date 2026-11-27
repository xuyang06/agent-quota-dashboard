# Agent Quota Dashboard

A zero-dependency, local-only dashboard for auditing your AI coding-agent
subscriptions — **Claude Code (Claude Pro/Max), Codex (ChatGPT Plus/Pro),
Antigravity / agy (Google AI Pro), and Muse** — in one page: how much of each
5-hour / weekly window you have used, when every window resets, what each
model actually burned, and what the usage would cost at API list prices.

It runs entirely on your own machine, reads only local log files, never
touches the network, and **never reads any credential file**
(`auth.json`, `.credentials.json`, keychains are all off-limits by design).

> 中文摘要：本地运行的 AI 编程助手额度审计面板。汇总 Claude Code / Codex /
> Antigravity / Muse 的额度说明、reset 倒计时、按模型版本的
> 成本估算。零依赖、只读本地日志、不联网、不读凭证。界面支持 EN / 中文切换。

## Quick start

```bash
python3 server.py
# open http://127.0.0.1:8765
```

Or double-click `run.command` (macOS). Requires only Python 3.9+ from the
standard library — no `pip install`, no build step.

## What it reads (read-only)

| Source | What you get |
|---|---|
| `~/.claude/projects/**/*.jsonl` | Per-message tokens (input / output / cache read / cache write), model, project, session |
| `~/.codex/sessions/**/*.jsonl` | Token events **plus the official `rate_limits` snapshots** Codex embeds (5h / weekly % and reset times), and the model from `turn_context` records |
| `~/.gemini/tmp/*/chats/*.json` | Legacy Gemini CLI sessions only (API-key/enterprise track) with per-message token counts — NOT AI Pro Antigravity (agy) usage, which writes no local usage log |
| `~/.claude-*`, `~/.codex-*` sibling dirs | Additional profiles, auto-discovered |
| `data/claude_rate_limits.json` | Live official Claude limits, if you install the statusLine capture (below) |
| `data/muse_usage.json` | Muse usage snapshot (dropped in by Muse itself — see below) |

Everything the app writes lives in its own `data/` directory (account
settings, snapshots, captured limits). `data/` is git-ignored: it is
personal and should never be committed.

## Where the official % comes from — per provider

The four providers could not be more different, and the dashboard is honest
about which numbers are official and which are derived:

- **Codex** embeds official `rate_limits` in its rollout logs, so the
  dashboard shows real 5h / weekly % with reset countdowns automatically.
- **Claude** never writes subscription % to disk. Local rows therefore show
  log-derived data (current 5-hour block, last-7-days tokens). For the
  *official* numbers there are three options, in order of automation:
  1. **statusLine capture (recommended).** Claude Code already receives
     `rate_limits` from the server and hands them to your status line
     command on every refresh. `statusline.sh` saves that payload to
     `data/claude_rate_limits.json` and prints a compact status line.
     If you already have a status line, `statusline-wrap.sh` wraps it:
     it runs your original command verbatim, prints its output unchanged,
     and captures the limits on the side. Setup:
     ```jsonc
     // ~/.claude/settings.json — back it up first!
     "statusLine": { "type": "command",
                     "command": "sh ~/.claude/aqd-statusline.sh" }
     ```
     For the wrapper variant, save your current command to
     `~/.claude/aqd-original-statusline-command.txt`, install
     `statusline.sh` as `~/.claude/aqd-statusline.sh` and
     `statusline-wrap.sh` as `~/.claude/aqd-statusline-wrap.sh`, and point
     `statusLine.command` at the wrapper.
  2. A one-time weekday + time setting on the card (Claude weekly resets
     happen on a fixed weekday/time per account).
  3. Manual `/usage` snapshots entered in the UI.
- **Google AI Pro coding is Antigravity (agy CLI + IDE), not Gemini CLI.**
  Since 2026-06-18 Gemini CLI (and the Code Assist IDE extensions) no longer
  serve free / AI Pro / Ultra personal logins; Gemini CLI remains only for
  Code Assist Standard/Enterprise licences and paid API keys. Antigravity
  quota is compute-based — it refreshes every 5 hours up to a weekly limit,
  with no published daily request cap (the old 1,500/day figure was the
  pre-cutoff Gemini CLI cap). Antigravity usage is not written to local
  logs, so the Google card is entitlement-only; any `~/.gemini/tmp` tokens
  shown are legacy Gemini CLI logs, not agy usage.
- **Muse** (Meta's assistant) has no local presence at all. Muse itself
  can report its weekly-limit % and reset; when it does, it drops a
  snapshot into `data/muse_usage.json` and the dashboard renders a card.
  Muse reports % of allowance, not exact token counts.

## Multi-account Codex (shared `~/.codex`)

Some setups run several ChatGPT accounts through one Codex home (proxy
rotation tools, etc.). There is no second directory and no email in the
logs, so the dashboard splits usage **by the weekly-reset fingerprint**:
each account's weekly window resets at a fixed weekday/time, and every
usage event carries the serving account's reset instant. Events are
bucketed by that fingerprint (rounded to the hour — the raw value jitters
by seconds), giving each account its own %, reset countdown, and
attributed tokens. Windows from before an idle-gap re-anchor are folded
into a single “history” line instead of phantom accounts. You can label
each cluster with its email once (matched against `/status` in Codex);
labels persist in `data/cluster_labels.json`.

## Features

- Range selector **30d / 90d / 180d / All** — KPIs, per-model and
  per-project tables, the daily trend chart, and cluster attribution all
  follow the selected range; the subscription total and the
  cost/subscription ratio are scaled to the same span (90 days of usage is
  compared against 3 months of subscription fees).
- **Per-model-version pricing.** Every event is priced by its own model
  version at official list prices (tables at the top of `server.py`):
  e.g. Opus vs Sonnet vs Haiku tiers, GPT flagship vs mini tiers, Gemini
  Pro vs Flash (legacy CLI logs). Claude cache writes are split into 5-minute / 1-hour
  rates when the logs carry the split; OpenAI cached tokens are deducted
  from input before pricing (they are already included in `input_tokens`)
  to avoid double counting. Estimates only — not a bill.
- Account cards with official % bars and live reset countdowns, local
  5-hour blocks, a 7-day daily bar chart on the Claude weekly row,
  by-model splits, and a resets timeline across all accounts.
- Breakdown tabs: by project / by model / 5-hour blocks / session audit,
  plus a CSV export of every usage event for your own auditing.
- Bilingual UI (EN / 中文）, toggle in the header, persisted locally.
- Terminal output in English.

## Audit

`audit.py` builds synthetic fixtures (including a two-account × two-epoch
Codex pattern with reset jitter and an idle gap, a statusLine payload, a
Gemini chat file, and a Muse snapshot) in an isolated temp home, runs the
server against them, and checks ~35 invariants end to end:

```bash
python3 audit.py
```

## Configuration

- `AQD_PORT=8766 python3 server.py` — change the port.
- `AQD_CLAUDE_HOMES=/path/a:/path/b`, `AQD_CODEX_HOMES=...`,
  `AQD_GEMINI_HOMES=...` — override profile discovery.
- Accounts (names, plans, monthly prices) are editable in the UI and
  persist to `data/accounts.json`.

## Quota rules reference (verified Nov 2026)

- Claude Pro/Max: a 5-hour session window (starts at the window's first
  message) **and** a weekly window (fixed weekday/time per account) apply
  together; web, desktop, and Claude Code share one pool.
- Codex Plus: 5-hour + weekly windows. Higher Pro tiers are weekly-only.
- Google AI Pro: Antigravity (agy) — compute-based quota, refreshes every 5 hours up to a weekly limit; Gemini CLI stopped serving AI Pro personal logins on 2026-06-18 (see above).

## License

MIT — see [LICENSE](LICENSE).
