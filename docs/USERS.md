# Users and runners

On first start, `data/runcoach.db` is created and seeded with `runner_a` (admin) and `runner_b`. Nothing is seeded into a database that already has athletes. Passwords come from `RUNCOACH_RUNNER_A_PASSWORD` / `RUNCOACH_RUNNER_B_PASSWORD`, or are random when unset. Both are written to `data/initial_credentials.txt` (`chmod 600`); remove it once you have signed in.

## Signing in

You log in with your name as shown in the app (capitals and extra spaces don't matter). Usernames from before keep working.

## Adding users

The admin adds users at *Instellingen → Beheer → Gebruikers* and gets a one-time password to hand over. It works for 7 days and must be replaced at the next login.

Set a password from the command line at any time:

```bash
.venv/bin/python cli.py set-password "<name>" <password>
# Docker:
docker compose exec web python cli.py set-password '<name>' '<new password>'
```

## Deleting a user

*Instellingen → Beheer* can delete a user with all their data. That cannot be undone: make a database backup first (see [DOCKER.md](DOCKER.md)).

## Running together

With more than two runners you choose with whom to run (in the app, or `cli.py joint <runner> <date> --with <name>`), and several pairs can run on one day.

Upgrading from a version without this changes the joint-run table: back up the database first (see [DOCKER.md](DOCKER.md)). An older version can't use the upgraded database.
