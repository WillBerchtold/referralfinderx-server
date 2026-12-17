# The map

The web client can show a clinic's directory on a map: one pin per office, with the same filters as the office
list. This page covers what the API sends for it, where the points come from, and how to turn the map on.

## Turning the map on

The map is off for every clinic until it is turned on. A Master turns it on in the web app: **Master settings >
Map**, one switch. Beside it one sentence says what happens: the street addresses of the clinic's offices are sent
to the U.S. Census Bureau to place them on the map, without the office's or any doctor's name. Nothing is sent before the switch is on. Turning
it on turns on the map (`organizations.map_view`) and the address lookups together; turning it off turns both off.
After a spreadsheet load, the done page offers the same switch.

Each change writes one entry to the clinic's Logs (`organization.map_switched`, by the Master, `source` "app", with
`map_view`, `was` and `lookups`). Turning it on again changes nothing and writes nothing.

| Method | Path | Least role | What it does |
|---|---|---|---|
| GET | `/map/places` | Master | The switch, how many open offices are on the map, and the rest by reason. |
| PUT | `/map/switch` | Master | `{"on": true}` or `{"on": false}`. Answers as GET. |

`GET /map/places` answers `map_on`, `lookups_on`, `lookups_allowed` (false when the server forbids outside
lookups), `offices` (open offices), `placed`, `sources` (`census`, `directory`, `person`), `waiting`, `cannot_place`,
`reasons` (one entry per reason, with its words, its count and up to 200 of its offices, each
`{id, name, town, suggestion}`, `suggestion` being the Census Bureau's closest match in words or null), `check`
(`{label, count, offices}`: offices a person placed whose address changed since), `can_place` (whether the caller may
place offices by hand) and `problem` (null, or `{kind, sentence, retry_at}` when the last file did not come back). It
never carries a point.

The admin command still turns the map itself on and off, from the server's shell. It never starts an address
lookup: no address is sent until a Master has turned the switch on in the app.

```
python -m app.admin org map --org <slug> on            # dry run: says what would change
python -m app.admin org map --org <slug> on --apply    # turns it on
python -m app.admin org map --org <slug> off --apply   # turns it off
```

Without `--apply` nothing changes. When the switch does change, the command writes an entry to the clinic's
Logs (`organization.map_switched`, by the system account, `source` "admin_command"). Running it again with the
same value changes nothing and writes nothing.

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

## Where the map opens

Before any search, the search map opens on the area of the clinic's own offices: `GET /offices/home` (Lite and up,
404 while the map is off, like the pins) answers `{"bounds": [[west, south], [east, north]]}`, the box that holds the
caller's placed offices (the list's own rows, closed ones left out), with a margin of a tenth of its size on every
side, or `{"bounds": null}` when none is placed, and the map then opens on the whole country as before. A few
offices far from the rest are left out: the offices are grouped by touching squares of about 15 km, growing to
16 degrees, and the first group that holds all but a tenth of them (from three offices on, all but one at least)
is the area, with any office within the area's own size of it (at least half a degree) on each side, so a few
offices in the next town stay in view; offices spread evenly over many states get a box around all of them
(`app/map_home.py`). It is a box,
never an office's point. A search fits the map to its own pins, and a view the person moved to stays where they
left it (in the app, for as long as it is open: no view is stored).

## Where the points come from

An office's point is its `lat` and `lon`. An office with no point is still listed; it just has no pin. A point
comes from one of three places, and `office_points.source` records which, so a later run never overwrites a better
one:

- **A directory source** (`directory`): offices added from a directory source (`python -m app.admin seed`, see
  [directory-source.md](directory-source.md)) take the source's own `lat` and `lon`.
- **The U.S. Census Bureau's geocoder** (`census`), once a Master has turned the map on (below).
- **A person** (`person`), on the office's page or from the list in Master settings (below, "Placed by a person").

### From street addresses

Once a Master has turned the map on, a pass inside the API (`app/map_places.py`) places the clinic's open offices
from their street addresses, and keeps doing so as offices are loaded from a spreadsheet, added by hand, changed by
an approved request or edited. It runs every 15 seconds, on a worker thread, after the load or save is committed:
never inside a request a person waits on, and never while holding a lock on the clinic's list.

**The service.** The U.S. Census Bureau's public geocoder, its batch address form
(`https://geocoding.geo.census.gov/geocoder/locations/addressbatch`), described on its own page,
[Geocoding Services API](https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html) (last updated
February 2026): a CSV file of at most 10,000 addresses, each line "Unique ID, Street address, City, State, ZIP",
matched against the benchmark `Public_AR_Current` (the current public address ranges). It needs no key and no
account: neither page names one, and a file sent with no key was answered. It answers U.S. addresses only. The
pages state no terms of use or rate limit; the pass sends one file at a time, at most 1,000 addresses by default
(`ADDRESS_LOOKUP_BATCH`), and backs off as below. See also the
[Census Geocoder page](https://www.census.gov/programs-surveys/geography/technical-documentation/complete-technical-documentation/census-geocoder.html).

**What is sent.** Exactly five fields a line, and only what can be recognized as an address (`address_of` in
`app/map_places.py`, `app/street_line.py`). The parts are built up from what is recognized, never by taking words
out, so a name, note or title typed before, after or beside the street is not sent. One thing it cannot tell apart: a
person's name typed between the house number and the street type ("593 Jane Roe Eddy St") reads as the street's name,
as streets are often named after people:

- **A row number**: 1, 2, 3 within the file, never an office's id.
- **The street**: from the house number ("100", "100A", "100-102", "W204N11509", with "1/2" if typed) through
  the street's type, from the closed list of street types of the Postal Service and the Census Bureau ("St",
  "Avenue", "Blvd", "Pkwy" ...), or through a numbered route or highway ("US-1", "US Hwy 1", "State Route 9",
  "County Road 12", "I-95"), with its directions ("N", "NW"). Nothing before the house number and nothing after
  that end: "593 Eddy St (Dr. Jane Roe)", "Attn Dr. Jane Roe 593 Eddy St" and "593 Eddy St c/o Jane Roe
  Pediatrics" each send "593 Eddy St"; a suite, unit, room or floor is never sent. A name never crosses a comma, a
  bracket, a colon, "attn" or "c/o". A street with no type ("1600 Broadway"), or whose type comes first ("919 Calle
  del Corte NE", "1748 Boulevard West"), is sent only when it is the whole line (but for a suite after it), a
  street with no type is a house number and one word, and the line holds no bracket, "attn", "c/o" or title such
  as "Dr." or "MD" (and, for a street with no type, no comma).
- **The town**: only when it is a known town of the state in the geography reference (`app/geo_names.py`, the
  same spelling rules as the rest of the app): as the office shows it, without a ", ST" tail, else the linked
  town's name, since names such as "Urban Honolulu" or "Nashville-Davidson" are not what the post office uses.
  Otherwise the town field is left empty and the ZIP alone places the street: "Providence - Jane Roe Pediatrics"
  is not sent.
- **The state** (two letters) and **the five-digit ZIP**.

A street line in which no street can be recognized is not sent at all; the office is listed with the reason "We
could not read this as a street address", and a person may place it. The office's stored address is never changed.
Never an office's name, a doctor, a phone or fax, a website, the clinic's name or anyone's address. The client
names itself plainly in its User-Agent. Nothing the service answers is stored except the point, or the closest match it turned away (below).

**What is believed.** A point is stored only when the answer is one match (never a tie), in the same state, and in
the same ZIP or the same town; a near match ("Non_Exact") only in the same ZIP. In a test against the real service
with a capitol or city hall in every state and DC, two near matches stood on a street of the same name kilometers
away, in another ZIP; the rule leaves such answers unplaced. Everything else stays without a point and is counted,
with its reason:

| Reason | Words on the page |
|---|---|
| `no_street` | No street address |
| `po_box` | A PO box, not a street address |
| `no_state` | No state |
| `no_town` | No town or ZIP (no known town of the state, and no ZIP) |
| `unreadable` | We could not read this as a street address |
| `no_match` | The Census Bureau did not find this address |
| `tie` | The address matches more than one place |
| `disagrees` | The Census Bureau's closest match is in another town or state |
| `zip_differs` | The Census Bureau's closest match has a different ZIP code |
| `removed` | Taken off the map by hand |

No point is ever made up, and the town's center is never stored as an office's point.

**The closest match, kept as a suggestion.** When the answer was turned away but lies in the office's own state
(`zip_differs`, or `disagrees` for an office with no ZIP), its matched address and point are kept on the office's row
(`office_points.suggest_address`, `suggest_lat`, `suggest_lon`) for a person to take: "Closest match: 630 W 5th St,
Los Angeles, CA 90013". It is never a pin. A match in another state is never kept. A changed address clears it.

**Changes.** A changed address (street, town, state or ZIP) clears a Census point and asks again. A point from a
directory source or a person stays; a person's is then listed once, as "Address changed: check its place", until
someone keeps it or places it again. `office_points.address_key` is a hash of the address as sent, so a change is
seen without keeping the address.

**When the service is slow, down or refuses.** A timeout, an error, a page of HTML, or a file with rows missing
leaves those offices listed and waiting. The page says so plainly ("The U.S. Census Bureau's address service did
not answer.") and when it tries again. Each try waits longer: one minute, then two, four and so on, at most six
hours, and never sooner than the service's own `Retry-After` (up to a day). While the service is down or asks to
wait, no other clinic's file is sent in that pass either.

**Restarts and several processes.** Before a file is sent its rows are claimed (`office_points.claim`,
`claimed_until`) in a transaction of their own; another process skips claimed rows, so no row is sent twice while
its claim holds. A claim lasts twice the timeout and a minute; when the server stops in the middle, the rows are
sent again after that. An answer is written only if the row is still that claim's, for the same address.

**Turning it off.** `ADDRESS_LOOKUPS=0` turns every outside lookup off for the whole server, for a system that
forbids them: the map still turns on, and offices keep the points a directory source gave them. The other settings
are in [configuration.md](configuration.md).

**Checking it.** `python tools/map_places_check.py --send` sends one file of 51 public buildings
(`tests/data/map_places/capitols.csv`: a capitol or city hall in every state and DC, each with its Wikidata
coordinate) and checks every point is in its state and within 500 m of the building, or unplaced. The suite reads
the answer saved from that run and never calls the service.

The `sample-data/` folder holds an invented directory of 528 offices, so you can try the map without any real
data. Each office stands on a real street with a house number outside every real address range of that street, so
no sample address is a real one. `sample-data/places.json` lists every office's street, ZIP and point, and
`sample-data/town-centers.json` the center of each of its towns. Two sample towns have no Census place of their
own (Whiteaker, a neighborhood of Eugene, Oregon, and Trevor, a community in Salem Lakes, Wisconsin), so their
offices have no town center and the map measures from the middle of the results.

### Placed by a person

The people who may change an office's address directly (`PATCH /offices/{id}`: Advanced and above, under their
teams' ceilings) may place it by hand, for any reason it has no point, a PO box or a town alone included. Everyone
who reads the office sees where it stands; the others get no action. These routes exist only while the clinic's map
is on (404 otherwise, for every role):

| Method | Path | Least role | What it does |
|---|---|---|---|
| GET | `/offices/{id}/place` | Lite | Where it is and whose (`point`, `source`), why not (`reason`, `reason_label`), the closest match (`suggestion`: address, lat, lon), where a map to place it opens (`start`: the pin, else the match's street, else the town's center, with `near` "street" or "town"; null for the country), `check_place`, `can_place`, `can_undo`. |
| PUT | `/offices/{id}/place` | Advanced | `{"lat", "lon"}` puts the pin there; `{"use_suggestion": true}` takes the closest match. |
| DELETE | `/offices/{id}/place` | Advanced | Takes it off the map (`removed`); no later run puts it back unless its address changes. |
| POST | `/offices/{id}/place/undo` | Advanced | Puts back the place as it was before the last change a person made (once), only while the office's address is the one that change was made at. |
| POST | `/offices/{id}/place/keep` | Advanced | Keeps a place whose address changed since. |

A point a person sets is theirs (`source` "person"): no later run moves it. Each change is an applied direct edit
in the office's history ("Place on the map": "Placed on the map by hand", "Placed at the Census Bureau's closest
match", "Taken off the map", "Put back as it was", "Kept its place after an address change") and an
`office.edited` row in the Logs with the field `place`. Neither carries the numbers. A refused change answers 409 in
one sentence: a place off the map, a closest match that is gone, nothing to undo or to keep.

An undo belongs to the address it was made at. Once the office's address changes there is nothing to undo, on the
server and on the screen (`can_undo` is false, and the app shows no Undo): putting back a place found for the old
address would show it as certain at the wrong place.

In the app, "Place it myself" opens the app's own map at the street when the Census Bureau knows one, else at the
town's center. The person clicks the map or drags the pin, or, with the map selected, moves it with the arrow keys
(Shift moves it further), then saves. With no street map set up (`VITE_MAP_TILES_URL` empty) it still works, on
plain ground, and says so.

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

`./setup install` fetches the street map for the clinic's states into the server and serves it with the app
(`docs/set-up-your-clinic.md`, "The map's streets", which lists each state's size). The areas it cuts are in
`deploy/map/states.json`, made from the shipped geography by `python tools/map_states.py`.


`tools/map_region.py` cuts a region out of a map tile file, records it in `tools/map_regions.json` and prints the
command to upload it to your own storage. The list ships empty, and the upload needs `--bucket` and
`--yes-upload`; nothing is uploaded otherwise.
