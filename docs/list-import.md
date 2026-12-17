# Loading a clinic's own spreadsheet

A Master can load the spreadsheet of offices the clinic already keeps (.xlsx or .csv) into the clinic's own
directory from the web app: **Master settings > Load a spreadsheet**, or **Load your spreadsheet** on an empty
directory. Nothing has to be reformatted first, and nothing is run on the server's shell.

## What happens

1. The person chooses the file. The web app reads it on their own computer; the file itself is never sent.
2. They see each of their columns beside the directory field it will fill, already chosen when the header is
   recognizable (Name, Town, Phone, Fax, ZIP...). When every column was recognized this is one quick confirmation;
   otherwise each column is shown with sample values and can be changed or set to "Do not load". Notes columns are
   never taken. A column holding a whole address, "City, ST", or both a phone and a fax number is split in the
   browser. State names ("Ohio", "Oh."), ZIP codes and phone numbers are written one way.
3. When the spreadsheet has no state column, they choose the state once. Each insurance column (Y/N cells) becomes
   the clinic's own plan by its heading; it can instead answer one of the clinic's plans, or be left out. One
   "Insurance" column listing plans by name ("Aetna; Medicaid") becomes one plan per name, yes where a row names it.
4. The app checks every cell for patient information first and names the rows; the server checks again.
5. **Review**: how many offices will be added, which rows need a look (each with its row number in the file and the
   reason), and how the values were read (below). On a later load, rows already in the directory are one line.
   Nothing is written yet.
6. **Load**: one press. Afterwards the person can download the rows that were left out, with the reason beside each,
   fix them and load the file again. Offices already added are found as already there, so a second load adds
   only the fixed rows.

## The rules

- **Master only, own clinic only.** No route takes an organization.
- **Only the chosen columns are sent**, under the list's own names (`name`, `town`, `state`, `phone`, `fax`,
  `county`, `specialty`, `subspecialty`, `tags`, `street`, `postal code`, `website`, `new patients`, `children`,
  `Spanish`, `insurer:<name>`). At most 5,000 rows and 200 characters a cell (1,000 for `tags`), inside the API's
  1 MB request limit.
- **The spreadsheet's own values make the clinic's lists.** Nothing is left out because a value is not on a list
  the server ships. Each typed town, specialty, subspecialty and tag has one of three outcomes, decided once for every
  row with that value:
  - *standard*: a known spelling takes its standard name ("St Louis, MO" -> "St. Louis"; "PT" -> "Physical
    Therapy"), shown in the review with its office count. For a town the person can keep their own spelling.
  - *suggest*: a name several towns of the state share (shown with their counties), or a close spelling, is
    offered and applied only if the person accepts it.
  - *own*: anything else is kept as typed, as the clinic's own town or specialty, and works in search and filters.
- **Tags** (services, procedures, conditions, tests) come from one column of names separated by ; or , and from
  yes/no columns whose heading is a known tag (the app turns those into the same column: the heading, for each
  row marked yes; `GET /list-import` lists the standard tag names it compares headings with). Each tag is read on its own, with the three outcomes above, and the office keeps its tags as the
  office editor does: one text with the subspecialty cell ("Sleep Medicine, Sleep Study"), each name once. Where
  the clinic's saves link names to its catalog, a known tag is linked as the editor links it; a tag of the clinic's
  own is kept in the office's text, as the editor keeps one.
- **County** settles a town name two Census towns of the state share ("Hamilton", Mercer County). When it
  settles nothing the town is read as if no county were given. A town that is the clinic's own keeps the county.
- **Towns** are linked to the geography loaded with `python -m app.admin db load-reference` when it names them
  (a town's name, the name it is shown by, "Name, County", or one of its other names such as a village). In a state
  the geography does not cover, every town is the clinic's own, as typed. A town of the clinic's own works like any
  other: it is a "Town or county" option with its count, a saved search or link keeps it (`own:<id>`), and the
  office editor can pick it. Its offices have no map point. Two spellings that differ only in case,
  spacing or "St"/"Saint" are one town. A row with no town is added without one; a row with a town but no state,
  or a state that cannot be read, needs a look.
- **Insurance is insurer x line.** A column headed by an insurer alone ("Aetna") does not say its line, so the review
  asks once which lines it covers (Commercial, Medicaid, Medicare, Duals; several allowed). Each line chosen is its
  own plan ("Aetna Medicaid"); "Not sure" keeps one plan, "Aetna". A plan of the same name already there is used.
- **Offices already in the directory are never changed.** A row with the same name and town as an open office, or
  the same phone, is counted and listed as already there. Two rows for one name and town make one office.
- **Values are kept as the spreadsheet gives them.** New patients, children and Spanish: yes is yes, no is no,
  blank or anything else is unknown. Insurance cells: Y and N are kept against the chosen plan; blank or U is
  unknown. A ZIP or website that cannot be read is left blank and said.
- **Patient information** refuses the whole spreadsheet, naming the row (or the insurance column), never the value.

## Undo

The load takes the clinic's list lock and makes an undo point first, in one transaction. **Advanced settings > Undo
history** lists it as "Added from a spreadsheet"; restoring it removes the offices that load added, except any
office someone has changed, verified or used since. Plans the load added are hidden, never deleted; towns it
added stay (they hold no office).

## What is recorded

Each office gets a history row, "Added from your list". The load writes one `directory.list_loaded` row in the
clinic's Logs with counts only: rows, to add, already there, needs a look, towns and plans added, insurance answers
and the undo point's id. Never a cell, a column name or a file name.

## The routes

| Method | Path | Least role | What it does |
|---|---|---|---|
| GET | `/list-import` | Master | The clinic's open office count, its towns' states, whether the town list is loaded. |
| POST | `/list-import/preview` | Master | What a load would do. Writes nothing. |
| POST | `/list-import/apply` | Master | The load. |

Both POST routes take `{columns, rows, state, plans, answers}`: `state` is the two-letter state for rows that give
none; `plans` has one entry per `insurer:` column: `{column}` or `{column, lines}` (the clinic's own plan by the
heading, one per line), `{column, plan_id}` (one of the clinic's plans) or `{column, ref_id}` (a line of the
insurance list); `answers` is `[{kind, typed, state, choice}]`, where `choice` is `"keep"` or one of the value's
suggestions (anything else is not applied). They answer the counts (`to_add`, `already_there`, `needs_look`,
`towns_added`, `plans_added`, `insurance_answers`), the rows behind them (`adding`, `already`, `look`, `blanked`,
`no_town`, each with its row number), `names` (each typed value with its kind, state, office count, outcome,
standard name, suggestions and the answer applied), `new_plans` and, after a load, `added` and `snapshot_id`.

Suggestions come from one function, `app/list_names.py`'s `suggest(kind, typed)`, over today's vocabulary and the
loaded geography; fuller name lists can replace it without changing the routes.
