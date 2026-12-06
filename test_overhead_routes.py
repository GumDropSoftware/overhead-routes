#!/usr/bin/env python3
"""Tests for overhead_routes.py. Standard library and git only; nothing reaches the network (the "remote" is a bare
repo in a temp folder and the jsDelivr purge is stubbed out).

  python3 -I test_overhead_routes.py
"""
import csv
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import overhead_routes as r  # noqa: E402

DAY = date(2026, 12, 4)
OLD_LEGS_HEADER = ["hex", "callsign", "origin", "destination", "takeoff", "landing", "bridged"]  # before "private"
LEGS_HEADER = OLD_LEGS_HEADER + ["private"]
# code, size, lat, lon, -, -, -, elevation, airline service: the airports the tests' flights use
AIRPORTS = {"KLGA": (40.7772, -73.8726), "CYYZ": (43.6772, -79.6306), "KORD": (41.9786, -87.9048),
            "KTUL": (36.1984, -95.8881), "KTEB": (40.8501, -74.0608, 0), "KPBI": (26.6832, -80.0956),
            "KATL": (33.6367, -84.4281), "KBOS": (42.3643, -71.0052), "KMCI": (39.2976, -94.7139),
            "KDSM": (41.5340, -93.6631), "CYEG": (53.3097, -113.5800), "RJBB": (34.4273, 135.2440),
            "KHPN": (41.0670, -73.7076), "KBNA": (36.1245, -86.6782), "KIND": (39.7173, -86.2944)}
SAVED_ENV = {}


def setUpModule():
    # The machine's own git config (identity, signing, hooks) must not leak into these repos.
    for key, value in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1")):
        SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = value


def tearDownModule():
    for key, value in SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def ts(day, hour, minute=0):
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc).timestamp())


def run_git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


class Sandbox(unittest.TestCase):
    """A checkout of its own: ROOT and WORK point into a temp folder for each test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "repo")
        for kind in ("legs", "open"):
            os.makedirs(os.path.join(self.root, "work", kind))
        saved = r.ROOT, r.WORK, r.purge_latest
        self.addCleanup(self.restore, saved)
        r.ROOT, r.WORK = self.root, os.path.join(self.root, "work")
        r.purge_latest = lambda: None
        self.write("airlines-allow.txt", "DAL\nPOE\nRPA\n")
        self.write("LICENSE-ODbL.txt", "the ODbL\n")
        self.write("airports.tsv", "".join(f"x\t{code}\tL\t{p[0]}\t{p[1]}\t\t\t\t0\t{p[2] if len(p) > 2 else 1}\n"
                                           for code, p in AIRPORTS.items()))

    @staticmethod
    def restore(saved):
        r.ROOT, r.WORK, r.purge_latest = saved

    def write(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8") as f:
            f.write(text)

    def legs(self, day, rows, header=LEGS_HEADER):
        with gzip.open(r.day_path("legs", day, "csv.gz"), "wt", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(row + ["0"] * (len(header) - len(row)) for row in rows)  # not private

    def open_legs(self, day, legs):
        with gzip.open(r.day_path("open", day, "json.gz"), "wt") as f:
            json.dump(legs, f)

    def week_file(self, out, xx):
        with open(os.path.join(out, "week", f"{xx}.csv"), encoding="utf-8", newline="") as f:
            return list(csv.reader(f))


class WeekDays(Sandbox):
    def test_last_seven_days_with_legs(self):
        for n in range(10):
            self.legs(DAY - timedelta(days=n), [])
        self.assertEqual(r.week_days(DAY), [DAY - timedelta(days=n) for n in range(6, -1, -1)])

    def test_a_missing_day_reaches_one_further_back(self):
        for n in (0, 1, 3, 4, 5, 6, 7, 8):
            self.legs(DAY - timedelta(days=n), [])
        days = r.week_days(DAY)
        self.assertEqual(len(days), 7)
        self.assertEqual(days[0], DAY - timedelta(days=7))
        self.assertNotIn(DAY - timedelta(days=2), days)

    def test_never_looks_back_more_than_two_weeks(self):
        self.legs(DAY, [])
        self.legs(DAY - timedelta(days=14), [])
        self.assertEqual(r.week_days(DAY), [DAY])

    def test_later_days_are_not_in_it(self):
        self.legs(DAY, [])
        self.legs(DAY + timedelta(days=1), [])
        self.assertEqual(r.week_days(DAY), [DAY])


class WeekFiles(Sandbox):
    def setUp(self):
        super().setUp()
        self.out = os.path.join(self.tmp, "out")
        # TWY: Solairus, managed private jets, on VRS's list. XYZ: an operator NOT_AIRLINES doesn't name.
        self.write("airlines-allow.txt", "DAL\nPOE\nRPA\nTWY\nXYZ\n")
        first = DAY - timedelta(days=6)
        self.legs(first, [
            # took off the day before the week and landed on its first day: it's in
            ["c060c9", "POE606", "KLGA", "CYYZ", ts(first, 0) - 600, ts(first, 1), "0"],
            ["a546c9", "RPA4544", "KORD", "KTUL", ts(first, 9), ts(first, 10), "0"],
            ["a546c9", "RPA4545", "KTUL", "KORD", ts(first, 11), ts(first, 12), "1"],  # bridged: out
            ["aa0001", "EJA123", "KTEB", "KPBI", ts(first, 12), ts(first, 15), "0"],  # not on the allowlist: out
            ["~a1b2c", "DAL1", "KATL", "KBOS", ts(first, 12), ts(first, 14), "0"],  # not an ICAO address: out
            ["a5ae0c", "TWY412", "KTEB", "KPBI", ts(first, 12), ts(first, 15), "0"],  # a business jet: out
            # each plane flying under its own callsign, somewhere new each time: on-demand, out
            ["a00001", "XYZ1", "KTEB", "KPBI", ts(first, 8), ts(first, 11), "0"],
            ["a00001", "XYZ1", "KPBI", "KHPN", ts(first, 13), ts(first, 16), "0"],
            ["a00001", "XYZ1", "KHPN", "KBOS", ts(first, 18), ts(first, 19), "0"],
        ], header=OLD_LEGS_HEADER)  # written before legs had "private"
        self.legs(DAY, [
            ["a546c9", "RPA4490", "KORD", "KMCI", ts(DAY, 16), ts(DAY, 17), "0", "0"],
            ["a546c9", "RPA4367", "KDSM", "KORD", ts(DAY, 13), ts(DAY, 14), "0", "0"],  # earlier, listed later
            ["a546c9", "RPA4400", "KORD", "KBOS", ts(DAY, 2), ts(DAY, 2, 1), "0", "0"],  # 750 nm in a minute: out
            ["c060c9", "POE607", "CYYZ", "KLGA", ts(DAY, 1), ts(DAY, 9), "0", "0"],  # 310 nm in 8 hours: out
            ["0A12FF", "DAL2735", "KATL", "CA-1291", ts(DAY, 5), ts(DAY, 9), "0", "0"],  # upper case hex, old code
            ["a100c9", "DAL400", "KATL", "KBOS", ts(DAY, 5), ts(DAY, 7), "0", "1"],  # the owner asked for privacy
        ])
        self.open_legs(DAY, {
            "a546c9": {"origin": "KORD", "takeoff": ts(DAY, 23, 40), "callsigns": {"RPA04585": 80, "RPA4544": 3},
                       "bridged": False, "private": False, "t": ts(DAY, 23, 59), "lat": 41.4, "lon": -76.7, "gs": 382.0},
            "84b3ff": {"origin": "RJBB", "takeoff": ts(DAY, 23, 30), "callsigns": {"DAL275": 50},
                       "bridged": True, "t": ts(DAY, 23, 59), "lat": 39.4, "lon": 139.6, "gs": 450.0},
            "a101c9": {"origin": "KATL", "takeoff": ts(DAY, 23), "callsigns": {"DAL500": 50}, "bridged": False,
                       "private": True, "t": ts(DAY, 23, 59), "lat": 39.4, "lon": -80.6, "gs": 450.0},
            "a5aec9": {"origin": "KTEB", "takeoff": ts(DAY, 23), "callsigns": {"TWY500": 50}, "bridged": False,
                       "t": ts(DAY, 23, 59), "lat": 39.4, "lon": -80.6, "gs": 450.0},
        })

    def test_week_of_flights(self):
        week = r.write_week(DAY, self.out)
        self.assertEqual(week, {"from": (DAY - timedelta(days=6)).isoformat(), "to": DAY.isoformat()})
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "week"))), [f"{n:02x}.csv" for n in range(256)])
        self.assertEqual(sorted(os.listdir(self.out)), ["LICENSE-ODbL.txt", "README.md", "week"])
        first = DAY - timedelta(days=6)
        self.assertEqual(self.week_file(self.out, "c9"), [
            r.WEEK_HEADER,
            ["a546c9", "RPA4544", "KORD", "KTUL", str(ts(first, 9)), str(ts(first, 10))],
            ["a546c9", "RPA4367", "KDSM", "KORD", str(ts(DAY, 13)), str(ts(DAY, 14))],
            ["a546c9", "RPA4490", "KORD", "KMCI", str(ts(DAY, 16)), str(ts(DAY, 17))],
            # in the air when the data ends: no destination or landing, callsign in standing data's form
            ["a546c9", "RPA4585", "KORD", "", str(ts(DAY, 23, 40)), ""],
            ["c060c9", "POE606", "KLGA", "CYYZ", str(ts(first, 0) - 600), str(ts(first, 1))],
        ])
        self.assertEqual(self.week_file(self.out, "ff"), [
            r.WEEK_HEADER, ["0a12ff", "DAL2735", "KATL", "CYEG", str(ts(DAY, 5)), str(ts(DAY, 9))]])
        for xx in ("01", "2c", "0c"):  # left out, the file still there
            self.assertEqual(self.week_file(self.out, xx), [r.WEEK_HEADER])
        with open(os.path.join(self.out, "LICENSE-ODbL.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "the ODbL\n")

    def test_what_is_left_out(self):
        rows, counts, flagged = r.week_rows(r.week_days(DAY), r.load_allowlist())
        self.assertEqual(flagged, ["XYZ"])
        self.assertEqual({row[1][:3] for row in rows}, {"DAL", "POE", "RPA"})
        self.assertEqual(counts["not airlines (business, medical, state), left out"], 2)  # TWY412, TWY500
        self.assertEqual(counts["owner asked for privacy, left out"], 2)  # DAL400, DAL500
        self.assertEqual(counts["on-demand operators' flights, left out"], 3)
        self.assertEqual(counts["times impossible for the distance, left out"], 2)
        self.assertEqual(counts["ocean crossings, left out"], 2)
        self.assertEqual(counts["not on the allowlist, left out"], 2)
        self.assertEqual(counts["in the air at the end"], 1)
        self.assertEqual(counts["flights"], 6)

    def test_not_airlines_are_on_the_allowlist_they_guard(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(r.__file__)), "airlines-allow.txt")) as f:
            allow = {line.strip() for line in f if line.strip()}
        for code in ("ASP", "TWY", "MMD", "LJY", "ABP", "ADN", "FXT", "PWA", "LWG", "ABF", "CAT", "OPT", "GPD"):
            self.assertIn(code, r.NOT_AIRLINES)
        self.assertEqual(sorted(r.NOT_AIRLINES - allow), [])
        self.assertFalse(r.NOT_AIRLINES & {"AAL", "DAL", "UAL", "SWA", "RPA", "SKW", "FDX", "UPS", "JSX", "BAW"})

    def test_never_into_the_checkout(self):
        with self.assertRaises(SystemExit):
            r.write_week(DAY, self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, "week")))

    def test_old_files_are_replaced(self):
        os.makedirs(os.path.join(self.out, "week"))
        self.write_stale = os.path.join(self.out, "week", "stale.csv")
        open(self.write_stale, "w").close()
        r.write_week(DAY, self.out)
        self.assertFalse(os.path.exists(self.write_stale))

    def test_no_legs_for_the_day_writes_nothing(self):
        with self.assertRaises(SystemExit):
            r.write_week(DAY + timedelta(days=1), self.out)
        self.assertFalse(os.path.exists(os.path.join(self.out, "week")))

    def test_no_open_file_still_writes_the_week(self):
        os.remove(r.day_path("open", DAY, "json.gz"))
        r.write_week(DAY, self.out)
        self.assertEqual(len(self.week_file(self.out, "c9")), 5)


class OnDemand(unittest.TestCase):
    FIELDS = {"A": (0, 0, True), "B": (0, 1, True), "C": (1, 0, True), "F": (1, 1, False)}

    def test_an_airline_flying_its_routes_daily_stays(self):
        rows = [("aaaaaa", f"AAA{n}", "A", "B", "1", "2") for n in (1, 2)] * 5
        self.assertEqual(r.on_demand(rows, self.FIELDS), set())

    def test_a_charter_airline_with_a_number_per_flight_stays(self):
        rows = [("aaaaaa", f"CHA{n}", "A", place, "1", "2") for n, place in enumerate("BCBCBCBC")]
        rows += [("aaaaaa", f"CHA{n}", "A", "B", "1", "2") for n in range(10, 20)]
        self.assertEqual(r.on_demand(rows, self.FIELDS), set())

    def test_tail_callsigns_going_somewhere_new_each_time_are_out(self):
        rows = [("aaaaaa", "JET1", "A", "B", "1", "2"), ("aaaaaa", "JET1", "B", "C", "1", "2"),
                ("bbbbbb", "JET2", "C", "A", "1", "2"), ("bbbbbb", "JET2", "A", "C", "1", "2")]
        self.assertEqual(r.on_demand(rows, self.FIELDS), {"JET"})

    def test_trips_to_fields_without_airline_service_are_out(self):
        rows = [("aaaaaa", f"JET{n}", "A", "F", "1", "2") for n in range(3)]
        rows += [("aaaaaa", "JET9", "F", place, "1", "2") for place in "BC"]
        self.assertEqual(r.on_demand(rows, self.FIELDS), {"JET"})

    def test_flights_in_the_air_dont_count(self):
        rows = [("aaaaaa", "JET1", "A", "", "1", ""), ("aaaaaa", "JET1", "B", "", "1", "")]
        self.assertEqual(r.on_demand(rows, self.FIELDS), set())


class Table(Sandbox):
    def test_latest_json_keeps_the_week_it_names(self):
        self.legs(DAY, [["a546c9", "RPA4490", "KORD", "KMCI", ts(DAY, 16), ts(DAY, 17), "0"]])
        week = {"commit": "a" * 40, "from": "2026-11-27", "to": "2026-12-03"}
        r.write_json(os.path.join(self.root, "latest.json"), {"date": "2026-12-03", "commit": "b" * 40,
                                                              "caution": None, "week": week})
        r.write_table(DAY, out=self.root)
        latest = r.read_json(os.path.join(self.root, "latest.json"))
        self.assertEqual(latest, {"date": "2026-12-04", "commit": None, "caution": None, "week": week})
        self.assertEqual(list(latest), ["date", "commit", "caution", "week"])

    def test_latest_json_without_a_week_stays_as_it_was(self):
        self.legs(DAY, [])
        r.write_table(DAY, out=self.root)
        self.assertEqual(list(r.read_json(os.path.join(self.root, "latest.json"))), ["date", "commit", "caution"])


class Renamed(Sandbox):
    """Fields phones see under another code: the table and the grade read old legs under the new code too."""

    def test_the_table_names_the_field_phones_know(self):
        self.legs(DAY, [
            ["c00001", "JZA117", "CA-1291", "CYVR", ts(DAY, 14), ts(DAY, 15, 30), "0"],  # Edmonton's old duplicate
            ["0d0001", "AMX596", "MX-2118", "MMUN", ts(DAY, 12), ts(DAY, 14), "0"],  # the base on NLU's field
            ["0d0002", "AMX597", "MMSM", "MX-2118", ts(DAY, 15), ts(DAY, 15, 5), "0"],  # one field: no flight
        ])
        r.write_table(DAY, out=self.root)

        def rows(airline):
            with open(os.path.join(self.root, "routes", airline[0], f"{airline}.csv"), encoding="utf-8") as f:
                return [row[:3] for row in list(csv.reader(f))[1:]]
        self.assertEqual(rows("JZA"), [["JZA117", "CYEG", "CYVR"]])
        self.assertEqual(rows("AMX"), [["AMX596", "MMSM", "MMUN"]])

    def test_old_legs_grade_tonights_flights_under_the_new_code(self):
        for n in (1, 2, 3):
            self.legs(DAY - timedelta(days=n), [["c00001", "JZA117", "CA-1291", "CYVR", ts(DAY - timedelta(days=n), 14),
                                                 ts(DAY - timedelta(days=n), 15, 30), "0"]])
        self.legs(DAY, [["c00001", "JZA117", "CYEG", "CYVR", ts(DAY, 14), ts(DAY, 15, 30), "0"]])
        graded = r.grade(DAY)
        self.assertEqual((graded["answered"], graded["right (most days)"], graded.get("missing", 0)), (1, 1, 0))


class Prune(Sandbox):
    def test_keeps_at_least_two_weeks_of_legs(self):
        for n in range(40):
            self.legs(DAY - timedelta(days=n), [])
        r.prune(DAY, keep_days=3)
        kept = sorted(name for name in os.listdir(os.path.join(r.WORK, "legs")))
        self.assertEqual(kept[0], f"{DAY - timedelta(days=15)}.csv.gz")
        r.prune(DAY)
        kept = sorted(name for name in os.listdir(os.path.join(r.WORK, "legs")))
        self.assertGreaterEqual(len(kept), 8)
        self.assertEqual(kept[0], f"{DAY - timedelta(days=15)}.csv.gz")


class Landing(Sandbox):
    """process_day on a two-plane archive made up here."""

    def setUp(self):
        super().setUp()
        # name, code, size, lat, lon, -, -, -, elevation, scheduled
        self.write("airports.tsv", "x\tKAAA\tL\t40.0\t-90.0\t\t\t\t0\t1\nx\tKBBB\tL\t41.0\t-88.0\t\t\t\t0\t1\n")

    @staticmethod
    def trace(icao, base, ground_after, flags=0):
        details = {"flight": "DAL0123 ", "category": "A3"}
        points = [
            [0, 40.0, -90.0, "ground", 0, 45, 0, None, details],
            [60, 40.001, -89.999, 500, 150, 60, 0, 1500, details],
            [300, 40.3, -89.4, 10000, 300, 60, 0, 2000, details],
            [900, 40.6, -88.8, 20000, 420, 60, 0, 0, details],
            [1500, 40.95, -88.05, 3000, 200, 45, 0, -1500, details],
            [1560, 40.99, -88.01, 1000, 150, 45, 0, -800, details],
            [1560 + ground_after, 41.0, -88.0, "ground", 10, 45, 0, None, details],
        ]
        return {"icao": icao, "timestamp": base, "trace": points, "dbFlags": flags}

    def test_landing_is_when_it_went_quiet_if_heard_on_the_ground_only_later(self):
        base = ts(DAY, 10)
        archive = os.path.join(self.tmp, "day.tar")
        with tarfile.open(archive, "w") as tar:
            for icao, ground_after, flags in (("a1b2c3", 3 * 3600, 0), ("a1b2c4", 60, 0), ("a1b2c5", 60, 8),
                                              ("a1b2c6", 60, 1)):
                data = json.dumps(self.trace(icao, base, ground_after, flags)).encode()
                member = tarfile.TarInfo(f"./traces/{icao[-2:]}/trace_full_{icao}.json")
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        r.process_day(DAY, source=archive)
        with gzip.open(r.day_path("legs", DAY, "csv.gz"), "rt", newline="") as f:
            legs = {leg["hex"]: leg for leg in csv.DictReader(f)}
        self.assertEqual(legs["a1b2c3"], {"hex": "a1b2c3", "callsign": "DAL123", "origin": "KAAA", "destination": "KBBB",
                                          "takeoff": str(base + 60), "landing": str(base + 1560), "bridged": "0",
                                          "private": "0"})
        self.assertEqual(legs["a1b2c4"]["landing"], str(base + 1620))
        self.assertEqual(legs["a1b2c5"]["private"], "1")  # LADD
        self.assertNotIn("a1b2c6", legs)  # military


class Remote(Sandbox):
    """A bare repo standing in for GitHub, with the route list of DAY published to it."""

    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.tmp, "remote.git")
        run_git("init", "-q", "--bare", self.remote)
        git = lambda *args: run_git("-C", self.root, *args)  # noqa: E731
        git("init", "-q")
        git("config", "user.name", "Route Publisher")
        git("config", "user.email", "publisher@example.invalid")
        self.write(".gitignore", "work/\n")
        self.publish_routes(DAY, first=True)
        git("remote", "add", "origin", self.remote)
        git("push", "-q", "origin", "HEAD:main")
        for n in range(7):
            day = DAY - timedelta(days=n)
            self.legs(day, [["a546c9", "RPA4490", "KORD", "KMCI", ts(day, 16), ts(day, 17), "0"]])
        self.open_legs(DAY, {})

    def publish_routes(self, day, first=False):
        """What publish() leaves: latest.json for `day` naming a routes commit, pushed."""
        path = os.path.join(self.root, "latest.json")
        latest = r.read_json(path) or {}
        latest.update({"date": day.isoformat(), "commit": "c" * 40, "caution": None})
        r.write_json(path, latest)
        run_git("-C", self.root, "add", "-A", ".")
        run_git("-C", self.root, "commit", "-q", "-m", f"latest.json: {day}")
        if not first:
            run_git("-C", self.root, "push", "-q", "origin", "HEAD:main")

    def remote_git(self, *args):
        return run_git(f"--git-dir={self.remote}", *args)

    def remote_latest(self):
        return json.loads(self.remote_git("show", "main:latest.json"))


class PublishWeek(Remote):
    """publish_week end to end."""

    def test_publishes_one_parentless_commit_and_names_it(self):
        r.publish_week(DAY)
        commit = self.remote_git("rev-parse", "refs/heads/week")
        self.assertEqual(self.remote_git("rev-list", "--parents", "-n", "1", commit), commit)  # no parent
        self.assertEqual(self.remote_latest(), {
            "date": "2026-12-04", "commit": "c" * 40, "caution": None,
            "week": {"commit": commit, "from": "2026-11-28", "to": "2026-12-04"}})
        names = self.remote_git("ls-tree", "-r", "--name-only", commit).splitlines()
        self.assertEqual(names, ["LICENSE-ODbL.txt", "README.md"] + [f"week/{n:02x}.csv" for n in range(256)])
        self.assertEqual(self.remote_git("show", f"{commit}:week/c9.csv").splitlines()[0],
                         "hex,callsign,origin,destination,takeoff,landing")
        self.assertEqual(self.remote_git("log", "-1", "--date=raw", "--format=%an <%ae>|%cn <%ce>|%ad|%cd|%s", commit),
                         "Route Publisher <publisher@example.invalid>|Route Publisher <publisher@example.invalid>|"
                         "1796428800 +0000|1796428800 +0000|Flights of 2026-11-28 to 2026-12-04")
        self.assertEqual(self.remote_git("log", "-1", "--format=%s", "main"), "latest.json: week 2026-11-28 to 2026-12-04")
        with self.assertRaises(subprocess.CalledProcessError):  # never in the checkout's own history
            run_git("-C", self.root, "cat-file", "-e", commit)
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote_git("rev-parse", "--verify", "-q", "refs/heads/week-previous")
        self.assertEqual(run_git("-C", self.root, "status", "--porcelain"), "")

    def test_running_again_changes_nothing(self):
        r.publish_week(DAY)
        main, week = self.remote_git("rev-parse", "main"), self.remote_git("rev-parse", "refs/heads/week")
        r.publish_week(DAY)
        self.assertEqual(self.remote_git("rev-parse", "main"), main)
        self.assertEqual(self.remote_git("rev-parse", "refs/heads/week"), week)

    def test_next_nights_keep_last_nights_week_reachable_and_only_two_here(self):
        r.publish_week(DAY)
        first = self.remote_git("rev-parse", "refs/heads/week")
        for n in (1, 2):
            day = DAY + timedelta(days=n)
            self.legs(day, [["a546c9", "RPA4482", "KORD", "KBNA", ts(day, 21), ts(day, 22), "0"]])
            self.publish_routes(day)
            r.publish_week(day)
            if n == 1:
                second = self.remote_git("rev-parse", "refs/heads/week")
                self.assertEqual(self.remote_git("rev-parse", "refs/heads/week-previous"), first)
                self.assertEqual(self.remote_latest()["week"], {"commit": second, "from": "2026-11-29", "to": "2026-12-05"})
        third = self.remote_git("rev-parse", "refs/heads/week")
        self.assertEqual(self.remote_git("rev-parse", "refs/heads/week-previous"), second)
        self.assertEqual(len({first, second, third}), 3)
        self.assertTrue(r.has_week_object(second) and r.has_week_object(third))
        self.assertFalse(r.has_week_object(first))  # pruned from work/week.git
        self.assertEqual(self.remote_latest()["date"], "2026-12-06")

    def test_a_lost_week_repo_fetches_the_published_week_back(self):
        r.publish_week(DAY)
        first = self.remote_git("rev-parse", "refs/heads/week")
        shutil.rmtree(os.path.join(r.WORK, "week.git"))
        day = DAY + timedelta(days=1)
        self.legs(day, [])
        self.publish_routes(day)
        r.publish_week(day)
        self.assertEqual(self.remote_git("rev-parse", "refs/heads/week-previous"), first)

    def test_a_failed_push_leaves_main_and_latest_json_alone(self):
        run_git("-C", self.root, "remote", "set-url", "origin", os.path.join(self.tmp, "nowhere.git"))
        before = r.read_json(os.path.join(self.root, "latest.json"))
        head = run_git("-C", self.root, "rev-parse", "HEAD")
        with self.assertRaises(SystemExit) as failure:
            r.publish_week_after_routes(DAY)
        self.assertIn("route list is published", str(failure.exception))
        self.assertEqual(r.read_json(os.path.join(self.root, "latest.json")), before)
        self.assertEqual(run_git("-C", self.root, "rev-parse", "HEAD"), head)

    def test_refuses_before_the_routes_are_out(self):
        with self.assertRaises(SystemExit):
            r.publish_week(DAY + timedelta(days=1))
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote_git("rev-parse", "--verify", "-q", "refs/heads/week")

    def test_week_due(self):
        self.assertTrue(r.week_due({"date": "2026-12-04"}, DAY))
        self.assertTrue(r.week_due({"week": {"to": "2026-12-03"}}, DAY))
        self.assertFalse(r.week_due({"week": {"to": "2026-12-04"}}, DAY))
        self.assertFalse(r.week_due({}, DAY + timedelta(days=1)))  # no legs for it

    def test_a_week_named_but_never_committed_is_committed_next_time(self):
        out = os.path.join(r.WORK, "week-out")
        week = r.write_week(DAY, out)
        commit = r.commit_week(out, week)
        path = os.path.join(self.root, "latest.json")
        r.write_json(path, {**r.read_json(path), "week": {"commit": commit, **week}})  # the run died here
        self.assertTrue(r.week_due(r.committed_latest(), DAY))
        r.publish_week(DAY)
        self.assertEqual(self.remote_latest()["week"], {"commit": commit, **week})
        self.assertEqual(run_git("-C", self.root, "status", "--porcelain"), "")


class Nightly(Remote):
    """nightly() itself: the order of its steps, the retry and the purge. Nothing to download: the legs are there."""

    def setUp(self):
        super().setUp()
        self.legs(DAY - timedelta(days=7), [])
        self.write("stats.json", "{}\n")
        self.publish_routes(DAY - timedelta(days=1))  # last night's routes are what's out
        saved = r.process_day, r.cdn_latest
        self.addCleanup(self.restore_stubs, saved)
        self.purges, self.cdn = 0, None
        r.process_day = self.no_download
        r.purge_latest = self.purge
        r.cdn_latest = lambda: self.cdn

    @staticmethod
    def restore_stubs(saved):
        r.process_day, r.cdn_latest = saved

    @staticmethod
    def no_download(day, source=None):
        raise AssertionError(f"process_day({day}) called: its legs are there")

    def purge(self):
        self.purges += 1

    def subjects(self):
        return self.remote_git("log", "--format=%s", "main").splitlines()

    def test_routes_then_the_week_then_one_purge(self):
        r.nightly(DAY)
        subjects = self.subjects()
        self.assertEqual(subjects[:3], ["latest.json: week 2026-11-28 to 2026-12-04", "latest.json: 2026-12-04",
                                        "Routes for 2026-12-04"])
        self.assertEqual(self.purges, 1)
        latest = self.remote_latest()
        self.assertEqual(latest["week"]["commit"], self.remote_git("rev-parse", "refs/heads/week"))
        self.assertEqual(run_git("-C", self.root, "status", "--porcelain"), "")
        # The day's later runs: nothing to publish; they purge only if jsDelivr still serves an older latest.json.
        self.cdn = latest
        r.nightly(DAY)
        self.assertEqual(self.purges, 1)
        self.cdn = {**latest, "week": None}
        r.nightly(DAY)
        self.assertEqual(self.purges, 2)
        self.assertEqual(self.subjects(), subjects)

    def test_a_failed_week_leaves_the_routes_out_and_the_next_run_retries_it(self):
        hook = os.path.join(self.remote, "hooks", "pre-receive")
        with open(hook, "w") as f:
            f.write('#!/bin/sh\nwhile read old new ref; do [ "$ref" = refs/heads/week ] && exit 1; done\nexit 0\n')
        os.chmod(hook, 0o755)
        with self.assertRaises(SystemExit) as failure:
            r.nightly(DAY)
        self.assertIn("route list is published", str(failure.exception))
        self.assertEqual(self.subjects()[:2], ["latest.json: 2026-12-04", "Routes for 2026-12-04"])
        self.assertNotIn("week", self.remote_latest())
        self.assertEqual(self.purges, 1)  # the routes still get theirs
        os.remove(hook)
        r.nightly(DAY)
        self.assertEqual(self.subjects()[0], "latest.json: week 2026-11-28 to 2026-12-04")
        self.assertEqual(self.purges, 2)


if __name__ == "__main__":
    unittest.main()
