# AI coach

RunCoach can use an AI model for the coach chat (web app + Telegram bot) and for the weekly AI audit review.

## Link it in the app (OpenRouter)

1. Create a key on <https://openrouter.ai/keys> and add credit. A spending limit on the key is a good idea.
2. In RunCoach, log in as admin and open Settings > Koppelingen > AI-coach. Paste the key and choose *Koppelen*.

The key is tested with one tiny request and only saved when that works. No restart is needed: the web app, the Telegram
bot and the scheduler jobs read it from `config/env` (the config volume in Docker) on every use. It is kept after a
container update. *Ontkoppelen* removes it; also delete the key at OpenRouter if you no longer need it.
A link made in the app goes before the environment configuration below. Once linked, the weekly audit includes the AI review.

| Choice | Model | Price per million tokens (30 Dec 2026) |
|---|---|---|
| Claude Haiku (default) | `anthropic/claude-haiku-5.5` | $0.10 in / $0.50 out |
| DeepSeek Flash | `deepseek/deepseek-v4.1-flash-1214` | $0.15 in / $0.60 out |
| Gemini Flash | `google/gemini-3.8-flash` | about $0.80 in / $4 out (OpenRouter lists a discount, so this can change) |

The model ids are pinned in `coach/connection.py`. The alias `~anthropic/claude-haiku-latest` would switch to a new
version, with other behaviour and another price, without a test. When a model is withdrawn, the chat and the card say so.

Requests use OpenRouter's Chat Completions API, which OpenRouter normalizes for all models. Every request asks for
`provider: {zdr: true, data_collection: "deny", require_parameters: true}`: only providers without data retention that
support tools. Depending on your OpenRouter privacy settings, `zdr` can also allow providers with "Safety Retention"
(storage only to prevent abuse); choose "ZDR only" at <https://openrouter.ai/settings/privacy> to exclude those.
All Gemini endpoints use Safety Retention, so that model does not work with "ZDR only".
Reasoning effort is `low`: Gemini can't switch it off, and DeepSeek's default is `high`, which is slower and costs more output tokens.

## Use Claude directly (environment)

Pick the provider with `RUNCOACH_COACH_PROVIDER`.

| Provider | How it works | Can change the plan |
|---|---|---|
| `agy` (default) | Runs the `agy -p` CLI, which calls `cli.py` commands | yes, via shell commands |
| `claude` | Anthropic Messages API with tool use (`coach/claude.py`) | yes, via fixed tools that call `RunCoachService` directly |
| neither / failure | Local deterministic Dutch parser (`coach/nl_parser.py`) | limited set of commands |

### Setup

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

If a call fails (bad key, no credit, timeout), a plain Dutch reason is logged to the sync log (`coach_ai` for OpenRouter,
`coach_claude` for the environment configuration) and shown on the settings card. When the service can't be used, the chat falls back to the local parser, so the user still gets an answer.
An empty or unreadable answer changes nothing: the chat says so and does not run the message as a fixed command.
A runner linked through OpenRouter never falls back to `agy`, which has no zero-retention setting.

## What the coach can do (tools)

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
| `log_readiness(energy, soreness, sleep, sick?, note?)` | `service.log_readiness`; with a linked watch energy and sleep are optional and only passed on when the athlete mentions them |
| `set_goal(goal_type, race_date?, race_name?, extra?)` | `service.set_goal` |

Arguments are checked strictly before a tool runs: existing tool, valid JSON, no unknown fields, real dates within a sensible
range, numbers within limits. A refused call changes nothing. Moving to, or making easier, a day after the planned
period (through the Sunday of the second full week) is refused, and so is moving to a day that was already run.
With OpenRouter the app itself adds a line "✅ Aangepast: ..." for every change that was really made; such a line written
by the model is removed, as is every other ✅ in its text. When a change is saved but the day gets no run, the line says
so. `/help` and `/nieuw` explain that only these lines are real changes. With Claude directly the lines only
appear when a change failed, the answer broke off, or a day got no run.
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

Measured on synthetic data: 6,400-9,800 characters per question, an estimated 2,000-4,000 input tokens. With 300-800 output
tokens (reasoning included) that is about $0.0004-0.0008 per question with Claude Haiku, and about $0.0009-0.0013 when a
tool is used. DeepSeek Flash is about 1.4 times that at $0.15/$0.60. Gemini costs about
$0.004 per message. Output is limited to 3,000 tokens per answer. Providers have different prices.

## Weekly AI audit

`cli.py audit --ai` uses the AI coach for the review text. When the coach is linked in the app, `--ai` is not needed.
