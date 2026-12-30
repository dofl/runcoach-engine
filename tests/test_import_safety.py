"""An import adds runs; it never costs a run, a rating, stored detail or a day the athlete chose (synthetic data)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

from integrations.strava_archive import import_strava_upload
from models import Activity, DayOverride
from tests import test_archive_import as archive
from tests.test_archive_import import START, UTC_OFFSET, FitLibrary, row, summary

TODAY = date.today()
SOURCES = ("garmin", "intervals", "strava", "strava_archive", "garmin_fit", "manual")


class DuplicateRuleTests(archive.ArchiveTestCase):
    def put(self, source: str, start: datetime, ext: str = "", **values) -> bool:
        return self.db.upsert_activity(Activity(**{
            "activity_id": f"{source}-{start:%d%H%M}-{ext}", "athlete_id": "runner_a", "source": source, "external_id": ext or f"{start:%d%H%M}",
            "start_time": start, "sport_type": "Run", "distance_m": 5000.0, "moving_time_sec": 1800, "elapsed_time_sec": 1830, **values}))

    def clear(self) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM activities")

    def test_two_different_runs_on_one_day_are_kept(self) -> None:
        """Same distance, a few minutes slower the second time, one to three whole hours later."""
        for first in SOURCES:
            for second in SOURCES:
                for later in (timedelta(hours=1), timedelta(hours=2), timedelta(hours=1, minutes=25)):
                    with self.subTest(f"{first}, {second}, {later}"):
                        self.clear()
                        self.assertTrue(self.put(first, START))
                        self.assertTrue(self.put(second, START + later, moving_time_sec=1920, elapsed_time_sec=1950))
                        self.assertEqual(len(self.runs()), 2)

    def test_garmin_archive_keeps_a_run_that_only_looks_like_a_strava_time(self) -> None:
        self.put("strava_archive", START, distance_m=10000.0, moving_time_sec=3000, elapsed_time_sec=3050)  # UTC: really two hours later
        self.assertIn("1 nieuwe run, 0 al bekend", self.upload(summary(row())))
        self.assertEqual(len(self.runs()), 2)

    def test_the_same_run_is_counted_once(self) -> None:
        for source, start, moving in (("intervals", START, 1700), ("strava", START + timedelta(seconds=50), 1700),
                                      ("strava_archive", START - timedelta(hours=1), 1700), ("strava_archive", START - UTC_OFFSET, 1700)):
            for order in (1, -1):
                with self.subTest(f"{source} {order}"):
                    self.clear()
                    pair = [("garmin", START, 1800), (source, start, moving)][::order]
                    for src, at, secs in pair:
                        self.put(src, at, moving_time_sec=secs)
                    self.assertEqual(len(self.runs()), 1)

    def test_a_rating_and_details_survive(self) -> None:
        self.put("garmin", START, "1001", distance_m=10000.0, moving_time_sec=3290, raw_json={"_streams_checked": True, "stream_trimp": 80})
        self.db.update_activity_rpe("runner_a", self.runs()[0].activity_id, 9)
        self.upload(summary(row()))
        self.assertEqual((self.runs()[0].perceived_effort, self.runs()[0].raw_json["stream_trimp"]), (9, 80))
        self.put("garmin", START, "1001", distance_m=10000.0, moving_time_sec=3290)  # the next normal sync has no rating
        self.assertEqual([r.perceived_effort for r in self.runs()], [9])
        for old in ("strava_archive", "garmin_fit"):  # replaced by the full activity
            with self.subTest(old):
                self.clear()
                self.put(old, START)
                self.db.update_activity_rpe("runner_a", self.runs()[0].activity_id, 8)
                self.assertTrue(self.put("garmin", START))
                self.assertEqual([(r.source, r.perceived_effort) for r in self.runs()], [("garmin", 8)])

    def test_stored_runs_are_not_merged_afterwards(self) -> None:
        """Pairs that an older version stored twice stay as they are, whatever is synced or imported again."""
        with patch("db.activities._similar_duration", return_value=False):
            self.put("garmin", START, "1001", distance_m=10000.0, moving_time_sec=3290, elapsed_time_sec=3400)
            self.put("intervals", START, "i1", distance_m=10000.0, moving_time_sec=3100, elapsed_time_sec=3400)
            self.put("strava_archive", START - UTC_OFFSET - timedelta(minutes=1), "s1", distance_m=10000.0, moving_time_sec=3190, elapsed_time_sec=3400)
        before = self.runs()
        self.assertEqual(len(before), 3)
        self.put("garmin", START, "1001", distance_m=10000.0, moving_time_sec=3290, elapsed_time_sec=3400)
        self.put("intervals", START, "i1", distance_m=10000.0, moving_time_sec=3100, elapsed_time_sec=3400)
        self.upload(summary(row()))
        fit = FitLibrary()
        with fit.installed():
            self.upload(fit.run())
        at = (START - UTC_OFFSET).strftime("%Y-%m-%d %H:%M:%S")
        import_strava_upload(self.db, self.athlete(), "activities.csv", (
            f"Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance,Moving Time\n9,{at},Run,Run,3400,10.0,3100\n").encode())
        self.assertEqual(self.runs(), before)


class ChosenDayTests(archive.ArchiveTestCase):
    def test_import_leaves_the_chosen_day_and_the_watch_alone(self) -> None:
        self.db.clear_user_overrides("runner_a", TODAY, TODAY + timedelta(days=20))
        tomorrow = TODAY + timedelta(days=1)
        self.db.upsert_day_override(DayOverride(
            override_date=tomorrow, athlete_id="runner_a", preferred=True, min_minutes=90, max_minutes=90, requested_workout_type="LONG_RUN"))
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        sunday = TODAY + timedelta(days=6 - TODAY.weekday())
        week = lambda: [w.to_dict() for w in self.db.list_planned_workouts("runner_a", TODAY, max(sunday, tomorrow))]  # noqa: E731
        before = week()
        chosen = self.db.get_workout_for_date("runner_a", tomorrow)
        rows = [row(i, START - timedelta(days=3 * i), distance=1500000.0, duration=4200000.0, movingDuration=4200000.0, elapsedDuration=4300000.0)
                for i in range(1, 25)]
        with patch.object(self.service.watch, "push") as push, patch.object(self.service.garmin, "push_planned_workouts") as direct:
            self.assertIn("24 nieuwe runs", self.upload(summary(*rows)))
        push.assert_not_called()
        direct.assert_not_called()
        after = self.db.get_workout_for_date("runner_a", tomorrow)
        self.assertEqual((after.workout_type, after.total_duration_sec), (chosen.workout_type, 90 * 60))
        if tomorrow <= sunday:
            self.assertEqual(week(), before)
        self.assertEqual(self.db.list_day_overrides("runner_a", tomorrow, tomorrow)[tomorrow].min_minutes, 90)
