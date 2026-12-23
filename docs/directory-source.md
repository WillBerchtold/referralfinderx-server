# Directory sources

Each organization keeps its own directory of the offices it refers to. A **directory source** is an optional,
shared set of office records a server can feed those directories from. It is an interface a deployment plugs into;
the API runs the same with or without one.

A source never writes to a directory on its own:

- **Seeding** adds the source's offices to one organization's directory, when an administrator runs the `seed`
  command for that organization.
- **Findings** (suggested changes) and **closures** become ordinary requests in that organization's review queue,
  raised by its system account, when an administrator runs `source sync`. A steward approves or rejects each one
  like any other request.
- **A clinic's own list**: each row is looked up in the source before its office is added; a match gives the new
  office the source's id and map point, never its other values. The source is then asked to check the added
  offices.

Everything a source touches belongs to the one organization the command or list was run for.

## The two shipped sources

| `DIRECTORY_SOURCE` | Source | What it does |
|---|---|---|
| `none` (the default, also when unset) | `NullSource` | Offers no offices, finds nothing, accepts check requests and drops them, has no findings or closures. |
| `file` | `FileSource` | Reads a folder of JSON files (below), named by `DIRECTORY_SOURCE_PATH`. Never uses the network. |

The setting fails closed: any other value, or `file` without a folder that holds `offices.json`, is refused with a
plain message (by the admin command, and by the list import when it runs) instead of quietly meaning "no source".

```
DIRECTORY_SOURCE=file
DIRECTORY_SOURCE_PATH=/srv/referralfinderx/directory-source
```

## The folder format

A folder with up to three files. Any other file in it is ignored, so a generated sample folder (with its
`places.json` and `town-centers.json`) can be used as it is.

| File | Required | Shape |
|---|---|---|
| `offices.json` | yes | `{"offices": [ office, ... ]}` |
| `findings.json` | no | `{"findings": [ finding, ... ]}` |
| `closures.json` | no | `{"closures": [ closure, ... ]}` |

`offices.json` may also hold `insurers`, a list of up to 100 `{"name": ..., "line": ...}` objects: the line
("Commercial", "Medicaid", ...) a record's insurance answer for that insurer is about. Other top-level keys (`_about`,
`seed`, `towns`, ...) are ignored. Each file may weigh at most 8 MB and hold at most 20,000 records.

The folder is checked in full the first time it is read. One bad record refuses the whole folder, with a message
naming the file, the record's position and the field, never the value. Every text value that can enter a directory
passes the same screens a clinic's own list passes: the patient-information guard, the page-code guard (no `<` or
`>` in names, no tag-shaped text anywhere) and the list import's patient-information screen.

### An office

| Field | Required | Rule |
|---|---|---|
| `ref` | yes | The source's own stable id for the office: 1 to 100 letters, digits and `.` `_` `:` `-`, starting with a letter or digit; unique in the file. The same office keeps the same `ref` from one file to the next. |
| `name` | yes | Text, up to 200 characters. |
| `town` | yes | The town's name alone ("Columbus", not "Columbus, OH"), up to 200 characters. |
| `state` | yes | Two-letter US state code. |
| `county` | no | Text, up to 200 characters. It tells two towns of one name apart, and is kept on a town row without a Census number when its offices agree on it. |
| `specialty`, `subspecialty` | no | Text, up to 200 characters. The specialty goes through the vocabulary as a list row's does. |
| `street` | no | The street address, up to 200 characters. |
| `zip` | no | `12345` or `12345-6789`. |
| `phone`, `fax` | no | A 10-digit number in any common spelling, up to 40 characters. |
| `website` | no | A plain `http` or `https` address. |
| `booking_delay` | no | Text, up to 100 characters ("1-2 weeks"). |
| `new_patients`, `pedi`, `spanish` | no | `accepted`, `declined` or `unknown` (blank or missing: `unknown`). |
| `lat`, `lon` | no | Numbers, both or neither; latitude -90 to 90, longitude -180 to 180. The office's map point. |
| `notes` | no | Text, up to 4,000 characters: the office's notes line. |
| `languages` | no | A list of up to 20 language names (each up to 100 characters) the staff speak. |
| `insurance` | no | An object of up to 100 insurer answers, `{"Insurer name": "accepted"}`; each answer `accepted`, `declined` or `unknown` (blank: `unknown`). |
| `closed` | no | The office is already closed: `{"reason": ..., "closed_on": "YYYY-MM-DD", "notes": ..., "successor_ref": ...}`. `reason` is required (up to 200 characters); `notes` up to 4,000 characters; `successor_ref` is the `ref` of the office that took it over, if one did. |

The seed writes an office's notes line from `notes` and `languages`: the notes, then "Staff also speak X and Y."
for each language other than Spanish (Spanish has its own status field, `spanish`). Both pass the same screens as
the other text fields.

Any other field (`email`, `ages`, `verify`, `clinicians`, `also_specialty`, `closing_on`, ...) is ignored and never
enters a directory.

```json
{
  "offices": [
    {
      "ref": "columbus-01",
      "name": "Sorrelby Institute",
      "specialty": "Physical Therapy",
      "town": "Columbus", "state": "OH", "county": "Franklin County",
      "street": "1641 Harold Place, Building C, Suite 400", "zip": "43211",
      "lat": 40.016008, "lon": -82.961863,
      "phone": "(614) 555-0188", "fax": "(614) 555-0167",
      "website": "https://www.sorrelby-institute.example",
      "new_patients": "accepted", "pedi": "accepted", "spanish": "accepted",
      "notes": "Interpreter available on request; call a day ahead.", "languages": ["Portuguese"],
      "insurance": {"Ashcombe Health": "unknown", "Medicare": "accepted"}
    }
  ],
  "insurers": [{"name": "Ashcombe Health", "line": "Commercial"}, {"name": "Medicare", "line": "Medicare"}]
}
```

### A finding

| Field | Required | Rule |
|---|---|---|
| `ref` | yes | The office it is about. |
| `changes` | yes | An object of one or more of `name`, `specialty`, `subspecialty`, `phone`, `fax`, `website`, `street`, `booking_delay`, `new_patients`, `pedi`, `spanish`, each with its new value under the office's rule for that field. Any other field refuses the file. |
| `note` | no | Why, in a few words (up to 200 characters); the reviewer reads it as the request's summary. |

```json
{"findings": [{"ref": "columbus-01", "changes": {"phone": "(614) 555-0177"}, "note": "New number on the practice's site"}]}
```

### A closure

| Field | Required | Rule |
|---|---|---|
| `ref` | yes | The office it is about. |
| `reason` | yes | Up to 200 characters. |
| `closed_on` | no | The day, `YYYY-MM-DD`. A later day becomes a scheduled closure once approved, up to a year ahead, as for any closure request. |

```json
{"closures": [{"ref": "denver-04", "reason": "The practice has closed", "closed_on": "2026-11-30"}]}
```

## Seeding a directory

The organization must exist (see `docs/first-run.md`) and the database must be at the current schema.

```
python -m app.admin seed --org eastside-health --source sample-data
python -m app.admin seed --org eastside-health --source sample-data --apply
```

Without `--apply` it is a dry run: it does everything, prints the counts, and rolls it all back. With `--apply`, in
one transaction it:

1. skips the source's offices whose `ref` an office of the organization already holds, so running it again adds
   nothing twice;
2. takes a snapshot of the directory; the command prints its id. Restoring that snapshot (the app's undo history,
   or `POST /snapshots/{id}/restore` as a Master) removes the offices this seed added, with the insurance answers
   and closed state it gave them, except any someone has edited, closed, verified, noted or filed a request about
   since. Plans it added to the organization are hidden, as every restore hides a plan added after its snapshot;
3. finds each office's town and makes a row for a town the organization does not have yet. When one Census town of
   the state carries the name, it is that town; when several do, the county settles it, or else the ZIP. Any other
   name, and a part of a town, is kept as written, as a town of the organization's own, one for each name and state.
   People can search by all of them;
4. leaves out an office the organization already holds under the same name and town, or the same phone;
5. adds the rest as the organization's own offices, carrying `ref` (into `offices.source_ref`), the map point
   (into `offices.lat` and `offices.lon`) and the notes line (above), each with one history row, "Added from the
   directory source";
6. writes each added office's insurance answers against the organization's plans. An answer is about the line of
   the insurance tree (loaded by `python -m app.admin db load-reference`) whose insurer is the answer's insurer and
   whose line is the one `insurers` names, or the insurer's only line (Medicare, say). The organization's plan for
   that line is used, or added as the catalog adds one from the list. An answer with no such line in the loaded
   tree is left out and counted;
7. marks each added office the record gives as `closed` closed, with its reason, day, notes and successor (the
   organization's office holding the successor's `ref`, when there is one);
8. writes one row to the organization's Logs (`directory.seeded`) with the counts only.

## The sample directory

`sample-data/` in this repository is an invented directory in this format to try it with. It is the same directory
the web app shows in its sample mode: 528 offices, each with a map point.

- 480 generated offices, 40 in each of twelve cities (Columbus OH, Denver CO, Sacramento CA, Austin TX, Raleigh NC,
  Portland OR, Milwaukee WI, Albuquerque NM, Richmond VA, Omaha NE, Tucson AZ and Minneapolis MN). Their refs name
  the city (`columbus-01`).
- 48 hand-written offices in towns of southeast Wisconsin and Oregon, refs `story-<n>`. They cover the cases a
  directory must show: several sites of one practice, a second specialty, the longest names and web addresses, and
  closed, closing and specialist-referred offices. The seed loads the closed ones (`closed`); a closing day
  (`closing_on`) is in the file but is not loaded.

`sample-data/small/` holds eight of the generated offices. Every name, street number, phone, fax, website, email
and insurer in the sample is made up: phones and faxes are 555-0100 to 555-0199 numbers, websites are under
`.example`, emails under `example.org` or `example.com`, and clinician NPIs start with 9, which no real NPI does.
The towns, counties, ZIP codes and street names are real; each house number is outside every real address range
of its street.

The insurers the sample answers for are invented too: Ashcombe Health, Bramblecote Health Plan, Northfield Health
Plan (short form NFP), Tarnwell Health and Upland Crest Health, plus Medicare and Medicaid. The sample insurance
list the API ships (`app/data/insurance/insurance-tree-sample.1.json`, loaded by
`python -m app.admin db load-reference --insurance sample`) holds exactly these: each insurer with its Commercial,
Medicaid, Medicare or Duals lines, and Medicare and Medicaid as single-line programs. The file's `insurers` list
names the line each answer is about, so a seed after that command gives each office the same insurance answers as
the web app's sample. On a database that holds the U.S. list instead, the seed leaves the invented insurers' answers
out and counts them.

## Bringing in findings and closures

```
python -m app.admin source sync --org eastside-health
python -m app.admin source sync --org eastside-health --apply
```

It reads the source the server's settings name (`DIRECTORY_SOURCE`); `--source <folder>` reads a folder instead.
Run it by hand or from your own scheduler; the API runs no background loop for it.

It asks the source only about the `ref`s the organization's offices hold. Each finding that would change something
becomes a Pending update request, and each closure of an open office a Pending closure request, both raised by the
organization's system account. A finding that changes nothing, a request already waiting, an office the
organization does not hold, and anything the submission checks refuse (patient information, page code, a closing
day more than a year ahead) are counted and not filed. Running it again files nothing twice. One row in the Logs
(`directory.source_synced`) records the counts.

## A worked example: your own folder

This walks through `FileSource` with a folder of your own: two offices, then a suggested change and a closure for
them. It uses the SQLite database and the development sign-in from `docs/install.md`.

1. Make the folder and its `offices.json`:

   ```sh
   mkdir my-source
   cat > my-source/offices.json <<'JSON'
   {
     "offices": [
       {
         "ref": "riverside-cardiology",
         "name": "Riverside Heart Associates",
         "specialty": "Cardiology",
         "town": "Columbus", "state": "OH",
         "street": "100 Example Avenue, Suite 2", "zip": "43215",
         "phone": "(614) 555-0101", "fax": "(614) 555-0102",
         "new_patients": "accepted"
       },
       {
         "ref": "northside-pt",
         "name": "Northside Physical Therapy",
         "specialty": "Physical Therapy",
         "town": "Columbus", "state": "OH",
         "phone": "(614) 555-0103",
         "lat": 40.0, "lon": -83.0
       }
     ]
   }
   JSON
   ```

2. Make a clinic for it and seed its directory from the folder:

   ```sh
   export DATABASE_URL=sqlite:///./local.db AUTH_DEV_MODE=1 APP_ENV=development
   export DIRECTORY_SOURCE=file DIRECTORY_SOURCE_PATH=./my-source
   python -m app.admin bootstrap --org westside-clinic --org-name "Westside Clinic" \
       --username sam.master --email sam@example.org --apply
   python -m app.admin seed --org westside-clinic --source ./my-source --apply
   ```

   The seed answers `2 added (1 with a map point)`, makes the town, and prints the snapshot that undoes it.

3. Later, the source learns that one office has a new fax number and the other has closed. Add the two files:

   ```sh
   cat > my-source/findings.json <<'JSON'
   {"findings": [{"ref": "riverside-cardiology", "changes": {"fax": "(614) 555-0109"},
                  "note": "New fax number on the practice's site"}]}
   JSON
   cat > my-source/closures.json <<'JSON'
   {"closures": [{"ref": "northside-pt", "reason": "The practice has closed", "closed_on": "2026-11-30"}]}
   JSON
   ```

4. Bring them in. Without `--apply` it only counts:

   ```sh
   python -m app.admin source sync --org westside-clinic
   python -m app.admin source sync --org westside-clinic --apply
   ```

   The second line answers `1 suggested changes and 1 closures queued for review`. An Advanced person at Westside
   Clinic now sees both in the review queue and approves or rejects each one. Running the command again files
   nothing twice: it answers `2 already waiting`.

## Writing your own source

A source is any object with a `name` and the five methods of `DirectorySource` (`app/sources/base.py`). They take
and return only the plain records defined there (`SourceOffice`, `Candidate`, `Match`, `CheckRequest`, `Finding`,
`Closure`), never a database row, and they must return at once.

| Method | Answers |
|---|---|
| `fetch_offices(*, states=None, since=None)` | The offices to seed from, in `states` when given, changed since `since` when the source keeps dates. |
| `find_office(candidate)` | The one record for an office an organization knows by name, town, state, phone, street, ZIP or website; `None` when there is none or more than one could be meant. |
| `request_check(org, offices)` | Accepts offices an organization added, to be checked later; returns how many it accepted. Queue the work; do not do it in the call. |
| `findings(org, refs, *, since=None)` | Suggested changes for the offices `org` holds under `refs`. |
| `closures(org, refs, *, since=None)` | Offices among `refs` the source says have closed. |

`org` is the organization's short name. A source must never answer one organization with another's data; the API
also looks every answer up among that organization's own offices only.

To use your source, construct it in `app/sources/__init__.py` (`source_from_settings`) under a new
`DIRECTORY_SOURCE` value, or pass it to the functions directly: `app.sources.seed.seed(db, org, source, apply=...)`,
`app.sources.sync.sync(db, org, source, apply=...)`, and `app.list_import_add.add_list_offices(..., source=...)`.
Findings and closures your source returns pass the review queue's own submission checks before they are filed.
The checks on offices it offers for seeding, and on its matches, are the source's to make: screen every text value
the way `FileSource` does (`app/sources/file_source.py`: the patient-information guard, the page-code guard and the
list screen) before returning it.
