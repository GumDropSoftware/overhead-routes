# Overhead route list

Where airline flights actually went, rebuilt every night from public flight history. The
[Overhead](https://ota-drop.vercel.app/apps/overhead/) app uses it to say where a flight is headed.

Each night a small job reads the previous day's full flight history that [adsb.lol](https://adsb.lol) publishes on
GitHub, finds every airline flight whose takeoff and landing were both heard, and keeps the last 7 days. For a flight
number leaving a given airport, the table says where it went. The same flights are also published plane by plane
(`week/`), so the app can say where and when a plane it shows took off.

## Files

- **`latest.json`**: `{"date", "commit", "caution", "week"}`. Read it at `@main`, then read everything else at
  `@<commit>`, so every airline comes from the same night, and `week/` at `@<week.commit>`.
- **`routes/{first letter}/{ICAO}.csv`**: one file per airline, for example `routes/D/DAL.csv`:

  ```
  callsign,origin,destination,days_seen,last_seen,takeoff_utc
  DAL2735,KATL,KBDL,7,2026-10-05,19:55
  ```

  - `callsign`: in VRS standing data's form, with the number's leading zeros dropped (KAL081 → KAL81).
  - `origin`, `destination`: codes from `airports.tsv` (ICAO where an airport has one).
  - `days_seen`: how many of the last 7 UTC days it flew this. `1` means seen once.
  - `last_seen`: `YYYY-MM-DD`, UTC.
  - `takeoff_utc`: median takeoff time, `HH:MM` UTC.
  - One row per destination. A number that went to two places this week has two rows.
- **`stats.json`**: how the previous night's table did against the day's real flights (`flights`, `answered`, `right`,
  `wrong`, `missing`).
- **`caution`** in `latest.json`: `null`, or a reason the table may be less reliable for a few days.
  - `schedule-change`: from the last Sunday of March or October (airlines' season changes), for a week.
  - `accuracy-drop`: the nightly grade came out well below normal.
- **`week`** in `latest.json`: `{"commit", "from", "to"}`, or absent. `from` and `to` are UTC days, inclusive; `to` is
  the last complete day, normally yesterday. It can lag if a night's week didn't go out: check `to`.
- **`week/{xx}.csv`** (at `@<week.commit>`, on the `week` branch): each plane's airline flights that ended between
  `from` and `to`, plus the ones still in the air when `to` ended (see below for what's left out). `xx` is the last
  two characters of the plane's ICAO hex; all 256 files are there, some maybe with only the header. About 60 KB each,
  20 KB gzipped. For example `week/c9.csv`:

  ```
  hex,callsign,origin,destination,takeoff,landing
  a546c9,RPA4569,KIND,KBOS,1796415609,1796421915
  a546c9,RPA4585,KBOS,,1796425824,
  ```

  - `hex`: the plane's ICAO address, 6 lowercase hex digits. Rows are sorted by hex, then takeoff.
  - `callsign`, `origin`, `destination`: as in `routes/`. `destination` is empty for a flight still in the air when
    the data ends.
  - `takeoff`, `landing`: Unix seconds. `landing` is empty for a flight still in the air when the data ends. A flight
    that landed on `from` may have taken off the day before.
  - Ocean crossings with an unheard stretch in the middle are left out, and so are flights whose times can't be right
    for the distance.
  - The `week` branch is one commit, replaced every night (it would add ~6 MB a night to `main`'s history). The night
    before's stays on `week-previous` for a day. Always go by `latest.json`.

Through jsDelivr:

```
https://cdn.jsdelivr.net/gh/GumDropSoftware/overhead-routes@main/latest.json
https://cdn.jsdelivr.net/gh/GumDropSoftware/overhead-routes@<commit>/routes/D/DAL.csv
https://cdn.jsdelivr.net/gh/GumDropSoftware/overhead-routes@<week.commit>/week/c9.csv
```

## What's in it, and what isn't

- **Airlines only.** Scheduled airlines and cargo carriers, meaning the operators
  [VRS standing data](https://github.com/vradarserver/standing-data) lists routes for (that list also has a few
  operators that aren't airlines). No military.
- **`week/` names planes, so it leaves out more:** operators on that list that aren't airlines (business jets, air
  ambulances, government and test flights; `NOT_AIRLINES` in the code), any operator whose week looks like on-demand
  charter flying (most routes flown once, and each callsign going several places or many flights at fields without
  airline service), and every plane whose owner asked for privacy (PIA or LADD).
- **Only flights with both ends heard.** Coverage is good across North America and Europe and thinner elsewhere.
  Ocean crossings are included when both ends are heard.
- **It learns a day late.** A flight number flown somewhere new today isn't in it until tomorrow, and a diversion
  shows up as a one-day row.
- **Measured:** we graded the table of Sept 28–Oct 4, 2026 against Oct 5's 52,584 airline flights. It had a row for
  90.6% of them, and its most-seen row was right for 98.5% of those (99.0% for rows seen on 2+ days).

## Building it

```
python3 overhead_routes.py nightly
```

It needs only the Python standard library, `curl` and `git`. It streams the day's ~4 GB archive from GitHub without
saving it, uses about 150 MB of memory, and takes a few minutes. Once the route list is out it writes `week/`, commits
it in a repo of its own (`work/week.git`) and force-pushes it to the `week` branch; if that fails, the route list stays
as published and the day's next run tries again. Other commands are `day`, `table`, `week`, `grade`, `airlines` and
`traces`; run it with no arguments to list them (`week` writes the files locally and publishes nothing). One machine
publishes, and only that one.

Tests: `python3 -I test_overhead_routes.py` (no network).

## Licenses

- **Data** (`routes/`, `week/`, `latest.json`, `stats.json`): [Open Database License 1.0](LICENSE-ODbL.txt).
  Contains information from [adsb.lol](https://adsb.lol), which is made available under the ODbL. It's built from
  adsb.lol's daily history (the `globe_history_<year>` repositories of [adsblol on GitHub](https://github.com/adsblol)),
  which includes data from adsb.lol's feeders and partners. The `week` branch carries its own copy of the license.
- **`airports.tsv`**: from [OurAirports](https://ourairports.com/data/) (public domain).
- **`airlines-allow.txt`**: operator codes from VRS standing data (CC0).
- **Code**: [MIT](LICENSE).

Questions: support@gumdrop.space
