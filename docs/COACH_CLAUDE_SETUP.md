# Coach chat with Claude

RunCoach can use Claude for the coach chat (web app + Telegram bot) and for the weekly AI audit review.
It's an alternative to the Antigravity (`agy`) CLI. Pick one with `RUNCOACH_COACH_PROVIDER`.

| Provider | How it works | Can change the plan |
|---|---|---|
| `agy` (default) | Runs the `agy -p` CLI, which calls `cli.py` commands | yes, via shell commands |
| `claude` | Anthropic Messages API with tool use (`coach/claude.py`) | yes, via fixed tools that call `RunCoachService` directly |
| neither / failure | Local deterministic Dutch parser (`coach/nl_parser.py`) | limited set of commands |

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

If a Claude call fails (bad key, no credit, timeout), a plain Dutch reason is logged to the sync log (`coach_claude`)
and the chat falls back to the local parser, so the user still gets an answer. An empty or unreadable answer changes
nothing: the chat says so and does not run the message as a fixed command.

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

Arguments are checked strictly before a tool runs: existing tool, valid JSON, no unknown fields, real dates within a sensible
range, numbers within limits. A refused call changes nothing. Moving to, or making easier, a day after the planned
period (through the Sunday of the second full week) is refused, and so is moving to a day that was already run.
The app adds a line "✅ Aangepast: ..." with what was really done when a change failed, the answer broke off, or a
day got no run. Such a line written by the model is removed, as is every other ✅ in its text.
If something was changed, or may have been, the message is never run a second time.
Text that a model writes before a tool call is shown too, because it can hold a warning.
The model is told to change the plan only on a clear request, and only to offer a change after a complaint. That is an instruction, not something the code can enforce.

## Privacy

Each question sends the runner's name, watch model, preferences and goal, CTL/ATL/TSB/ACWR/VDOT, running minutes and the
longest run, the next 14 days of planned workouts, and the last 12 chat messages. The weekly review sends, for all active
runners, name, watch model, the same figures, up to four recent runs (date, distance, time, heart rate) and the plan.
Links, email addresses, GPS coordinates (a pair, or one named `lat`/`lon`) and key-like codes are filtered out of all text before sending
(`without_private_data`). A place name that someone types in the chat is not recognised and is sent.

## Cost

One chat turn is roughly 2-3k input tokens (context + history + tool definitions) and a few hundred output tokens.
That's under $0.02 per message with Sonnet 5.5 ($2 / $10 per million input/output tokens at the time of writing),
plus one extra round-trip when a tool is used. The weekly audit review is a single call.

## Weekly AI audit

`cli.py audit --ai` uses Claude for the review text when the provider is `claude`.
