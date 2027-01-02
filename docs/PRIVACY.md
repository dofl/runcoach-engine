# Privacy: what leaves your server

The database, GPS history and generated routes are stored on your server. The services below receive data when you use the related feature. Their own privacy terms apply.

## Watch and activity services

| Service | Sent | Received |
|---|---|---|
| Garmin Connect, Personal API | Your API key | Activities with FIT files, sleep, HRV, resting heart rate, heart-rate zones |
| Garmin Connect, upload (unofficial) | E-mail and password once at login (only tokens are stored); planned workouts; route courses, which start at your start point | Status |
| Intervals.icu | API key; planned workouts (title, steps, targets) | Activities, streams, wellness |
| Strava | OAuth sign-in (read access only) | Activities |
| RunGo | Account login; routes | Route links |
| Your external calendar link | A download request | Events used to block or plan days |

## Weather, maps and elevation

| Service | Sent |
|---|---|
| Open-Meteo | Weather coordinates of the runner, dates of runs, place names typed in the location search |
| Overpass API | A box around the start, rounded to 0.05° |
| Terrain Tiles (AWS) | The name of a 1x1 degree tile |
| Map tile server | The tiles you view, fetched by your server (it sees the server's address) |
| Nominatim | An address or place you search for, or a picked or current location to look up its name |

## AI coach (off unless configured)

Providers: OpenRouter (key pasted in the app), Anthropic (environment), or the `agy` CLI if it is installed on the server.

Through OpenRouter or Anthropic a question carries:

- the runner's name, watch model, preferences and goal or races;
- load figures (CTL, ATL, TSB, ACWR, VDOT), running minutes and the longest run;
- the planned runs of the next 14 days;
- the latest runs: date, distance, pace, heart rate and zones, and per step for the newest;
- the last 12 chat messages.

When the model asks for it, it also gets up to 10 recent runs in detail, and per day sleep, HRV, resting heart rate and self-reported pain, energy, sleep quality and illness, plus the reasons and warnings in the plan. Activity titles, notes and positions are not included. Links, e-mail addresses, coordinates and key-like codes are filtered from the text; a place name you type in the chat is sent. OpenRouter requests ask for providers without data retention (see [COACH_CLAUDE_SETUP.md](COACH_CLAUDE_SETUP.md)).

The `agy` CLI gets the name, athlete id, watch model, preferences, load figures, plan and your message. RunCoach cannot set a retention policy for it, and it can run shell commands on the server.

The weekly AI audit sends a summary of **all** active runners, including recent runs with heart rate.

## Messages

Telegram receives the text of reminders, results and chat. Browser push services (Apple, Google, Mozilla) deliver encrypted notifications and see when one is sent.
