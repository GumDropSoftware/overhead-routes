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
LEGS_HEADER = ["hex", "callsign", "origin", "destination", "takeoff", "landing", "bridged"]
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

    @staticmethod
    def restore(saved):
        r.ROOT, r.WORK, r.purge_latest = saved

    def write(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8") as f:
            f.write(text)

    def legs(self, day, rows):
        with gzip.open(r.day_path("legs", day, "csv.gz"), "wt", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(LEGS_HEADER)
            writer.writerows(rows)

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
        first = DAY - timedelta(days=6)
        self.legs(first, [
            # took off the day before the week and landed on its first day: it's in
            ["c060c9", "POE606", "KLGA", "CYYZ", ts(first, 0) - 600, ts(first, 1), "0"],
            ["a546c9", "RPA4544", "KORD", "KTUL", ts(first, 9), ts(first, 10), "0"],
            ["a546c9", "RPA4545", "KTUL", "KORD", ts(first, 11), ts(first, 12), "1"],  # bridged: out
            ["aa0001", "EJA123", "KTEB", "KPBI", ts(first, 12), ts(first, 15), "0"],  # not an airline: out
            ["~a1b2c", "DAL1", "KATL", "KBOS", ts(first, 12), ts(first, 14), "0"],  # not an ICAO address: out
        ])
        self.legs(DAY, [
            ["a546c9", "RPA4490", "KORD", "KMCI", ts(DAY, 16), ts(DAY, 17), "0"],
            ["a546c9", "RPA4367", "KDSM", "KORD", ts(DAY, 13), ts(DAY, 14), "0"],  # earlier, listed later
            ["0A12FF", "DAL2735", "KATL", "CA-1291", ts(DAY, 5), ts(DAY, 7), "0"],  # upper case hex
        ])
        self.open_legs(DAY, {
            "a546c9": {"origin": "KORD", "takeoff": ts(DAY, 23, 40), "callsigns": {"RPA04585": 80, "RPA4544": 3},
                       "bridged": False, "t": ts(DAY, 23, 59), "lat": 41.4, "lon": -76.7, "gs": 382.0},
            "84b3ff": {"origin": "RJBB", "takeoff": ts(DAY, 23, 30), "callsigns": {"DAL275": 50},
                       "bridged": True, "t": ts(DAY, 23, 59), "lat": 39.4, "lon": 139.6, "gs": 450.0},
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
            r.WEEK_HEADER, ["0a12ff", "DAL2735", "KATL", "CA-1291", str(ts(DAY, 5)), str(ts(DAY, 7))]])
        self.assertEqual(self.week_file(self.out, "01"), [r.WEEK_HEADER])  # business jet left out, file still there
        self.assertEqual(self.week_file(self.out, "2c"), [r.WEEK_HEADER])
        with open(os.path.join(self.out, "LICENSE-ODbL.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "the ODbL\n")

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
    def trace(icao, base, ground_after):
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
        return {"icao": icao, "timestamp": base, "trace": points}

    def test_landing_is_when_it_went_quiet_if_heard_on_the_ground_only_later(self):
        base = ts(DAY, 10)
        archive = os.path.join(self.tmp, "day.tar")
        with tarfile.open(archive, "w") as tar:
            for icao, ground_after in (("a1b2c3", 3 * 3600), ("a1b2c4", 60)):
                data = json.dumps(self.trace(icao, base, ground_after)).encode()
                member = tarfile.TarInfo(f"./traces/{icao[-2:]}/trace_full_{icao}.json")
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        r.process_day(DAY, source=archive)
        with gzip.open(r.day_path("legs", DAY, "csv.gz"), "rt", newline="") as f:
            legs = {leg["hex"]: leg for leg in csv.DictReader(f)}
        self.assertEqual(legs["a1b2c3"], {"hex": "a1b2c3", "callsign": "DAL123", "origin": "KAAA", "destination": "KBBB",
                                          "takeoff": str(base + 60), "landing": str(base + 1560), "bridged": "0"})
        self.assertEqual(legs["a1b2c4"]["landing"], str(base + 1620))


class PublishWeek(Sandbox):
    """publish_week end to end, against a bare repo standing in for GitHub."""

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


if __name__ == "__main__":
    unittest.main()
