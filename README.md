# Overhead: each plane's week of flights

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
