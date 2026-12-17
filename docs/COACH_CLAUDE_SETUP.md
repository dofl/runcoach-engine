# Coach chat with Claude

RunCoach can use Claude for the coach chat (web app + Telegram bot) and for the weekly AI audit review.
It's an alternative to the Antigravity (`agy`) CLI. Pick one with `RUNCOACH_COACH_PROVIDER`.

| Provider | How it works | Can change the plan |
|---|---|---|
| `agy` (default) | Runs the `agy -p` CLI, which calls `cli.py` commands | yes, via shell commands |
| `claude` | Anthropic Messages API with tool use (`bot/claude_coach.py`) | yes, via fixed tools that call `RunCoachService` directly |
| neither / failure | Local deterministic Dutch parser (`bot/nl_parser.py`) | limited set of commands |

## Setup

1. Create an API key in the Claude Console (platform.claude.com → API keys) and add credit.
   A claude.ai Pro/Max subscription does **not** include API access. The API is billed per token.
2. Add to your env (`config/env`, `~/.config/runcoach/env`, or `.env` with Docker):
   ```
   RUNCOACH_COACH_PROVIDER=claude
   ANTHROPIC_API_KEY=sk-ant-...             # or RUNCOACH_ANTHROPIC_API_KEY
   RUNCOACH_CLAUDE_MODEL=claude-sonnet-5-5  # optional; claude-haiku-5-5 = cheapest, claude-opus-5-5 = strongest
   ```
3. Restart `cli.py web` (and `cli.py bot` if you use Telegram).
4. Test it: in the Coach tab, ask e.g. *"Ik kan donderdag niet, kun je de training naar vrijdag zetten?"*.
   The reply should confirm the move, and the calendar should show it.

| Variable | Default | Purpose |
|---|---|---|
| `RUNCOACH_COACH_PROVIDER` | `agy` | `claude` to use Claude |
| `ANTHROPIC_API_KEY` / `RUNCOACH_ANTHROPIC_API_KEY` | – | Claude Console API key |
| `RUNCOACH_CLAUDE_MODEL` | `claude-sonnet-5-5` | Model ID |
| `RUNCOACH_CLAUDE_MAX_TOKENS` | `4096` | Max output tokens per call (includes thinking on Claude 5 models) |
| `RUNCOACH_CLAUDE_TIMEOUT` | `120` | HTTP timeout in seconds |

If a Claude call fails (bad key, no credit, timeout), the error is logged to the sync log (`coach_claude`) and the chat
falls back to the local parser, so the user still gets an answer.

## What Claude can do (tools)

All tools are bound server-side to the logged-in athlete. `athlete_id` is never a tool parameter, so the
model can't read or change other athletes and has no shell, file or network access.

| Tool | Calls |
|---|---|
| `get_plan(start_date, end_date)` | `db.list_planned_workouts` |
| `move_workout(from_date, to_date, reason?)` | `service.move_workout` |
| `block_day(date, reason?)` | `service.block_day` |
| `set_max_minutes(date, minutes)` | `service.set_day_max_minutes` |
| `make_easier(date)` | `service.make_day_easier` |
| `set_run_days(days[], this_week_only?)` | `service.set_preferred_weekdays` |
| `set_runs_per_week(count)` | preferences + `recalculate_plan` |
| `log_readiness(energy, soreness, sleep, sick?, note?)` | `service.log_readiness` |
| `set_goal(goal_type, race_date?, race_name?)` | `service.set_goal` |

Each turn sends a system prompt with the athlete's name, watch model, preferences, CTL/ATL/TSB/ACWR/VDOT and the next
14 days of planned workouts, plus the last 12 chat messages. **Privacy:** that data goes to Anthropic's API.

## Cost

One chat turn is roughly 2-3k input tokens (context + history + tool definitions) and a few hundred output tokens.
That's under $0.02 per message with Sonnet 5.5 ($2 / $10 per million input/output tokens at the time of writing),
plus one extra round-trip when a tool is used. The weekly audit review is a single call.

## Weekly AI audit

`cli.py audit --ai` uses Claude for the review text when the provider is `claude`.
