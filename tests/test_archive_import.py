"""Settings page 'Importeren': Garmin and Strava archives, with synthetic files only."""

from __future__ import annotations

import io
import json
import struct
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote_plus, urlparse

from integrations import garmin_archive
from integrations.garmin_archive import ArchiveError, read_archive
from integrations.strava_archive import import_strava_upload
from models import Activity
from tests.test_web_actions import WebTestCase
from web.app import create_app
from web.components.system_status import render_system_status

EPOCH = datetime(1970, 1, 1)
START = datetime.combine(date.today() - timedelta(days=20), datetime.min.time()).replace(hour=18)  # local
UTC_OFFSET = timedelta(hours=2)
SUMMARY = "DI_CONNECT/DI-Connect-Fitness/someone_0_summarizedActivities.json"
UPLOADS = "DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_0-_Part1.zip"
SEMICIRCLES = 2**31 / 180.0


def ms(t: datetime) -> float:
    return (t - EPOCH).total_seconds() * 1000.0


def row(activity_id: int = 1001, start: datetime = START, **extra) -> dict:
    """10 km in 55 minutes, in the units of the export."""
    return {
        "activityId": activity_id, "name": "Avondrun", "activityType": "running",
        "startTimeLocal": ms(start), "startTimeGmt": ms(start - UTC_OFFSET), "beginTimestamp": int(ms(start - UTC_OFFSET)),
        "distance": 1000000.0, "duration": 3300000.0, "movingDuration": 3290000.0, "elapsedDuration": 3400000.0,
        "avgSpeed": 0.303, "avgHr": 150.0, "maxHr": 172.0, "elevationGain": 5300.0,
        "avgRunCadence": 84.0, "avgDoubleCadence": 168.0, **extra,
    }


def summary(*rows) -> bytes:
    return json.dumps([{"summarizedActivitiesExport": list(rows)}]).encode()


def zipped(files: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FitLibrary:
    """Stands in for the optional `fitdecode` package; each file made with `add` has its own messages."""

    def __init__(self) -> None:
        self.files: dict[bytes, list] = {}
        self.opened = 0
        self.module = ModuleType("fitdecode")
        self.module.FIT_FRAME_DATA = 4
        self.module.CrcCheck = SimpleNamespace(WARN=1)
        self.module.FitReader = self._reader

    def _reader(self, fh, check_crc=None):
        self.opened += 1
        ctx = MagicMock()
        ctx.__enter__.return_value = iter(self.files[fh.read()])  # KeyError for a broken file
        ctx.__exit__.return_value = False
        return ctx

    def add(self, *messages: tuple[str, dict]) -> bytes:
        data = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT" + str(len(self.files)).encode()
        self.files[data] = [
            SimpleNamespace(frame_type=4, name=name, get_value=lambda k, fallback=None, v=values: v.get(k, fallback))
            for name, values in messages
        ]
        return data

    def run(self, start: datetime = START, **session) -> bytes:
        utc = (start - UTC_OFFSET).replace(tzinfo=timezone.utc)
        return self.add(
            ("file_id", {"type": "activity"}),
            *[("record", {"timestamp": utc + timedelta(seconds=i), "position_lat": (52 + i * 2.5e-5) * SEMICIRCLES,
                          "position_long": 5 * SEMICIRCLES}) for i in range(100)],
            ("session", {"start_time": utc, "sport": "running", "sub_sport": "generic", "total_distance": 10000.0,
                         "total_timer_time": 3300.0, "total_elapsed_time": 3400.0, "avg_heart_rate": 150,
                         "avg_running_cadence": 84, "total_ascent": 53, **session}),
            ("activity", {"timestamp": utc, "local_timestamp": utc + UTC_OFFSET}),
        )

    def installed(self):
        return patch.dict(sys.modules, {"fitdecode": self.module})


class ArchiveTestCase(WebTestCase):
    def upload(self, *files: bytes, name: str = "archief.zip", client=None) -> str:
        """Upload to the Garmin card and return the outcome."""
        return self.act("import_garmin_archive", client, archive_file=[(io.BytesIO(f), name) for f in files])

    def runs(self) -> list[Activity]:
        return self.db.list_activities("runner_a", running_only=True)

    def keep_tracks(self) -> None:
        athlete = self.athlete()
        athlete.preferences.route_history = True
        self.db.upsert_athlete(athlete)

    def store(self, source: str, start: datetime = START, **values) -> None:
        self.db.upsert_activity(Activity(**{
            "activity_id": f"{source}-1", "athlete_id": "runner_a", "source": source, "external_id": "ext-1", "start_time": start,
            "sport_type": "Run", "distance_m": 10020.0, "moving_time_sec": 3240, "elapsed_time_sec": 3400, "perceived_effort": 7, **values}))


class GarminSummaryTests(ArchiveTestCase):
    def test_the_import_shows_on_systeemstatus(self) -> None:
        self.upload(zipped({SUMMARY: summary(row())}))
        last = self.db.last_sync_log("runner_a", "garmin_archive")
        self.assertIsNotNone(last["duration_ms"])
        self.assertIn("Garmin-archief importeren", render_system_status(self.service, "runner_a"))

    def test_units_and_fields(self) -> None:
        with patch.object(self.service.watch, "push") as push, patch.object(self.service, "recalculate_plan", wraps=self.service.recalculate_plan) as plan:
            self.assertIn("1 nieuwe run, 0 al bekend, 0 overgeslagen.", self.upload(zipped({SUMMARY: summary(row())})))
        plan.assert_called_once()
        push.assert_not_called()
        [a] = self.runs()
        self.assertEqual((a.activity_id, a.source, a.external_id, a.name), ("garmin-runner_a-1001", "garmin", "1001", "Avondrun"))
        self.assertEqual((a.distance_m, a.moving_time_sec, a.elapsed_time_sec, a.elevation_gain_m), (10000.0, 3290, 3400, 53.0))
        self.assertEqual((a.start_time, a.avg_hr, a.max_hr, a.avg_cadence), (START, 150.0, 172.0, 168.0))
        self.assertAlmostEqual(a.avg_pace_sec_per_km, 329.0)
        self.assertGreater(a.training_load, 20)

    def test_accepts_the_loose_json_files_and_several_parts(self) -> None:
        second = row(1002, START - timedelta(days=1))
        self.assertIn("2 nieuwe runs", self.upload(summary(row()), summary(second, row()), name="x_summarizedActivities.json"))
        self.assertIn("1 nieuwe run, 2 al bekend", self.upload(
            zipped({SUMMARY: summary(row(), second), SUMMARY.replace("_0_", "_301_"): summary(row(1003, START - timedelta(days=2)))})))

    def test_wrong_units_are_refused(self) -> None:
        wrong = {
            "distance in m": {"distance": 10000.0}, "distance in mm": {"distance": 10000000.0},
            "time in s": {"duration": 3300.0, "movingDuration": 3290.0, "elapsedDuration": 3400.0},
            "all in m and s": {"distance": 10000.0, "duration": 3300.0, "movingDuration": 3290.0, "elapsedDuration": 3400.0},
            "start in s": {"startTimeLocal": ms(START) / 1000}, "future": {"startTimeLocal": ms(START + timedelta(days=90))},
            "text": {"distance": "10 km", "duration": "55:00"}, "not a number": {"duration": float("nan")}, "huge": {"duration": 10**400},
        }
        for what, values in wrong.items():
            with self.subTest(what):
                self.assertIn("Er is niets geïmporteerd", self.upload(summary(row(**values))))
        self.assertEqual(self.runs(), [])

    def test_odd_rows_are_skipped_and_counted(self) -> None:
        good = [row(i, START - timedelta(days=i)) for i in range(1, 5)]
        text = self.upload(summary(*good, row(20, distance=10**9), "nonsense", {"name": "no id"}))
        self.assertIn("4 nieuwe runs, 0 al bekend, 3 overgeslagen (afstand, duur of datum klopt niet).", text)

    def test_odd_details_do_not_spoil_a_run(self) -> None:
        self.upload(summary(row(movingDuration=20000.0, elapsedDuration=None, avgHr=5, elevationGain=9e9, avgDoubleCadence=None)))
        [a] = self.runs()
        self.assertEqual((a.moving_time_sec, a.elapsed_time_sec, a.avg_hr, a.elevation_gain_m, a.avg_cadence), (3300, 3300, None, 0.0, 168.0))

    def test_other_sports_and_multisport_legs(self) -> None:
        text = self.upload(summary(
            row(), row(2, START - timedelta(days=1), activityType="cycling", distance=3000000.0),
            row(3, START - timedelta(days=2), activityType="treadmill_running", distance=None),
            row(4, START - timedelta(days=3), parentId=99)))
        self.assertIn("2 nieuwe runs", text)
        self.assertIn("Ook 1 andere activiteit", text)
        self.assertEqual(sorted(a.sport_type for a in self.db.list_activities("runner_a")), ["Ride", "Run", "VirtualRun"])


class DuplicateTests(ArchiveTestCase):
    KNOWN = "0 nieuwe runs, 1 al bekend"

    def test_same_archive_twice(self) -> None:
        self.upload(summary(row()))
        self.db.update_activity_rpe("runner_a", "garmin-runner_a-1001", 8)
        self.assertIn(self.KNOWN, self.upload(summary(row())))
        self.assertEqual([a.perceived_effort for a in self.runs()], [8])

    def test_run_from_the_garmin_api_keeps_its_details(self) -> None:
        self.store("garmin", external_id="1001", raw_json={"stream_trimp": 80})
        self.assertIn(self.KNOWN, self.upload(summary(row())))
        [a] = self.runs()
        self.assertEqual((a.raw_json, a.distance_m, a.perceived_effort), ({"stream_trimp": 80}, 10020.0, 7))

    def test_run_from_another_source(self) -> None:
        for source, start in (("intervals", START + timedelta(seconds=20)), ("strava", START), ("strava_archive", START - UTC_OFFSET)):
            with self.subTest(source):
                self.store(source, start)
                self.assertIn(self.KNOWN, self.upload(summary(row())))
                self.assertEqual([(a.source, a.perceived_effort) for a in self.runs()], [(source, 7)])
                with self.db.connect() as conn:
                    conn.execute("DELETE FROM activities")

    def test_different_runs_on_one_day_both_count(self) -> None:
        self.store("intervals", START - timedelta(hours=2))  # not a Strava file, so not a time zone difference
        self.store("strava", START + timedelta(seconds=30), external_id="short", activity_id="short", distance_m=500, moving_time_sec=180, elapsed_time_sec=180)
        self.assertIn("1 nieuwe run, 0 al bekend", self.upload(summary(row())))
        self.assertEqual(len(self.runs()), 3)

    def test_strava_file_after_the_garmin_archive(self) -> None:
        self.upload(summary(row()))
        at = (START - UTC_OFFSET).strftime("%Y-%m-%d %H:%M:%S")
        csv = f"Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance,Moving Time\n5,{at},Run,Run,3400,10.02,3180\n"
        self.assertEqual(import_strava_upload(self.db, self.athlete(), "activities.csv", csv.encode()), (0, 1))

    def test_later_sync_replaces_a_loose_fit_file(self) -> None:
        fit = FitLibrary()
        with fit.installed():
            self.assertIn("1 nieuwe run", self.upload(fit.run()))
            self.assertIn(self.KNOWN, self.upload(fit.run()))
        self.store("garmin", external_id="1001")
        self.assertEqual([a.external_id for a in self.runs()], ["1001"])


class FitFileTests(ArchiveTestCase):
    def test_single_file_and_zip_of_files(self) -> None:
        fit = FitLibrary()
        monitoring = fit.add(("file_id", {"type": "monitoring_b"}), ("session", {}))
        with fit.installed():
            self.assertIn("1 nieuwe run, 0 al bekend, 0 overgeslagen.", self.upload(fit.run(), name="run.fit"))
            [a] = self.runs()
            self.assertEqual((a.source, a.start_time, a.distance_m, a.moving_time_sec, a.avg_cadence, a.elevation_gain_m),
                             ("garmin_fit", START, 10000.0, 3300, 168.0, 53.0))
            nested = zipped({"b.fit": fit.run(START - timedelta(days=2), sub_sport="trail")})
            text = self.upload(zipped({"a.fit": fit.run(START - timedelta(days=1)), "m.fit": monitoring, "bad.fit": monitoring + b"?",
                                       "text.fit": b"PK no fit", "part.zip": nested, "broken.zip": b"PK"}))
        self.assertIn("2 nieuwe runs, 0 al bekend, 0 overgeslagen. 2 bestanden waren niet te lezen.", text)
        self.assertIn("TrailRun", [a.sport_type for a in self.runs()])
        self.assertEqual(self.db.list_run_track_ids("runner_a"), set())  # route history is off

    def test_without_the_optional_package(self) -> None:
        with patch.dict(sys.modules, {"fitdecode": None}):
            self.assertIn("kan geen .fit-bestanden lezen", self.upload(FitLibrary().run()))
            self.keep_tracks()
            text = self.upload(zipped({SUMMARY: summary(row())}))
        self.assertIn("1 nieuwe run", text)
        self.assertIn("GPS-sporen zijn niet gelezen", text)

    def test_tracks_only_with_route_history(self) -> None:
        fit = FitLibrary()
        archive = zipped({
            SUMMARY: summary(row(), row(1002, START - timedelta(days=1))),
            UPLOADS: zipped({"someone_77.fit": fit.run(START + timedelta(seconds=3)), "someone_78.fit": fit.run(START - timedelta(days=9))}),
        })
        with fit.installed():
            self.assertNotIn("GPS", self.upload(archive))
            self.assertEqual((fit.opened, self.db.list_run_tracks("runner_a")), (0, []))
            self.keep_tracks()
            self.assertIn("2 al bekend, 0 overgeslagen. 1 GPS-sporen opgeslagen.", self.upload(archive))
            [(day, path)] = self.db.list_run_tracks("runner_a")
            self.assertEqual((day, self.db.list_run_track_ids("runner_a")), (START.date(), {"1001"}))  # the id the API uses
            self.assertTrue(path)
            self.upload(fit.run(START - timedelta(days=3)))
        self.assertEqual(len(self.db.list_run_tracks("runner_a")), 2)

    def test_no_second_track_for_a_run_from_intervals(self) -> None:
        self.keep_tracks()
        self.store("intervals")
        self.db.save_run_track("runner_a", "ext-1", START.date(), "abc")
        fit = FitLibrary()
        with fit.installed():
            self.upload(zipped({SUMMARY: summary(row()), UPLOADS: zipped({"x_1.fit": fit.run()})}))
        self.assertEqual(self.db.list_run_track_ids("runner_a"), {"ext-1"})

    def test_history_switched_off_during_the_import(self) -> None:
        self.keep_tracks()
        fit = FitLibrary()

        def switch_off(*_args):
            athlete = self.athlete()
            athlete.preferences.route_history = False
            self.db.upsert_athlete(athlete)
            self.db.save_run_track("runner_a", "1001", START.date(), "abc")
            return ""

        with fit.installed(), patch.object(garmin_archive, "store_tracks", side_effect=switch_off):
            self.upload(summary(row()))
        self.assertEqual(self.db.list_run_track_ids("runner_a"), set())


class HostileFileTests(ArchiveTestCase):
    def test_broken_files_give_a_clear_message(self) -> None:
        good = zipped({SUMMARY: summary(*[row(i, START - timedelta(days=i)) for i in range(1, 9)])}, zipfile.ZIP_STORED)
        damaged = bytearray(good)
        damaged[200] ^= 0xFF  # checksum no longer matches
        cases = {
            "cut off": (good[: len(good) // 2], "beschadigd"), "checksum": (bytes(damaged), "beschadigd"),
            "json": (b'[{"summarizedActivitiesExport": [', "beschadigd"), "deep json": (b"[" * 100_000, "beschadigd"),
            "photo": (b"\xff\xd8\xff\xe0 photo", "Geen activiteiten gevonden"), "empty": (b"", "Geen activiteiten gevonden"),
            "other zip": (zipped({"activities.csv": b"a,b"}), "Geen activiteiten gevonden"), "no rows": (summary(), "Geen activiteiten gevonden"),
            "lzma": (zipped({SUMMARY: summary(row())}, zipfile.ZIP_LZMA), "beschadigd"),
        }
        with FitLibrary().installed():
            for what, (data, message) in cases.items():
                with self.subTest(what):
                    self.assertIn(message, self.upload(data))
        self.assertEqual(self.runs(), [])

    def test_password(self) -> None:
        data = bytearray(zipped({SUMMARY: summary(row())}))
        for magic, flags_at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            data[data.index(magic) + flags_at] |= 1
        self.assertIn("wachtwoord", self.upload(bytes(data)))

    def test_size_limits(self) -> None:
        bomb = zipped({SUMMARY: b"[" + b" " * 3_000_000})
        self.assertLess(len(bomb), 10_000)
        lying = bytearray(bomb)
        struct.pack_into("<I", lying, lying.index(b"PK\x01\x02") + 24, 10)  # says 10 bytes
        many = zipped({f"{i}.txt": b"" for i in range(30)} | {SUMMARY: summary(row())})
        with patch.object(garmin_archive, "MAX_ENTRY_BYTES", 1_000_000):
            self.assertIn("te groot", self.upload(bomb))
            self.assertNotIn("nieuwe", self.upload(bytes(lying)))
            self.assertIn("mag niet groter zijn", self.upload(b"[" + b" " * 1_000_001))
        with patch.object(garmin_archive, "MAX_TOTAL_BYTES", 2_000_000):
            self.assertIn("te groot", self.upload(bomb))
        with patch.object(garmin_archive, "MAX_ZIP_ENTRIES", 20):
            self.assertIn("te veel bestanden", self.upload(many))
        with patch.object(garmin_archive, "MAX_ZIP_DIRECTORY_BYTES", 1000):
            self.assertIn("te veel bestanden", self.upload(many))
        with patch.object(garmin_archive, "MAX_JSON_VALUES", 5):
            self.assertIn("te groot", self.upload(summary(row())))
        with patch.object(garmin_archive, "MAX_ACTIVITIES", 1):
            self.assertIn("te veel activiteiten", self.upload(summary(row(1), row(2))))
        self.assertEqual(self.runs(), [])

    def test_nested_zips(self) -> None:
        fit = FitLibrary()
        with fit.installed():
            deep = zipped({"b.zip": zipped({"c.zip": zipped({"run.fit": fit.run()})})})
            self.assertIn("Geen activiteiten gevonden", self.upload(deep))  # one level only
            bomb = zipped({f"{i}.zip": zipped({"x.fit": b" " * 900_000}) for i in range(5)})
            with patch.object(garmin_archive, "MAX_TOTAL_BYTES", 2_000_000):
                self.assertIn("te groot", self.upload(bomb))

    def test_names_in_the_archive_are_never_used_as_a_path(self) -> None:
        with patch("zipfile.ZipFile.extract", side_effect=AssertionError), patch("zipfile.ZipFile.extractall", side_effect=AssertionError):
            text = self.upload(zipped({"../../../outside_summarizedActivities.json": summary(row(name="<script>alert(1)</script>"))}))
        self.assertIn("1 nieuwe run", text)
        self.assertNotIn(b"<script>alert(1)", self.web.get("/?tab=recovery").data)

    def test_nothing_is_stored_when_one_part_is_broken(self) -> None:
        with self.assertRaises(ArchiveError):
            read_archive(self.service.garmin, self.athlete(), [io.BytesIO(summary(row())), io.BytesIO(b"[{")])


class PageTests(ArchiveTestCase):
    def test_page_and_history(self) -> None:
        page = self.web.get("/?tab=settings&section=import").get_data(as_text=True)
        imports = page.split('data-set-page="import"')[1].split("data-set-page=")[0]
        for text in ("/actions/import_garmin_archive", "/actions/import_strava_archive", "name='section' value='import'", 'data-max-mb="500"'):
            self.assertIn(text, imports)
        self.assertNotIn("Gratis", page)
        history = page.split('id="view-recovery"')[1].split('id="view-notifications"')[0]
        self.assertNotIn("import_strava_archive", history)
        self.assertIn("section=import", history)  # no runs yet
        self.add_run()
        history = self.web.get("/").get_data(as_text=True).split('id="view-recovery"')[1].split('id="view-notifications"')[0]
        self.assertNotIn("section=import", history)

    def test_returns_to_the_page_with_the_last_result(self) -> None:
        for action in ("import_garmin_archive", "import_strava_archive"):
            resp = self.web.post(f"/actions/{action}", data={"athlete_id": "runner_a", "section": "import"})
            query = parse_qs(urlparse(resp.headers["Location"]).query)
            self.assertEqual((query["tab"], query["section"][0]), (["settings"], "import"))
            self.assertIn("Geen bestand", query["msg"][0])
        self.upload(summary(row()))
        self.assertIn("1 nieuwe run, 0 al bekend", self.web.get("/?tab=settings&section=import").get_data(as_text=True))

    def test_access(self) -> None:
        data = {"athlete_id": "runner_a", "archive_file": (io.BytesIO(summary(row())), "x.json")}
        self.assertEqual(self.login("runner_b").post("/actions/import_garmin_archive", data=data).status_code, 403)
        data["archive_file"] = (io.BytesIO(summary(row())), "x.json")
        self.assertIn("/login", self.app.test_client().post("/actions/import_garmin_archive", data=data).headers["Location"])
        data["archive_file"] = (io.BytesIO(summary(row())), "x.json")
        self.assertEqual(self.web.post("/actions/import_garmin_archive", data=data, headers={"Origin": "https://attacker.example"}).status_code, 403)
        self.assertEqual(self.runs(), [])

    def test_upload_limits(self) -> None:
        self.app.config["MAX_CONTENT_LENGTH"] = 1000
        big = b"x" * 5000
        strava = self.web.post("/actions/import_strava_archive", data={"section": "import", "archive_file": (io.BytesIO(big), "a.csv")})
        self.assertEqual(strava.status_code, 303)
        self.assertIn("activities.csv", unquote_plus(strava.headers["Location"]))
        other = self.web.post("/actions/recalc", data={"section": "training", "x": (io.BytesIO(big), "a.bin")})
        self.assertEqual(other.status_code, 413)  # and not a crash while looking for the settings page
        self.assertIn("Geen activiteiten", self.upload(big))  # its own, higher limit
        with patch("web.routes.integrations.MAX_UPLOAD_BYTES", 2000):
            self.assertIn("summarizedActivities.json", self.upload(big))
        anonymous = self.app.test_client().post("/actions/import_garmin_archive", data={"archive_file": (io.BytesIO(big), "a.zip")})
        self.assertIn("/login", anonymous.headers["Location"])

    def test_server_accepts_the_upload_limit(self) -> None:
        with patch("web.server.serve") as serve, patch("web.server.RunCoachService", return_value=self.service):
            from web.server import run_server

            run_server(self.settings)
        self.assertGreater(serve.call_args.kwargs["max_request_body_size"], garmin_archive.MAX_UPLOAD_BYTES)

    def test_one_import_at_a_time_with_status(self) -> None:
        seen = []

        def second_try(*_args):
            seen.append(self.upload(summary(row())))
            seen.append(self.web.get("/?tab=settings&section=import").get_data(as_text=True))
            raise ValueError("internal detail")

        with patch.object(garmin_archive, "read_archive", side_effect=second_try), self.assertLogs("service", "ERROR"):
            self.assertEqual(self.upload(summary(row())), "Het bestand kon niet worden gelezen.")
        self.assertIn("Er loopt al een import", seen[0])
        self.assertIn("Bezig. Activiteiten lezen.", seen[1])
        self.assertIn("1 nieuwe run", self.upload(summary(row())))

    def test_interrupted_import_and_failing_plan(self) -> None:
        self.db.log_sync("garmin_archive", "busy", "Import gestart.", "runner_a")
        fresh = create_app(service=self.service).extensions["runcoach_state"].service
        self.assertIn("onderbroken", fresh.garmin_archive_status("runner_a")[1])
        with patch.object(self.service, "recalculate_plan", side_effect=RuntimeError("x")), self.assertLogs("service", "ERROR"):
            text = self.upload(summary(row()))
        self.assertIn("1 nieuwe run", text)
        self.assertIn("schema bijwerken lukte niet", text)
