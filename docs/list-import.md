# Loading a clinic's own spreadsheet

A Master can load the spreadsheet of offices the clinic already keeps (.xlsx or .csv) into the clinic's own
directory from the web app: **Master settings > Load a spreadsheet**, or **Load your spreadsheet** on an empty
directory. Nothing has to be reformatted first, and nothing is run on the server's shell.

## What happens

1. The person chooses the file. The web app reads it on their own computer; the file itself is never sent.
2. They see each of their columns beside the directory field it will fill, already chosen when the header is
   recognizable (Name, Town, Phone, Fax, ZIP...), with sample values. Any column can be set to "Do not load".
   Notes columns are never taken. A column holding a whole address, "City, ST", or both a phone and a fax number is
   split in the browser.
3. When the spreadsheet has no state column, they choose the state once. Each insurance column (Y/N cells) is
   matched to one of the clinic's plans, to a plan from the insurance list, or left out.
4. The app checks every cell for patient information first and names the rows; the server checks again.
5. **Review**: how many offices will be added, how many are already in the directory, and which rows need a look,
   each with its row number in the file and the reason. Nothing is written yet.
6. **Load**: one press. Afterwards the person can download the rows that were left out, with the reason beside each,
   fix them and load the file again. Offices already added are found as already there, so a second load adds
   only the fixed rows.

## The rules

- **Master only, own clinic only.** No route takes an organization.
- **Only the chosen columns are sent**, under the list's own names (`name`, `town`, `state`, `phone`, `fax`,
  `specialty`, `subspecialty`, `street`, `postal code`, `website`, `new patients`, `children`, `Spanish`,
  `insurer:<name>`). At most 5,000 rows and 200 characters a cell, inside the API's 1 MB request limit.
- **Towns are never guessed.** A town is found among the clinic's own towns, or in the geography loaded with
  `python -m app.admin db load-reference` (a town's name, the name it is shown by, "Name, County", or one of its
  other names such as a village). A town not found, or one that more than one town of the state is called, sends its
  row to "Needs a look". A town the clinic does not have yet is added from the geography.
- **Offices already in the directory are never changed.** A row with the same name and town as an open office, or
  the same phone, is counted and listed as already there. Two rows for one name and town make one office.
- **Values are kept as the spreadsheet gives them.** New patients, children and Spanish: yes is yes, no is no,
  blank or anything else is unknown. Insurance cells: Y and N are kept against the chosen plan; blank or U is
  unknown. A ZIP or website that cannot be read is left blank and said.
- **Patient information** refuses the whole spreadsheet, naming the row (or the insurance column), never the value.

## Undo

The load takes the clinic's list lock and makes an undo point first, in one transaction. **Advanced settings > Undo
history** lists it as "Added from a spreadsheet"; restoring it removes the offices that load added, except any
office someone has changed, verified or used since. Towns added for the load stay (they hold no office).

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

Both POST routes take `{columns, rows, state, plans}`: `state` is the two-letter state for rows that give none;
`plans` is `[{column, plan_id}]` (one of the clinic's plans) or `[{column, ref_id}]` (a line of the insurance list),
one for each `insurer:` column. They answer the counts (`to_add`, `already_there`, `needs_look`, `towns_added`,
`plans_added`, `insurance_answers`), the rows behind them (`adding`, `already`, `look`, `blanked`, each with its row
number) and, after a load, `added` and `snapshot_id`.
