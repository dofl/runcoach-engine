"""GPS history import from Intervals.icu. No request leaves the machine."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

from models import Activity
from tests.base import RunCoachTestCase


def reply(data=None, status: int = 200) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = data
    return resp


class IntervalsGpsImportTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.icu = self.service.intervals
        self.icu.session = MagicMock()
        self.athlete = self.db.get_athlete("runner_b")
        self.athlete.intervals_athlete_id, self.athlete.intervals_api_key = "i1", "k"
        self.db.upsert_athlete(self.athlete)

    def add_run(self, ext_id: str, days_ago: int = 0) -> None:
        self.db.upsert_activity(Activity(
            activity_id=ext_id, athlete_id="runner_b", source="intervals", external_id=ext_id,
            start_time=datetime.now() - timedelta(days=days_ago), sport_type="Run",
            distance_m=5000, moving_time_sec=1800, elapsed_time_sec=1800))

    def test_server_errors_are_retried_by_the_next_import(self) -> None:
        for ext_id, days_ago in (("a", 0), ("b", 1), ("old", 100)):
            self.add_run(ext_id, days_ago)
        ok = reply([{"type": "latlng", "data": [52 + i / 1e4 for i in range(200)], "data2": [5.0] * 200}])

        def answer(*codes):
            self.icu.session.get.side_effect = [ok if c == 200 else reply(status=c) for c in codes]
            return self.icu.import_run_tracks(self.athlete, days_back=45)

        self.assertEqual(answer(500, 503), (0, 2))
        self.assertEqual(answer(401), (0, 2))
        self.assertEqual(answer(200, 404), (2, 0))  # 404 = no GPS, done
        self.assertEqual(len(self.db.list_run_tracks("runner_b")), 1)

    def test_gps_formats(self) -> None:
        run = {"type": "Run", "distance": 5000, "moving_time": 800, "start_date_local": f"{date.today()}T08:00:00"}
        self.icu.session.get.return_value = reply([{**run, "id": x} for x in ("pairs", "dict")])
        self.icu.pull_activities(self.athlete)
        pts = [[52 + i / 1e4, 5.0] for i in range(100)]
        data = {"pairs": [{"type": "latlng", "data": pts}], "dict": {"latlng": pts}}
        self.icu.session.get.side_effect = lambda url, **_: reply(data[url.split("/")[-2]])
        self.assertEqual(self.icu.import_run_tracks(self.athlete), (2, 0))
        self.assertEqual(len(self.db.list_run_tracks("runner_b")), 2)
