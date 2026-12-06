#!/usr/bin/env python3
"""Overhead's route list: where airline flights actually went, built each night from adsb.lol's public history.

  overhead_routes.py nightly [YYYY-MM-DD]  what the Pi runs: catch up, grade, write and publish yesterday's table, then
                                       each plane's week of flights
  overhead_routes.py airlines          refresh airlines-allow.txt (the operators VRS lists routes for: scheduled airlines)
  overhead_routes.py day YYYY-MM-DD    stream that day's archive from GitHub into work/legs/YYYY-MM-DD.csv.gz
  overhead_routes.py table YYYY-MM-DD [dir]  write routes/ and latest.json from the 7 days ending that day
  overhead_routes.py week YYYY-MM-DD [dir]   write week/ (each plane's flights of the 7 days ending that day) into dir,
                                       work/week-out by default; publishes nothing
  overhead_routes.py traces YYYY-MM-DD dir   save that day's track files for the planes in its flights (lab replays)
  overhead_routes.py grade YYYY-MM-DD  score the table of the 7 days before against that day's real flights

Standard library only, so it runs on a Raspberry Pi as is. Memory stays flat: the archive is read as a stream, one
plane's day at a time, and only the flights found are kept. Nothing is written to disk but the results.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import math
import os
import re
import resource
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, "work")
WINDOW = 7
DAY = 86400
# A day of a busy airliner is ~100 KB. 4d223c on 2026-10-17 was 335 MB, more than the job's 2 GB address space can parse.
MAX_TRACE_BYTES = 32_000_000
UA = {"User-Agent": "overhead-routes (+https://ota-drop.vercel.app/apps/overhead/)"}


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


def peak_mb():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1e6 if sys.platform == "darwin" else peak / 1e3


def day_path(kind, day, ext):
    return os.path.join(WORK, kind, f"{day.isoformat()}.{ext}")


# ---------------------------------------------------------------- geometry

def dist_nm(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 3440.065 * math.asin(min(1.0, math.sqrt(a)))


def bearing(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def angle_off(a, b):
    return abs((a - b + 180) % 360 - 180)


# ---------------------------------------------------------------- airports

# Footprint and penalty per size, as in the app's AirportDatabase: big fields sprawl and win near-ties.
SIZES = {"L": (1.5, 0.0), "M": (0.8, 0.4), "S": (0.3, 1.2)}


class Airports:
    """The app's own Resources/airports.tsv, so every code the table names resolves on the phone."""

    def __init__(self, path):
        self.cells = defaultdict(list)
        with open(path, encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) < 8 or not p[1]:
                    continue
                try:
                    lat, lon = float(p[3]), float(p[4])
                    elevation = float(p[8]) if len(p) > 8 and p[8] else 0.0
                except ValueError:
                    continue
                scheduled = p[9] == "1" if len(p) > 9 else True
                self.cells[(math.floor(lat), math.floor(lon))].append((p[1], p[2], lat, lon, elevation, scheduled))

    def candidates(self, lat, lon, limit, airliner):
        """Airliners never use small fields; other airline flights only small fields with airline service. Fields
        without scheduled service cost extra: airline flights mostly don't use them."""
        found = []
        cy, cx = math.floor(lat), math.floor(lon)
        for y in (cy - 1, cy, cy + 1):
            for x in (cx - 1, cx, cx + 1):
                for code, size, alat, alon, elevation, scheduled in self.cells.get((y, (x + 180) % 360 - 180), ()):
                    if size == "S" and (airliner or not scheduled):
                        continue
                    d = dist_nm(lat, lon, alat, alon)
                    if d > limit:
                        continue
                    footprint, penalty = SIZES.get(size, SIZES["S"])
                    score = max(0.0, d - footprint) + penalty + (0.0 if scheduled else 1.5)
                    found.append((code, alat, alon, elevation, d, score))
        return found

    def near(self, lat, lon, limit, airliner):
        found = self.candidates(lat, lon, limit, airliner)
        return min(found, key=lambda c: c[5])[0] if found else None

    def along(self, lat, lon, track, limit, airliner, altitude, behind, per_nm):
        """The field behind a plane first heard climbing out, or ahead of one last heard coming down, within 50° of its
        track. Too high above a field to have just used it (more than `per_nm` ft per nm away, plus 2,000) rules it out."""
        direction = (track + 180) % 360 if behind else track
        best = None
        for code, alat, alon, elevation, d, score in self.candidates(lat, lon, limit, airliner):
            if altitude is not None and altitude - elevation > d * per_nm + 2000:
                continue
            if d >= 2:
                offset = angle_off(bearing(lat, lon, alat, alon), direction)
                if offset > 50:
                    continue
                score += offset / 25
            if best is None or score < best[1]:
                best = (code, score)
        return best[0] if best else None


# ---------------------------------------------------------------- flights in one plane's day

T, LAT, LON, ALT, GROUND, GS, TRACK, FLAGS, VRATE, CALLSIGN, CATEGORY = range(11)
PIA, LADD = 4, 8  # readsb's dbFlags: the owner asked for privacy (a privacy ICAO address, or the FAA's LADD)
CALLSIGN_RE = re.compile(r"^[A-Z]{3}[0-9][0-9A-Z]{0,4}$")
FLIGHT_BYTES_RE = re.compile(rb'"flight"\s*:\s*"([A-Z]{3})[0-9]')


def standing_data_callsign(callsign):
    """VRS's form of the number, as the app's FlightInfoService.standingDataCallsign: KAL081 → KAL81, KAL0 stays."""
    code, number = callsign[:3], callsign[3:]
    if not number.startswith("0"):
        return callsign
    trimmed = number.lstrip("0")
    return code + (trimmed if trimmed[:1].isdigit() else "0" + trimmed)


def samples_of(trace):
    base = trace["timestamp"]
    out = []
    for p in trace["trace"]:
        if len(p) < 4 or p[1] is None or p[2] is None:
            continue
        ground = p[3] == "ground"
        altitude = 0 if ground else (p[3] if isinstance(p[3], (int, float)) else None)
        details = p[8] if len(p) > 8 and isinstance(p[8], dict) else None
        callsign = (details.get("flight") or "").strip().upper() or None if details else None
        out.append((
            base + p[0], p[1], p[2], altitude, ground,
            p[4] if len(p) > 4 else None, p[5] if len(p) > 5 else None,
            p[6] if len(p) > 6 and isinstance(p[6], int) else 0,
            p[7] if len(p) > 7 and isinstance(p[7], (int, float)) else None,
            callsign, details.get("category") if details else None,
        ))
    out.sort(key=lambda s: s[T])
    return out


def landed_unseen(quiet, heard):
    """Quiet 20+ min in the air, then heard again far closer than its speed would have carried it: it landed somewhere
    receivers can't hear and took off again (the app's TraceParser.landedUnseen)."""
    gap = heard[T] - quiet[T]
    if gap <= 1200:
        return False
    speeds = [s for s in (quiet[GS], heard[GS]) if s]
    speed = max(min(speeds) if speeds else 200, 150)
    return dist_nm(quiet[LAT], quiet[LON], heard[LAT], heard[LON]) < speed * gap / 3600 * 0.4


def flew_on_unheard(quiet, heard, before, after):
    """Quiet at cruise for over 90 minutes, then heard again at cruise under the same callsign about as far on as its
    speed carries it: it crossed an ocean beyond the receivers, it didn't stop (London → Atlanta has both ends heard)."""
    if (quiet[ALT] or 0) < 20000 or (heard[ALT] or 0) < 20000 or not before or before != after:
        return False
    gap = heard[T] - quiet[T]
    speeds = [s for s in (quiet[GS], heard[GS]) if s]
    if gap > 16 * 3600 or not speeds:
        return False
    flown = dist_nm(quiet[LAT], quiet[LON], heard[LAT], heard[LON])
    return 0.7 * sum(speeds) / len(speeds) * gap / 3600 <= flown <= 1.3 * max(speeds) * gap / 3600


def split_legs(samples):
    """Airborne stretches between ground contact, readsb's new-leg flag, or a silence it can't have flown through
    (the app's TraceParser.legStart rules, plus ocean crossings bridged). Each leg: points, the ground point before
    it, the ground point after it, and whether a crossing was bridged (the app can't measure those takeoffs)."""
    upcoming = [None] * len(samples)
    callsign = None
    for i in range(len(samples) - 1, -1, -1):
        callsign = samples[i][CALLSIGN] or callsign
        upcoming[i] = callsign
    legs, points, departure, previous, current, bridged = [], [], None, None, None, False
    for i, s in enumerate(samples):
        if s[GROUND]:
            # A lone ground report at altitude is a glitch, not a landing.
            if points and (points[-1][ALT] or 0) > 8000 and s[T] - points[-1][T] < 120:
                continue
            if points:
                legs.append([points, departure, s, bridged])
                points = []
            departure = s
            previous = s
            continue
        if points:
            gap = s[T] - points[-1][T]
            both_low = (points[-1][ALT] or 0) < 10000 and (s[ALT] or 0) < 10000
            crossed = gap > 5400 and flew_on_unheard(points[-1], s, current, upcoming[i])
            if s[FLAGS] & 2 or (gap > 5400 and not crossed) or (gap > 900 and both_low) or landed_unseen(points[-1], s):
                legs.append([points, departure, None, bridged])
                points, departure = [], None
            elif crossed:
                bridged = True
        if not points:
            current, bridged = None, False
            if not (previous is not None and previous[GROUND]):
                departure = None
        current = s[CALLSIGN] or current
        points.append(s)
        previous = s
    if points:
        legs.append([points, departure, None, bridged])
    return legs


def first_track(points, newest=False):
    seq = reversed(points) if newest else points
    for s in seq:
        if s[TRACK] is not None:
            return s[TRACK]
    return None


def origin_of(points, departure, airports, airliner):
    first = points[0]
    if departure is not None and dist_nm(departure[LAT], departure[LON], first[LAT], first[LON]) < 5:
        return airports.near(departure[LAT], departure[LON], 6, airliner)
    if first[ALT] is None:
        return None
    # First heard already airborne: only a plane climbing away from a field it can't be far above came from there.
    climb_out = [s for s in points if s[T] - first[T] < 120]
    climbing = any(s[VRATE] is not None and s[VRATE] > 300 for s in climb_out) or \
        (climb_out[-1][ALT] is not None and climb_out[-1][ALT] - first[ALT] > 300)
    track = first_track(climb_out)
    if not climbing or track is None:
        return None
    return airports.along(first[LAT], first[LON], track, 10, airliner, first[ALT], behind=True, per_nm=700)


def destination_of(points, landing, airports, airliner):
    last = points[-1]
    if landing is not None and dist_nm(landing[LAT], landing[LON], last[LAT], last[LON]) < 5:
        return airports.near(landing[LAT], landing[LON], 6, airliner)
    if last[ALT] is None:
        return None
    # Last heard coming down toward a field: descending over the last few minutes, low enough to be landing there.
    recent = [s for s in points if last[T] - s[T] < 240 and s[ALT] is not None]
    descending = (last[VRATE] is not None and last[VRATE] < -300) or (len(recent) > 1 and recent[0][ALT] - last[ALT] > 500)
    track = first_track(points[-5:], newest=True)
    if not descending or track is None:
        return None
    return airports.along(last[LAT], last[LON], track, 10, airliner, last[ALT], behind=False, per_nm=400)


def leg_callsign(points):
    """Every callsign heard, counted: the most common one wins, so a few minutes of last flight's number don't."""
    return Counter(s[CALLSIGN] for s in points if s[CALLSIGN])


def airliner_of(points):
    categories = Counter(s[CATEGORY] for s in points if s[CATEGORY])
    category = categories.most_common(1)[0][0] if categories else None
    return category in ("A3", "A4", "A5")


# ---------------------------------------------------------------- one day of history

class NoArchive(SystemExit):
    """adsb.lol hasn't posted that day yet (or never will)."""


def release_urls(day):
    """Prod unless it's missing or much smaller than staging (adsb.lol's own advice)."""
    sizes = {}
    for pod in ("prod", "staging"):
        tag = f"v{day:%Y.%m.%d}-planes-readsb-{pod}-0"
        request = urllib.request.Request(
            f"https://api.github.com/repos/adsblol/globe_history_{day.year}/releases/tags/{tag}", headers=UA)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                assets = json.load(response)["assets"]
        except Exception as error:  # noqa: BLE001 — a missing pod is normal
            log(f"{tag}: {error}")
            continue
        parts = sorted((a for a in assets if ".tar" in a["name"]), key=lambda a: a["name"])
        if parts:
            sizes[pod] = (sum(a["size"] for a in parts), [a["browser_download_url"] for a in parts])
    if not sizes:
        raise NoArchive(f"no archive for {day}")
    pod = "prod" if "prod" in sizes and sizes["prod"][0] >= 0.7 * sizes.get("staging", (0,))[0] else "staging"
    log(f"{day}: {pod}, {sizes[pod][0] / 1e9:.2f} GB in {len(sizes[pod][1])} parts")
    return sizes[pod][1]


def load_allowlist():
    with open(os.path.join(ROOT, "airlines-allow.txt"), encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def process_day(day, source=None):
    airports = Airports(os.path.join(ROOT, "airports.tsv"))
    allow = load_allowlist()
    allow_bytes = {code.encode() for code in allow}
    open_before = {}
    previous_open = day_path("open", day - timedelta(days=1), "json.gz")
    if os.path.exists(previous_open):
        with gzip.open(previous_open, "rt") as f:
            open_before = json.load(f)

    if source:
        stream, process = open(source, "rb"), None
    else:
        process = subprocess.Popen(["curl", "-sfL", *release_urls(day)], stdout=subprocess.PIPE, bufsize=1 << 20)
        stream = process.stdout

    end_of_day = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() + DAY
    counts = Counter()
    rows, still_open = [], {}
    started = time.time()
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            if not member.isfile() or "/traces/" not in member.name:
                continue
            counts["planes"] += 1
            if counts["planes"] % 50000 == 0:
                log(f"  {counts['planes']:,} planes, {len(rows):,} flights, {time.time() - started:.0f}s, peak {peak_mb():.0f} MB")
            raw = tar.extractfile(member).read()
            data = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
            if len(data) > MAX_TRACE_BYTES:
                counts["oversized, skipped"] += 1
                log(f"  {member.name}: {len(data) / 1e6:.0f} MB, skipped")
                continue
            if not allow_bytes.intersection(FLIGHT_BYTES_RE.findall(data)):
                continue
            trace = json.loads(data)
            flags = trace.get("dbFlags") or 0
            if flags & 1:  # military
                counts["military"] += 1
                continue
            # The owner asked for the plane not to be shown (PIA or LADD): its flights still teach the routes, which
            # name no plane, but its own week is never published.
            private = int(bool(flags & (PIA | LADD)))
            counts["airline planes"] += 1
            counts["airline planes, owner asked for privacy"] += private
            hex_id = trace["icao"]
            samples = samples_of(trace)
            if not samples:
                continue
            legs = split_legs(samples)
            carried = open_before.get(hex_id)
            for index, (points, departure, landing, bridged) in enumerate(legs):
                airliner = airliner_of(points)
                names = leg_callsign(points)
                origin, takeoff = None, None
                if index == 0 and carried and departure is None:
                    first = points[0]
                    gap = first[T] - carried["t"]
                    reach = max(carried.get("gs") or 250, 250) * gap / 3600 * 1.5 + 30
                    if 0 <= gap < 1800 and dist_nm(carried["lat"], carried["lon"], first[LAT], first[LON]) < reach:
                        origin, takeoff = carried["origin"], carried["takeoff"]
                        bridged = bridged or carried.get("bridged", False)
                        names.update(carried["callsigns"])
                        counts["carried over midnight"] += 1
                if origin is None:
                    origin = origin_of(points, departure, airports, airliner)
                    takeoff = int(points[0][T]) if origin else None
                if not names:
                    counts["no callsign"] += 1
                    continue
                callsign = standing_data_callsign(names.most_common(1)[0][0])
                if not CALLSIGN_RE.match(callsign) or callsign[:3] not in allow:
                    counts["not an airline"] += 1
                    continue
                last = points[-1]
                if landing is None and last[T] > end_of_day - 900 and origin:
                    still_open[hex_id] = {"origin": origin, "takeoff": takeoff, "callsigns": dict(names), "bridged": bridged,
                                          "private": bool(private),
                                          "t": last[T], "lat": last[LAT], "lon": last[LON], "gs": last[GS]}
                    counts["open at midnight"] += 1
                    continue
                if not origin:
                    counts["takeoff unseen"] += 1
                    continue
                destination = destination_of(points, landing, airports, airliner)
                if not destination:
                    counts["landing unseen"] += 1
                    continue
                if destination == origin:
                    counts["same field"] += 1
                    continue
                # A plane first heard on the ground long after it was last heard in the air landed unheard: that ground
                # report is its next taxi, hours later at times (0.7% of legs). It landed about when it went quiet.
                landed = int(landing[T]) if landing and landing[T] - last[T] <= 900 else int(last[T])
                rows.append((hex_id, callsign, origin, destination, takeoff, landed, int(bridged), private))
                counts["flights across an ocean gap"] += int(bridged)
                counts["flights"] += 1
    if process:
        process.wait()
        if process.returncode:
            raise SystemExit(f"download failed (curl exit {process.returncode}); nothing written")

    os.makedirs(os.path.join(WORK, "legs"), exist_ok=True)
    os.makedirs(os.path.join(WORK, "open"), exist_ok=True)
    temp = day_path("legs", day, "csv.gz.tmp")
    with gzip.open(temp, "wt", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["hex", "callsign", "origin", "destination", "takeoff", "landing", "bridged", "private"])
        writer.writerows(rows)
    os.replace(temp, day_path("legs", day, "csv.gz"))
    with gzip.open(day_path("open", day, "json.gz"), "wt") as f:
        json.dump(still_open, f)
    elapsed = time.time() - started
    summary = {"day": day.isoformat(), "seconds": round(elapsed), "peak_mb": round(peak_mb()), **counts}
    with open(day_path("legs", day, "json"), "w") as f:
        json.dump(summary, f, indent=1)
    log(json.dumps(summary, indent=1))


# ---------------------------------------------------------------- the table

def read_legs(day):
    """A day's legs, airports under the codes phones should see (RENAMED); a leg that then starts and ends at the same
    field is left out, as the day's own run does."""
    path = day_path("legs", day, "csv.gz")
    if not os.path.exists(path):
        return None
    with gzip.open(path, "rt", newline="") as f:
        legs = list(csv.DictReader(f))
    kept = []
    for leg in legs:
        leg["origin"] = RENAMED.get(leg["origin"], leg["origin"])
        leg["destination"] = RENAMED.get(leg["destination"], leg["destination"])
        if leg["origin"] != leg["destination"]:
            kept.append(leg)
    return kept


def median_minute(minutes):
    """Median time of day that copes with a schedule straddling midnight UTC."""
    minutes = sorted(minutes)
    if minutes[-1] - minutes[0] > 720:
        minutes = sorted(m + 1440 if m < 720 else m for m in minutes)
    return minutes[len(minutes) // 2] % 1440


def build_table(days):
    """(callsign, origin) → {destination: {days, minutes, last}} from the legs of `days`."""
    table = defaultdict(dict)
    missing = []
    for day in days:
        legs = read_legs(day)
        if legs is None:
            missing.append(day.isoformat())
            continue
        for leg in legs:
            entry = table[(leg["callsign"], leg["origin"])].setdefault(
                leg["destination"], {"days": set(), "minutes": [], "last": day, "only_bridged": True})
            entry["only_bridged"] = entry["only_bridged"] and leg.get("bridged") == "1"
            entry["days"].add(day)
            entry["last"] = max(entry["last"], day)
            t = datetime.fromtimestamp(int(leg["takeoff"]), timezone.utc)
            entry["minutes"].append(t.hour * 60 + t.minute)
    if missing:
        log(f"no flights for {', '.join(missing)}")
    return table


def write_table(day, out=None, caution=None):
    out = out or ROOT
    table = build_table([day - timedelta(days=n) for n in range(WINDOW)])
    by_airline = defaultdict(list)
    for (callsign, origin), destinations in table.items():
        for destination, e in destinations.items():
            minute = median_minute(e["minutes"])
            by_airline[callsign[:3]].append((callsign, origin, destination, len(e["days"]), e["last"].isoformat(),
                                             f"{minute // 60:02d}:{minute % 60:02d}"))
    routes = os.path.join(out, "routes")
    for dirpath, _, files in os.walk(routes):
        for name in files:
            os.remove(os.path.join(dirpath, name))
    for airline, rows in by_airline.items():
        rows.sort(key=lambda r: (r[0], r[1], -r[3], r[2]))
        folder = os.path.join(routes, airline[0])
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{airline}.csv"), "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(["callsign", "origin", "destination", "days_seen", "last_seen", "takeoff_utc"])
            writer.writerows(rows)
    total = sum(len(r) for r in by_airline.values())
    path = os.path.join(out, "latest.json")
    latest = {"date": day.isoformat(), "commit": None, "caution": caution}
    # The week's flights are published after the routes and may fail on their own: keep the last good ones named.
    week = (read_json(path) or {}).get("week")
    if week:
        latest["week"] = week
    write_json(path, latest)
    log(f"{total:,} rows for {len(by_airline):,} airlines")


def last_sunday(year, month):
    d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def caution_for(day):
    """Airlines switch schedule seasons on the last Sunday of March and October; old rows age out over a week.
    `day` is the table's date: phones use it the day after."""
    for change in (last_sunday(day.year, 3), last_sunday(day.year, 10)):
        if change <= day + timedelta(days=1) < change + timedelta(days=WINDOW + 1):
            return {"reason": "schedule-change", "since": change.isoformat(),
                    "until": (change + timedelta(days=WINDOW)).isoformat()}
    return None


def accuracy_drop(day):
    """Last night's wrong answers well above their recent run: an airline reshuffled its numbers outside the season
    dates (Southwest does). Needs five earlier grades to compare against."""
    def wrong_rate(d):
        g = read_json(day_path("grades", d, "json"))
        return g.get("wrong (most days)", 0) / g["answered"] if g and g.get("answered") else None
    now = wrong_rate(day)
    history = sorted(r for r in (wrong_rate(day - timedelta(days=n)) for n in range(1, 15)) if r is not None)
    if now is None or len(history) < 5:
        return None
    typical = history[len(history) // 2]
    if now <= max(2 * typical, typical + 0.015):
        return None
    return {"reason": "accuracy-drop", "since": (day + timedelta(days=1)).isoformat(),
            "until": (day + timedelta(days=2)).isoformat()}


# ---------------------------------------------------------------- grading

def grade(day):
    """How the table of the 7 days before `day` did on `day`'s real flights, picking each key's most-seen row."""
    days = [day - timedelta(days=n) for n in range(1, WINDOW + 1)]
    legs = read_legs(day)
    if legs is None or sum(os.path.exists(day_path("legs", d, "csv.gz")) for d in days) < 3:
        log(f"too few days to grade {day}")
        return None
    table = build_table(days)
    tally = Counter()
    per_airline = defaultdict(Counter)
    wrong_examples = []
    for leg in legs:
        key = (leg["callsign"], leg["origin"])
        airline = per_airline[leg["callsign"][:3]]
        tally["flights"] += 1
        airline["flights"] += 1
        crossing = leg.get("bridged") == "1"
        if crossing:
            tally["ocean crossings"] += 1
        destinations = table.get(key)
        if not destinations:
            tally["missing"] += 1
            tally["ocean crossings: missing"] += crossing
            airline["missing"] += 1
            continue
        truth = leg["destination"]
        most = max(destinations.items(), key=lambda kv: (len(kv[1]["days"]), kv[1]["last"]))
        newest = max(destinations.items(), key=lambda kv: (kv[1]["last"], len(kv[1]["days"])))
        sure = len(most[1]["days"]) >= 2
        tally["answered"] += 1
        tally["one row" if len(destinations) == 1 else "several rows"] += 1
        tally["right (most days)" if most[0] == truth else "wrong (most days)"] += 1
        tally["right (newest)" if newest[0] == truth else "wrong (newest)"] += 1
        tally["right row among them" if truth in destinations else "right row absent"] += 1
        tally[("seen 2+ days: " if sure else "seen once: ") + ("right" if most[0] == truth else "wrong")] += 1
        if crossing:
            tally["ocean crossings: " + ("right" if most[0] == truth else "wrong")] += 1
        airline["answered"] += 1
        airline["right" if most[0] == truth else "wrong"] += 1
        if most[0] != truth and sure and len(wrong_examples) < 25:
            wrong_examples.append(f"{leg['callsign']} {leg['origin']}→{truth}, table: " + ", ".join(
                f"{d} ({len(e['days'])}d, last {e['last']:%m-%d})" for d, e in destinations.items()))
    top = sorted(per_airline.items(), key=lambda kv: -kv[1]["flights"])[:15]
    tally["table rows"] = sum(len(d) for d in table.values())
    tally["table rows only from ocean crossings"] = sum(
        1 for d in table.values() for e in d.values() if e["only_bridged"])
    result = {"day": day.isoformat(), **tally,
              "airlines": {code: dict(c) for code, c in top}, "wrong_examples": wrong_examples}
    os.makedirs(os.path.join(WORK, "grades"), exist_ok=True)
    write_json(day_path("grades", day, "json"), result)
    return result


# ---------------------------------------------------------------- publishing (the Pi, nightly)

REPO = "GumDropSoftware/overhead-routes"
PUBLISHED = {"stats.json", "latest.json", "airlines-allow.txt"}  # plus everything under routes/


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path, value):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1)
        f.write("\n")


def git(*args):
    return subprocess.run(["git", "-C", ROOT, *args], check=True, capture_output=True, text=True).stdout.strip()


def push(purge=True):
    git("push", "-q", "origin", "HEAD:main")
    if purge:
        purge_latest()


def purge_latest():
    # latest.json is the one file phones read at @main; everything else they read at the commit it names. jsDelivr
    # rate-limits purges: one a run (nightly's), not one a push.
    try:
        purge = urllib.request.Request(f"https://purge.jsdelivr.net/gh/{REPO}@main/latest.json", headers=UA)
        answer = urllib.request.urlopen(purge, timeout=30).read()
    except Exception as error:  # noqa: BLE001 — jsDelivr refreshes @main within 12 h by itself
        log(f"jsDelivr purge failed: {error}")
        return
    # A 200 can still say the purge was throttled and not done; the later runs' purge_if_stale tries again.
    try:
        throttled = [path for path, result in (json.loads(answer).get("paths") or {}).items()
                     if isinstance(result, dict) and result.get("throttled")]
    except (ValueError, AttributeError):
        throttled = []
        log(f"jsDelivr purge answered: {answer[:200]!r}")
    if throttled:
        log(f"jsDelivr throttled the purge of {', '.join(throttled)}")


def cdn_latest():
    try:
        request = urllib.request.Request(f"https://cdn.jsdelivr.net/gh/{REPO}@main/latest.json", headers=UA)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except Exception as error:  # noqa: BLE001
        log(f"couldn't read jsDelivr's latest.json: {error}")
        return None


def purge_if_stale():
    """A later run of the day: if jsDelivr still serves an older latest.json (a purge was dropped), purge again."""
    served = cdn_latest()
    if served is not None and served != committed_latest():
        week_to = (served.get("week") or {}).get("to")
        log(f"jsDelivr serves latest.json of {served.get('date')}, week to {week_to}: purging")
        purge_latest()


def staged_files():
    """What's about to be committed. Only the route list itself may ever leave this machine on main: never keys, the
    work folder (raw working data that names individual aircraft; each plane's week goes out separately, airline
    flights only, on the week branch), or code changed by hand."""
    staged = git("diff", "--cached", "--name-only").splitlines()
    stray = [path for path in staged if not path.startswith("routes/") and path not in PUBLISHED]
    if stray:
        raise SystemExit(f"refusing to publish files outside the route list: {', '.join(stray)}")
    return staged


def publish(day, purge=True):
    """Two commits: the night's routes, then latest.json naming that commit."""
    git("add", "-A", "routes", "stats.json", "airlines-allow.txt")
    if staged_files():
        git("commit", "-q", "-m", f"Routes for {day}")
    path = os.path.join(ROOT, "latest.json")
    latest = read_json(path)
    latest["commit"] = git("rev-parse", "HEAD")
    write_json(path, latest)
    git("add", "latest.json")
    staged_files()
    git("commit", "-q", "-m", f"latest.json: {day}")
    push(purge)
    log(f"published {day} at {latest['commit'][:7]}")


KEEP_DAYS = 30  # the grade reads 8 days of legs and the week up to 14 (7 days with legs): keep well more than both


def prune(day, keep_days=KEEP_DAYS):
    keep_days = max(keep_days, 2 * WINDOW + 1)
    for kind in ("legs", "open"):
        folder = os.path.join(WORK, kind)
        for name in os.listdir(folder) if os.path.isdir(folder) else ():
            try:
                if date.fromisoformat(name[:10]) < day - timedelta(days=keep_days):
                    os.remove(os.path.join(folder, name))
            except ValueError:
                continue


def nightly(day=None):
    """What the Pi runs: publish yesterday's table (adsb.lol posts a day's archive around 03:30 UTC the next morning).
    Catches up on days of the last week it missed, and is safe to run again: a published day is left alone."""
    day = day or datetime.now(timezone.utc).date() - timedelta(days=1)
    # Only main: the week branches are published from work/week.git and never needed here (~6 MB a night each).
    git("fetch", "-q", "origin", "main")
    git("rebase", "-q", "--autostash", "origin/main")  # code updates pushed from elsewhere; next run uses them
    if int(git("rev-list", "--count", "origin/main..HEAD") or 0):
        push()  # last run committed but couldn't push
    latest = committed_latest()
    if latest.get("date") == day.isoformat() and latest.get("commit"):
        log(f"{day} is already published")
        if week_due(latest, day):
            try:
                publish_week_after_routes(day)  # an earlier run's week failed: the later runs of the day retry it
            finally:
                purge_latest()
        else:
            purge_if_stale()
        return
    for back in range(WINDOW, -1, -1):
        d = day - timedelta(days=back)
        if os.path.exists(day_path("legs", d, "csv.gz")):
            continue
        try:
            process_day(d)
        except NoArchive:
            if d == day:
                raise
            log(f"{d}: no archive, skipped")
    if time.time() - os.path.getmtime(os.path.join(ROOT, "airlines-allow.txt")) > 7 * DAY:
        refresh_airlines()
    result = grade(day)
    if result:
        write_json(os.path.join(ROOT, "stats.json"), {
            "date": day.isoformat(), "flights": result.get("flights", 0), "answered": result.get("answered", 0),
            "right": result.get("right (most days)", 0), "wrong": result.get("wrong (most days)", 0),
            "missing": result.get("missing", 0)})
    write_table(day, caution=caution_for(day) or accuracy_drop(day))
    publish(day, purge=False)
    try:
        prune(day)
        publish_week_after_routes(day)
    finally:
        purge_latest()  # once, for the routes and the week alike


# ---------------------------------------------------------------- each plane's week (the Pi, nightly, after the routes)
#
# week/<xx>.csv: every airline flight of the last 7 days with legs, one file per last two characters of the plane's
# ICAO hex, so a phone asks for one ~20 KB file (compressed) about the plane it shows and never says where it is.
# They're published on the branch "week" as one parentless commit, replaced (force-pushed) every night, so main's
# history doesn't grow by the ~5 MB a night they come to (15 MB unpacked). latest.json's "week" names that commit;
# phones read the files at @<commit>, which jsDelivr keeps for good once fetched. Last night's commit stays reachable
# as "week-previous" for a day, so a phone still holding yesterday's latest.json can fetch its files; older ones
# GitHub drops in time.
#
# They're built in work/week-out and committed in their own bare repo, work/week.git, never in this checkout: its
# history and reflogs never hold them, and only the two commits published are kept on disk.
#
# These files name planes, with exact times, and what jsDelivr has served it keeps for good: only airline flights go
# in. The allowlist is the operators VRS lists routes for, which includes some that aren't airlines; they're left out
# by name (NOT_AIRLINES), and so is any operator whose week looks like on-demand flying (on_demand), and every plane
# whose owner asked for privacy.

WEEK_HEADER = ["hex", "callsign", "origin", "destination", "takeoff", "landing"]
WEEK_BRANCH, WEEK_PREVIOUS = "refs/heads/week", "refs/heads/week-previous"
WEEK_FILES = [f"week/{n:02x}.csv" for n in range(256)]
WEEK_EXTRAS = ["README.md", "LICENSE-ODbL.txt"]
HEX_RE = re.compile(r"^[0-9a-f]{6}$")
# jsDelivr serves a GitHub repo at one commit up to 50 MB, and no single file over 20 MB. A week is about 15 MB.
WEEK_MAX_BYTES, WEEK_MAX_FILE_BYTES = 45_000_000, 15_000_000

# On the allowlist, but not airlines: their planes carry private people, patients or officials. Picked by VRS standing
# data's operator names and by how each code flew the week of 2026-11-28 to 2026-12-04.
NOT_AIRLINES = frozenset("""
    ABF ABP ABS ACG ADN AEH AJD AMJ AMQ ASP BAM BCC BCF BOO CAT CCK CLA CNK CON CWY EXE FCA FIX FPG FVS FXT FYG GAA
    GLJ GNJ GPD HGT HYD IGA JEF JMP JON KAI KXP LFE LJY LWG LXA LYD MBK MLM MMD NTW OPT PRD PWA QGA ROJ RSJ SHE SKS
    SMF SSF SUA SVX TGM TJS TLK TQM TWG TWY UAG VIB VIF VSB
    AGV AMB ARL AZF CFH GRB MCD MCG MDM MMO MNS TLB UGC
    AAC AUH BGF CTM CWL DBP DUB EXM FMY JMM MJN NOH NWO ORF QAF RFR ROF RRR TOW VLF VLL
    AIB BAE LCC RBU SCT TCF
""".split())
# Lines 1-3: business aviation: private, fractional, corporate and on-demand jet charter (AirSprint ASP, Solairus TWY,
# Air Alsie MMD, L J Aviation LJY, ABS Jets ABP, Priester PWA, Luxwing LWG, Flight Options OPT, Tradewind GPD, ...).
# Line 4: air ambulance and rescue. Line 5: government, state and military flights, flight inspection. Line 6: aircraft
# makers' test and delivery flights.

# Fields phones should see under another code, applied wherever legs are read (the table, the grade and the week).
# CA-1291: a duplicate of Edmonton's row, removed from airports.tsv on 2026-12-06; legs written before then name it.
# MX-2118: the air force base that shares Felipe Ángeles's field (NLU, 1.6 nm apart); airline legs landing on its end
# were shown as "Zumpango".
RENAMED = {"CA-1291": "CYEG", "MX-2118": "MMSM"}

WEEK_README = """# Overhead: each plane's week of flights

Generated every night, as one commit that replaces the last: don't build on this branch. Read `latest.json` on the main
branch and fetch the files at the commit its `week.commit` names, for example through jsDelivr:

```
https://cdn.jsdelivr.net/gh/GumDropSoftware/overhead-routes@<week.commit>/week/c9.csv
```

`week/<xx>.csv` holds the airline flights of every plane whose ICAO hex ends in `xx` (lowercase), that ended on the days
`week.from` to `week.to` (UTC, inclusive), plus the ones still in the air when `week.to` ended:

```
hex,callsign,origin,destination,takeoff,landing
a546c9,RPA4569,KIND,KBOS,1796415609,1796421915
a546c9,RPA4585,KBOS,,1796425824,
```

- `hex`: the plane's ICAO address, 6 lowercase hex digits. Rows are sorted by hex, then takeoff.
- `callsign`: VRS standing data's form, the number's leading zeros dropped (KAL081 → KAL81).
- `origin`, `destination`: codes from the main branch's `airports.tsv` (ICAO where an airport has one). `destination`
  is empty for a flight still in the air at the end of the data.
- `takeoff`, `landing`: Unix seconds. `landing` is empty for a flight still in the air at the end of the data.

What's in it:

- **Airline flights only**: scheduled airlines and cargo carriers, from the operators
  [VRS standing data](https://github.com/vradarserver/standing-data) lists routes for. Left out: operators on that
  list that aren't airlines (business jets, air ambulances, government and test flights), any operator whose week
  looks like on-demand charter flying, every plane whose owner asked for privacy (PIA or LADD), and military planes.
- Only flights whose takeoff was heard; the ones that landed also had their landing heard. Ocean crossings with an
  unheard stretch in the middle are left out, and so are flights whose times can't be right for the distance.

License: [Open Database License 1.0](LICENSE-ODbL.txt). Contains information from [adsb.lol](https://adsb.lol), which is
made available under the ODbL. It's built from adsb.lol's daily history (the `globe_history_<year>` repositories of
[adsblol on GitHub](https://github.com/adsblol)), which includes data from adsb.lol's feeders and partners.
"""


def week_days(day):
    """The last 7 days up to `day` that have legs, looking back two weeks at most (adsb.lol misses a day at times)."""
    present = [d for d in (day - timedelta(days=n) for n in range(2 * WINDOW))
               if os.path.exists(day_path("legs", d, "csv.gz"))]
    return sorted(present[:WINDOW])


def airport_fields():
    """code → (lat, lon, has airline service), from airports.tsv."""
    fields = {}
    with open(os.path.join(ROOT, "airports.tsv"), encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) < 5 or not p[1]:
                continue
            try:
                fields[p[1]] = (float(p[3]), float(p[4]), p[9] == "1" if len(p) > 9 else True)
            except ValueError:
                continue
    return fields


def on_demand(rows, fields):
    """Operators whose week looks like on-demand flying, not an airline's: most of their routes flown once, and either
    their callsigns each going several places (a plane's own callsign rather than a flight number) or many takeoffs and
    landings at fields without airline service. Catches business-jet operators NOT_AIRLINES doesn't name (the allowlist
    grows), at the cost of a few small charter and cargo operators some weeks."""
    legs, routes, places, off = Counter(), defaultdict(set), defaultdict(set), Counter()
    for _, callsign, origin, destination, _, landing in rows:
        if not landing:
            continue
        operator = callsign[:3]
        legs[operator] += 1
        routes[operator].add((origin, destination))
        places[callsign].add((origin, destination))
        off[operator] += sum(1 for code in (origin, destination) if code in fields and not fields[code][2])
    per_callsign = defaultdict(list)
    for callsign, where in places.items():
        per_callsign[callsign[:3]].append(len(where))
    return {operator for operator, n in legs.items()
            if len(routes[operator]) / n >= 0.6
            and (sum(per_callsign[operator]) / len(per_callsign[operator]) >= 1.8 or off[operator] / (2 * n) >= 0.15)}


def impossible(origin, destination, takeoff, landing, fields):
    """Times that can't be right for the distance: faster than 750 kt, or 3 h slower than 150 kt (a landing heard only
    at the next taxi, in legs written before process_day knew better)."""
    if not landing or origin not in fields or destination not in fields:
        return False
    (lat1, lon1, _), (lat2, lon2, _) = fields[origin], fields[destination]
    hours = (int(landing) - int(takeoff)) / 3600
    nm = dist_nm(lat1, lon1, lat2, lon2)
    return hours <= 0 or nm / hours > 750 or hours > nm / 150 + 3


def week_rows(days, allow):
    """Each airline flight that ended on `days`, then each one still in the air when the last of them ended (no
    destination or landing yet). Returns the rows, what was left out, and the operators on_demand left out."""
    fields = airport_fields()
    counts = Counter()

    def publishable(hex_id, callsign, bridged, private):
        if bridged:
            counts["ocean crossings, left out"] += 1
        elif not HEX_RE.match(hex_id) or not CALLSIGN_RE.match(callsign) or callsign[:3] not in allow:
            counts["not on the allowlist, left out"] += 1  # it may have shrunk since
        elif callsign[:3] in NOT_AIRLINES:
            counts["not airlines (business, medical, state), left out"] += 1
        elif private:
            counts["owner asked for privacy, left out"] += 1
        else:
            return True
        return False

    rows = []
    for day in days:
        with gzip.open(day_path("legs", day, "csv.gz"), "rt", newline="") as f:
            reader = csv.reader(f)
            column = {name: i for i, name in enumerate(next(reader))}
            bridged, private = column.get("bridged"), column.get("private")
            for leg in reader:
                hex_id = leg[column["hex"]].lower()
                callsign = leg[column["callsign"]].strip()
                if not publishable(hex_id, callsign, bridged is not None and leg[bridged] == "1",
                                   private is not None and leg[private] == "1"):
                    continue
                origin, destination = leg[column["origin"]], leg[column["destination"]]
                origin, destination = RENAMED.get(origin, origin), RENAMED.get(destination, destination)
                if origin == destination:
                    continue
                takeoff, landing = leg[column["takeoff"]], leg[column["landing"]]
                if impossible(origin, destination, takeoff, landing, fields):
                    counts["times impossible for the distance, left out"] += 1
                    continue
                # ~330k rows of ~20k planes, ~5k numbers and ~3k airports: share the repeated strings.
                rows.append((sys.intern(hex_id), sys.intern(callsign), sys.intern(origin), sys.intern(destination),
                             takeoff, landing))
    still_open = day_path("open", days[-1], "json.gz")
    if os.path.exists(still_open):
        with gzip.open(still_open, "rt") as f:
            for hex_id, leg in json.load(f).items():
                names = Counter(leg.get("callsigns") or {})
                callsign = standing_data_callsign(names.most_common(1)[0][0]) if names else ""
                if not publishable(hex_id.lower(), callsign, leg.get("bridged"), leg.get("private")):
                    continue
                if not leg.get("origin"):
                    counts["no takeoff heard, left out"] += 1
                    continue
                takeoff = "" if leg.get("takeoff") is None else str(int(leg["takeoff"]))
                rows.append((hex_id.lower(), callsign, RENAMED.get(leg["origin"], leg["origin"]), "", takeoff, ""))
    else:
        log(f"no {os.path.basename(still_open)}: flights in the air at the end of {days[-1]} left out")
    flagged = on_demand(rows, fields)
    if flagged:
        kept = [row for row in rows if row[1][:3] not in flagged]
        counts["on-demand operators' flights, left out"] = len(rows) - len(kept)
        rows = kept
    rows.sort(key=lambda r: (r[0], int(r[4]) if r[4] else -1, int(r[5]) if r[5] else 1 << 62, r[1]))
    counts["in the air at the end"] = sum(1 for row in rows if not row[5])
    counts["flights"] = len(rows)
    return rows, counts, sorted(flagged)


def write_week(day, out):
    """week/, its README and license into `out`, from the 7 days with legs ending `day`. Nothing leaves the machine."""
    if os.path.realpath(out) == os.path.realpath(ROOT):
        raise SystemExit("week: not into the checkout itself (it would replace its README)")
    days = week_days(day)
    if not days or days[-1] != day:
        raise SystemExit(f"no legs for {day}: week not written")
    rows, counts, flagged = week_rows(days, load_allowlist())
    folder = os.path.join(out, "week")
    os.makedirs(folder, exist_ok=True)
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
    buckets = defaultdict(list)
    for row in rows:
        buckets[row[0][-2:]].append(row)
    for name in WEEK_FILES:
        with open(os.path.join(out, name), "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(WEEK_HEADER)
            writer.writerows(buckets.get(name[5:7], ()))
    with open(os.path.join(out, "README.md"), "w", encoding="utf-8") as f:
        f.write(WEEK_README)
    with open(os.path.join(ROOT, "LICENSE-ODbL.txt"), "rb") as source, \
            open(os.path.join(out, "LICENSE-ODbL.txt"), "wb") as copy:
        copy.write(source.read())
    sizes = [os.path.getsize(os.path.join(out, name)) for name in WEEK_EXTRAS + WEEK_FILES]
    if sum(sizes) > WEEK_MAX_BYTES or max(sizes) > WEEK_MAX_FILE_BYTES:
        raise SystemExit(f"week is {sum(sizes) / 1e6:.1f} MB, largest file {max(sizes) / 1e6:.1f} MB: "
                         "over jsDelivr's limits")
    gaps = sorted(set(days[0] + timedelta(days=n) for n in range((days[-1] - days[0]).days + 1)) - set(days))
    week = {"from": days[0].isoformat(), "to": days[-1].isoformat()}
    log(json.dumps({**week, "days with legs": len(days), "days without": [d.isoformat() for d in gaps],
                    "planes": len({row[0] for row in rows}), **counts, "on-demand operators": flagged,
                    "MB": round(sum(sizes) / 1e6, 1), "largest file KB": round(max(sizes) / 1e3),
                    "peak_mb": round(peak_mb())}))
    return week


def week_git(*args, stdin=None, env=None):
    return subprocess.run(["git", f"--git-dir={os.path.join(WORK, 'week.git')}", *args], check=True,
                          capture_output=True, text=True, input=stdin, env=env).stdout.strip()


def has_week_object(sha):
    try:
        week_git("cat-file", "-e", f"{sha}^{{commit}}")
        return True
    except subprocess.CalledProcessError:
        return False


def commit_week(out, week):
    """One parentless commit of `out`'s week/, README and license, as the identity this checkout publishes as. Its date
    is the end of the data, so the same week always makes the same commit."""
    repo = os.path.join(WORK, "week.git")
    if not os.path.isdir(repo):
        subprocess.run(["git", "init", "-q", "--bare", repo], check=True, capture_output=True)
    name, email = git("config", "user.name"), git("config", "user.email")
    end = int(datetime.combine(date.fromisoformat(week["to"]) + timedelta(days=1), datetime.min.time(),
                               timezone.utc).timestamp())
    env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name,
           "GIT_COMMITTER_EMAIL": email, "GIT_AUTHOR_DATE": f"{end} +0000", "GIT_COMMITTER_DATE": f"{end} +0000"}
    paths = WEEK_EXTRAS + WEEK_FILES
    blobs = week_git("hash-object", "-w", "--stdin-paths",
                     stdin="".join(os.path.join(out, p) + "\n" for p in paths)).split()
    if len(blobs) != len(paths):
        raise SystemExit(f"week: {len(blobs)} blobs for {len(paths)} files")
    blob = dict(zip(paths, blobs))
    files = week_git("mktree", stdin="".join(f"100644 blob {blob[p]}\t{p[5:]}\n" for p in WEEK_FILES))
    root = week_git("mktree", stdin="".join(f"100644 blob {blob[p]}\t{p}\n" for p in WEEK_EXTRAS)
                    + f"040000 tree {files}\tweek\n")
    commit = week_git("commit-tree", root, "-m", f"Flights of {week['from']} to {week['to']}", env=env)
    # Nothing but the week's own files may go out on that branch.
    if week_git("ls-tree", "-r", "--name-only", commit).splitlines() != sorted(paths):
        raise SystemExit("week: the commit holds files it shouldn't")
    return commit


def push_week(commit, previous):
    """`commit` to the branch week and `previous` (what latest.json names now) to week-previous, in one push. Then only
    those two stay in work/week.git."""
    url = git("remote", "get-url", "origin")
    refspecs = [f"+{commit}:{WEEK_BRANCH}"]
    if previous and previous != commit:
        if not has_week_object(previous):  # work/week.git was lost: it's still the tip of the week branch
            try:
                week_git("fetch", "-q", url, f"+{WEEK_BRANCH}:{WEEK_BRANCH}")
            except subprocess.CalledProcessError as error:
                log(f"week: couldn't fetch the published week: {error.stderr.strip()}")
        if has_week_object(previous):
            refspecs.append(f"+{previous}:{WEEK_PREVIOUS}")
        else:
            log(f"week: {previous[:7]} isn't here, so week-previous is left as it is")
    week_git("push", "-q", "--atomic", url, *refspecs)
    week_git("update-ref", WEEK_BRANCH, commit)
    if len(refspecs) > 1:
        week_git("update-ref", WEEK_PREVIOUS, previous)
    week_git("gc", "-q", "--prune=now")  # packed objects too (a fetched week), not just loose ones


def committed_latest():
    """latest.json as last committed: a run that died before committing its week left the file ahead of it."""
    try:
        return json.loads(git("show", "HEAD:latest.json"))
    except (subprocess.CalledProcessError, ValueError):
        return {}


def week_due(latest, day):
    return (latest.get("week") or {}).get("to") != day.isoformat() and os.path.exists(day_path("legs", day, "csv.gz"))


def publish_week(day):
    """Publish each plane's week ending `day`, then name it in latest.json (a third small commit on main). jsDelivr's
    copy of latest.json is purged by the caller."""
    path = os.path.join(ROOT, "latest.json")
    latest = committed_latest()
    if latest.get("date") != day.isoformat() or not latest.get("commit"):
        raise SystemExit(f"week: publish the route list for {day} first")
    out = os.path.join(WORK, "week-out")
    week = write_week(day, out)
    commit = commit_week(out, week)
    named = latest.get("week") or {}
    entry = {"commit": commit, "from": week["from"], "to": week["to"]}
    if named == entry:
        write_json(path, latest)
        log(f"week {week['from']} to {week['to']} is already published at {commit[:7]}")
        return
    push_week(commit, named.get("commit"))
    latest["week"] = entry
    write_json(path, latest)
    git("add", "latest.json")
    staged_files()
    git("commit", "-q", "-m", f"latest.json: week {week['from']} to {week['to']}")
    push(purge=False)
    log(f"published week {week['from']} to {week['to']} at {commit[:7]}")


def publish_week_after_routes(day):
    """The routes are already out: whatever goes wrong here leaves them alone. latest.json keeps naming the last week
    published (its dates say how old it is), the day's next run tries again, and this run ends failed so it shows."""
    try:
        publish_week(day)
    except (Exception, SystemExit) as error:  # noqa: BLE001
        log(f"week not published: {error!r}")
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            log(error.stderr.strip())
        raise SystemExit("the route list is published; each plane's week is not (see above)") from None


# ---------------------------------------------------------------- airlines

def refresh_airlines():
    """Scheduled airlines and cargo: the operators VRS's standing data lists routes for. Leaves out business-jet
    operators (NetJets EJA, Flexjet LXJ, VistaJet VJT) and military (RCH), so no private trips get published."""
    request = urllib.request.Request(
        "https://data.jsdelivr.com/v1/packages/gh/vradarserver/standing-data@main?structure=flat", headers=UA)
    with urllib.request.urlopen(request, timeout=60) as response:
        files = json.load(response)["files"]
    codes = sorted({m.group(1) for f in files
                    if (m := re.match(r"/routes/schema-01/./([A-Z0-9]{3})-", f["name"]))})
    with open(os.path.join(ROOT, "airlines-allow.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(codes) + "\n")
    log(f"{len(codes)} airlines")


def save_traces(day, out):
    """The day's trace_full files (gzipped, as adsb.lol serves them) for every plane in that day's flights, from the
    GitHub archive: lab replays read these instead of asking adsb.lol for each plane."""
    wanted = {leg["hex"] for leg in read_legs(day) or []}
    process = subprocess.Popen(["curl", "-sfL", *release_urls(day)], stdout=subprocess.PIPE, bufsize=1 << 20)
    saved = 0
    with tarfile.open(fileobj=process.stdout, mode="r|") as tar:
        for member in tar:
            if not member.isfile() or "/traces/" not in member.name:
                continue
            hex_id = member.name.rsplit("trace_full_", 1)[-1].split(".")[0]
            if hex_id not in wanted:
                continue
            raw = tar.extractfile(member).read()
            folder = os.path.join(out, hex_id[-2:])
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"trace_full_{hex_id}.json"), "wb") as f:
                f.write(raw if raw[:2] == b"\x1f\x8b" else gzip.compress(raw))
            saved += 1
    process.wait()
    if process.returncode:
        raise SystemExit(f"download failed (curl exit {process.returncode})")
    log(f"{saved:,} of {len(wanted):,} planes saved to {out}")


def main(argv):
    # Commits carry the committer's UTC offset: keep the publisher's time zone out of the public history.
    os.environ["TZ"] = "UTC"
    time.tzset()
    if len(argv) >= 2 and argv[1] == "airlines":
        return refresh_airlines()
    if len(argv) >= 2 and argv[1] == "nightly":
        return nightly(date.fromisoformat(argv[2]) if len(argv) > 2 else None)
    if len(argv) < 3:
        raise SystemExit(__doc__)
    command, day = argv[1], date.fromisoformat(argv[2])
    if command == "day":
        process_day(day, source=argv[3] if len(argv) > 3 else None)
    elif command == "table":
        write_table(day, out=argv[3] if len(argv) > 3 else ROOT, caution=caution_for(day))
    elif command == "week":
        write_week(day, argv[3] if len(argv) > 3 else os.path.join(WORK, "week-out"))
    elif command == "traces" and len(argv) > 3:
        save_traces(day, argv[3])
    elif command == "grade":
        print(json.dumps(grade(day), indent=1))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
