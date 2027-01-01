"""Max and threshold heart rate from Garmin / Intervals.icu. Both services are faked."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import requests

from engine.calibration import calibrate_athlete_from_activities, compute_hr_zones
from integrations import status
from integrations.watch_hr import refresh_watch_hr
from models import Activity
from tests.base import RunCoachTestCase
from web.components.settings import _heart_rate_line

TODAY = date(2027, 1, 1)


def source(values=None, *, configured=True, error=None):
    client = MagicMock()
    client.push_configured.return_value = configured
    client.is_configured.return_value = configured
    client.heart_rate_settings.return_value = values or {}
    client.heart_rate_settings.side_effect = error
    return client


def run(day: int, max_hr: float) -> Activity:
    d = TODAY - timedelta(days=day)
    return Activity(
        activity_id=f"r{day}", athlete_id="runner_a", source="sim", external_id=str(day),
        start_time=datetime(d.year, d.month, d.day, 18, 0), sport_type="Run",
        distance_m=6000, moving_time_sec=2400, elapsed_time_sec=2400, avg_hr=150, max_hr=max_hr,
    )


class WatchHeartRateTests(RunCoachTestCase):
    def athlete(self):
        return self.db.get_athlete("runner_a")  # 190 / 170, shadow mode

    def refresh(self, garmin=None, intervals=None, day: int = 0):
        athlete = self.athlete()
        changed = refresh_watch_hr(
            self.db, garmin or source(configured=False), intervals or source(configured=False),
            athlete, TODAY + timedelta(days=day),
        )
        return changed, athlete

    def logs(self) -> list[str]:
        return [r["message"] for r in self.db.list_actions(200) if r["component"] == "watch_hr"]

    def values(self):
        a = self.athlete()
        return a.hr_max, a.lthr

    def test_stores_values_and_zones_follow_also_in_shadow_mode(self):
        changed, athlete = self.refresh(source({"max_hr": 182, "lthr": 163}))
        self.assertTrue(changed)
        self.assertEqual((athlete.hr_max, athlete.lthr), (182, 163))
        self.assertEqual(self.values(), (182, 163))
        zones = compute_hr_zones(self.athlete())
        self.assertEqual((zones.z1_max, zones.z2_max, zones.z3_max, zones.z4_max, zones.z5_max), (132, 145, 153, 163, 182))
        self.assertEqual(self.logs(), ["Van je horloge: max. hartslag 190 → 182 (Garmin), omslagpunt 170 → 163 (Garmin)."])

    def test_once_a_day_and_logs_only_changes(self):
        garmin = source({"max_hr": 182, "lthr": 163})
        self.refresh(garmin)
        self.assertFalse(self.refresh(garmin)[0])
        self.assertEqual(garmin.heart_rate_settings.call_count, 1)
        self.assertFalse(self.refresh(garmin, day=1)[0])
        self.assertEqual(garmin.heart_rate_settings.call_count, 2)
        self.assertEqual(len(self.logs()), 1)

    def test_errors_missing_and_nonsense_keep_the_previous_value(self):
        self.refresh(source({"max_hr": 182, "lthr": 163}))
        bad = [
            source(error=RuntimeError("boom")),
            source({}),
            source({"max_hr": 250, "lthr": 90}),
            source({"max_hr": "x", "lthr": 200}),
            source({"max_hr": None, "lthr": 182}),
        ]
        for day, garmin in enumerate(bad, 1):
            self.assertFalse(self.refresh(garmin, day=day)[0])
            self.assertEqual(self.values(), (182, 163))
        self.assertEqual(len(self.logs()), 1)

    def test_max_below_the_stored_threshold_drops_that_threshold(self):
        self.refresh(source({"max_hr": 182, "lthr": 163}))
        self.refresh(source({"max_hr": 160}), day=1)
        self.assertNotIn("lthr", self.athlete().watch_hr)

    def test_garmin_goes_first_and_intervals_fills_the_gaps(self):
        garmin = source({"max_hr": 182})
        intervals = source({"max_hr": 195, "lthr": 163})
        self.refresh(garmin, intervals)
        a = self.athlete()
        self.assertEqual((a.hr_max, a.lthr), (182, 163))
        self.assertEqual((a.watch_hr["max_src"], a.watch_hr["lthr_src"]), ("garmin", "intervals"))
        # Garmin failing must not hand the max over to Intervals.icu, or it would flip back and forth
        self.refresh(source(error=RuntimeError("down")), intervals, day=1)
        self.assertEqual(self.values(), (182, 163))
        # Unlinked Garmin: Intervals.icu takes over
        self.refresh(source(configured=False), intervals, day=2)
        self.assertEqual(self.values(), (195, 163))

    def test_intervals_is_not_asked_when_garmin_has_both(self):
        intervals = source({"max_hr": 200, "lthr": 180})
        self.refresh(source({"max_hr": 182, "lthr": 163}), intervals)
        intervals.heart_rate_settings.assert_not_called()

    def test_rate_limit_pause_skips_without_using_up_the_day(self):
        status.fail("garmin_push", "runner_a", "HTTP 429", db=self.db)
        garmin = source({"max_hr": 182, "lthr": 163})
        self.assertFalse(self.refresh(garmin)[0])
        garmin.heart_rate_settings.assert_not_called()
        self.assertEqual(self.athlete().watch_hr, {})

    def test_calibration_keeps_watch_values_unless_two_runs_are_clearly_higher(self):
        self.refresh(source({"max_hr": 182, "lthr": 163}))
        cases = [
            ([run(2, 194)], 182),  # one peak: sensor spike
            ([run(2, 182), run(9, 182)], 182),  # not clearly higher
            ([run(2, 188), run(9, 186)], 186),
            ([run(2, 210), run(9, 205)], 194),  # capped at +12
        ]
        for runs, expected in cases:
            athlete = self.athlete()
            calibrate_athlete_from_activities(athlete, runs, TODAY)
            self.assertEqual((athlete.hr_max, athlete.lthr), (expected, 163))

    def test_raised_max_is_stable_over_days_and_noted_once(self):
        garmin = source({"max_hr": 182, "lthr": 163})
        self.refresh(garmin)
        runs = [run(2, 188), run(9, 186)]
        athlete = self.athlete()
        _, notes = calibrate_athlete_from_activities(athlete, runs, TODAY)
        self.assertEqual(len([n for n in notes if "HR max" in n]), 1)
        self.db.upsert_athlete(athlete)
        self.assertFalse(self.refresh(garmin, day=1)[0])
        athlete = self.athlete()
        self.assertEqual(athlete.hr_max, 186)
        _, notes = calibrate_athlete_from_activities(athlete, runs, TODAY)
        self.assertFalse([n for n in notes if "HR max" in n])
        self.assertIn("186 (uit je runs; Garmin zegt 182)", _heart_rate_line(athlete))

    def test_without_watch_values_behaviour_is_as_before(self):
        athlete = self.athlete()
        calibrate_athlete_from_activities(athlete, [run(2, 196)], TODAY)
        self.assertEqual(athlete.hr_max, 196)
        self.assertEqual(
            _heart_rate_line(self.athlete()),
            "Max. hartslag 190 (niet van je horloge) · omslagpunt 170 (niet van je horloge)",
        )

    def test_sync_replans_this_week_when_values_change_and_survives_errors(self):
        self.service.garmin.push_configured = lambda a: True
        self.service.watch.pull = lambda a: ([], 0)
        self.service.watch.push = lambda a, w: 0
        seen = []
        real = self.service.recalculate_plan

        def spy(*args, **kwargs):
            seen.append(kwargs["preserve_current_week"])
            return real(*args, **{**kwargs, "fetch_weather": False})

        self.service.recalculate_plan = spy
        with patch.object(self.service.garmin, "heart_rate_settings", return_value={"max_hr": 182, "lthr": 163}):
            self.service.sync_athlete("runner_a")
            self.service.sync_athlete("runner_a")
        self.assertEqual(seen, [False, True])
        self.assertEqual(self.values(), (182, 163))

        athlete = self.athlete()
        athlete.watch_hr["checked"] = "2000-01-01"
        self.db.upsert_athlete(athlete)
        with patch.object(self.service.garmin, "heart_rate_settings", side_effect=RuntimeError("down")):
            self.service.sync_athlete("runner_a")
        self.assertEqual(self.values(), (182, 163))

    def test_version_8_database_gets_the_column(self):
        with self.db.connect() as conn:
            conn.execute("ALTER TABLE athletes DROP COLUMN watch_hr_json")
            conn.execute("PRAGMA user_version = 8")
        type(self.db)(self.db_path)
        self.assertEqual(self.athlete().watch_hr, {})

    def test_garmin_client_prefers_running_settings(self):
        api = MagicMock()
        api.connectapi.return_value = [
            {"sport": "DEFAULT", "maxHeartRateUsed": 182, "lactateThresholdHeartRateUsed": 163},
            {"sport": "RUNNING", "maxHeartRateUsed": 186, "lactateThresholdHeartRateUsed": None},
            {"sport": "CYCLING", "maxHeartRateUsed": 170},
        ]
        client = self.service.garmin
        with patch.object(client, "_push_api", return_value=api), patch.object(client, "_save_tokens"):
            self.assertEqual(client.heart_rate_settings(self.athlete()), {"max_hr": 186, "lthr": 163})
        api.connectapi.assert_called_once_with("/biometric-service/heartRateZones")

    def test_intervals_client_reads_the_run_settings(self):
        athlete = self.athlete()
        athlete.intervals_athlete_id, athlete.intervals_api_key = "i1", "k"
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"sportSettings": [
            {"types": ["Ride"], "max_hr": 175, "lthr": 155},
            {"types": ["Run", "TrailRun"], "max_hr": 182, "lthr": 163},
        ]}
        with patch.object(self.service.intervals.session, "get", return_value=resp) as get:
            self.assertEqual(self.service.intervals.heart_rate_settings(athlete), {"max_hr": 182, "lthr": 163})
        self.assertTrue(get.call_args.args[0].endswith("/athlete/i1"))
        resp.status_code = 429
        resp.raise_for_status.side_effect = requests.HTTPError("HTTP 429")
        with patch.object(self.service.intervals.session, "get", return_value=resp):
            with self.assertRaises(requests.HTTPError):
                self.service.intervals.heart_rate_settings(athlete)
