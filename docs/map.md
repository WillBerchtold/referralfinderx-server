# The map

The web client can show a clinic's directory on a map: one pin per office, with the same filters as the office
list. This page covers what the API sends for it, where the points come from, and how to turn the map on.

## Turning the map on

The map is off for every clinic until you turn it on. It is a switch on the organization (`map_view`), and the
only way to change it is the admin command, run on the server:

```
python -m app.admin org map --org <slug> on            # dry run: says what would change
python -m app.admin org map --org <slug> on --apply    # turns it on
python -m app.admin org map --org <slug> off --apply   # turns it off
```

Without `--apply` nothing changes. When the switch does change, the command writes an entry to the clinic's
Logs (`organization.map_switched`, by the system account), so the clinic can see when its map was turned on or
off. Running it again with the same value changes nothing and writes nothing. There is no screen or route in the
app that changes the switch.

`GET /me` tells the web client whether the switch is on (`map_view`), so it shows the map only when it is.

While the switch is off, the points route does not exist for that clinic: every request answers 404, for every
role, before any parameter is checked. No other route sends an office's latitude, longitude or town center.

## The points route

`GET /offices/points` takes every filter `GET /offices` takes, plus:

| Parameter | Meaning |
| --- | --- |
| `bbox=west,south,east,north` | Only pins inside the box. Four numbers, west below east and south below north; anything else is a 422. |
| `limit` | At most 1,000 (the default). More is a 422. |
| `offset` | Skip this many pins (up to 1,000,000). |

It answers with a list of pins, in the office list's order:

```json
[
  {"id": 12, "lat": 39.96, "lon": -82.99, "address": "100 Example St Suite 2",
   "townCenter": {"lat": 39.98, "lon": -82.98}}
]
```

- `id`, `lat`, `lon` are always there.
- `address` is the office's street line with its unit. It is left out when the office has none.
- `townCenter` is the center of the office's town (see below). It is left out when the town has none; the web
  client then measures from the middle of the results.

Two headers come with it:

- `X-Total-Count`: how many offices match the filters, the same number the office list gives, including offices
  with no point.
- `X-Unplaced-Count`: how many of those offices have no point. They are counted, never pinned.

A `bbox` narrows the pins but leaves both counts alone. The route follows the same sign-in, clinic and
closed-office rules as the office list, so a pin never shows an office the list would hide.

## Where the points come from

An office's point is its `lat` and `lon`. They are filled when offices are added from a directory source
(`python -m app.admin seed`, see [directory-source.md](directory-source.md)), from the source's own
`lat` and `lon` fields. An office with no point is still listed; it just has no pin.

The `sample-data/` folder holds an invented directory of 528 offices, so you can try the map without any real
data. Each office stands on a real street with a house number outside every real address range of that street, so
no sample address is a real one. `sample-data/places.json` lists every office's street, ZIP and point, and
`sample-data/town-centers.json` the center of each of its towns. Two sample towns have no Census place of their
own (Whiteaker, a neighborhood of Eugene, Oregon, and Trevor, a community in Salem Lakes, Wisconsin), so their
offices have no town center and the map measures from the middle of the results.

## Town centers

A town center is where the map measures distances from when a clinic filters by town. It is the internal point of
the town's Census place (or, for a town that is a county subdivision, of that subdivision): a point the U.S. Census
Bureau publishes for every place, in the public domain. Town centers live in one shared table (`town_centers`) that
no clinic owns. The geography reference carries one for every town, and `db load-reference` loads them with the
geography (unless `--without-centers`).

### Loading them

```
python -m app.admin db load-town-centers --reference --apply        # every town's center, from the geography
python -m app.admin db load-town-centers --file <path>              # dry run: counts what would change
python -m app.admin db load-town-centers --file <path> --apply      # writes
python -m app.admin db load-town-centers --file <path> --states OH,WI --apply
```

`--reference` takes the centers from the vendored geography reference, each under its town's own GEOID (7 digits
for a place, 10 for a county subdivision). `--file` reads two formats:

1. **A JSON file** shaped like `sample-data/town-centers.json`:

   ```json
   {"towns": {"Columbus, OH": {"geoid": "3918000", "lat": 39.98, "lon": -82.98}}}
   ```

   A key without `, ST` takes its state from the first two digits of the GEOID.

2. **A Census Gazetteer places file** (tab-separated). Download the national places file for the year you want
   from the Census Bureau's Gazetteer files page and pass it as is. The command reads `GEOID`, `NAME`, `USPS`,
   `INTPTLAT` and `INTPTLONG`, and takes the kind of place off the name ("Columbus city" is stored as
   "Columbus"). Use `--states` to load only the states you serve.

Loading adds new towns and updates the ones whose point moved. A town that is not in the file is kept. A file that
names the same GEOID twice, or a point off the globe, is refused, and nothing is written.

### How an office's town finds its center

1. A town filed with a Census GEOID matches by GEOID only: the center with the same GEOID, or, for a county
   subdivision, the place with the same state and five-digit town code. It never falls back to a town of the same
   name.
2. A town with no GEOID matches by its name and state (case and extra spaces aside). If two or more centers in
   that state share the name, the town gets none.

A town with no match gets no center, and its pins are sent without `townCenter`. No center is ever made up.

## Map tiles

`tools/map_region.py` cuts a region out of a map tile file, records it in `tools/map_regions.json` and prints the
command to upload it to your own storage. The list ships empty, and the upload needs `--bucket` and
`--yes-upload`; nothing is uploaded otherwise.
