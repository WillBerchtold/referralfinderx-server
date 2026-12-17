# Loading a clinic's own spreadsheet

A Master can load the spreadsheet of offices the clinic already keeps (.xlsx or .csv) into the clinic's own
directory from the web app: **Master settings > Load a spreadsheet**, or **Load your spreadsheet** on an empty
directory. Nothing has to be reformatted first, and nothing is run on the server's shell.

## What happens

1. The person chooses the file. The web app reads it on their own computer; the file itself is never sent.
2. They see each of their columns beside the directory field it will fill. A column is decided by its heading and
   its cells together: credentials (MD, DO, NP, LCSW, DPM) and "Last, First" mark a column of doctors; of two
   name columns the one whose names repeat is the office (a group with several doctors); dates are not loaded. The
   columns it is sure of fold into one line ("14 columns matched", opened to see or change each). Above them come
   only the columns it is not sure of, each as a question with sample values and the likeliest answer first
   ("Type of Doctor: is this the specialty?"); a full column it cannot match is always asked about. A list with
   no office-name (or doctor) column, or no specialty column, is asked for one ("This file has no specialty
   column" is an answer) before the review. A file with no column names at all is read from its cells, every row
   an office. Notes columns are never taken. A heading is read by its words (abbreviations, punctuation, questions such as "Accepting New Pts?",
   Spanish such as "Habla Español", line breaks), and then by its cells: a column whose cells are mostly insurers
   is a list of plans, mostly known tags a tags list, whatever it is called. Each place cell (a town, "Key West FL",
   "Tampa, FL 33602", a whole address with a suite) is split on its own into street, town, state and ZIP; a part
   with a street number or a suite is never a town, and a cell that cannot be split needs a look. A phone and a
   fax in one cell are split; an extension is kept ("904-555-0107 x12"). State names ("Ohio", "Oh."), ZIP codes and
   phone numbers are written one way. A workbook with one sheet per specialty (or region) is read as one list,
   each sheet's name filling the specialty when no sheet has a specialty column. Two header rows (an insurer
   above its lines, often merged) are read together ("Aetna Commercial").
3. A Y/N column is an insurance plan only when its heading names a known insurer or program, has a word of
   insurance in it, or stands in a run of such columns; any other Y/N column ("Referral needed?") is asked about
   and not loaded until answered. Each insurance column becomes the clinic's own plan by its heading; it can instead answer one of
   the clinic's plans, or be left out. A heading asked as a question ("Takes Medicaid?") is read by its plain
   words. One "Insurance" column listing plans by name ("Aetna; Medicaid") becomes one plan per name, yes where a
   row names it; words that name no plan ("All major", "Self pay only") are left out and said. Two columns that
   answer one plan are said in this step and loaded as one: where they agree on a row that answer is kept, where
   they differ it is left unknown.
4. The app checks every cell for patient information first and names the rows; the server checks again.
5. **Review**, in the order a busy person reads it: the counts (offices, doctors, towns, insurance answers) and,
   for rows with no state, one question with the state most rows give already chosen ("Use Florida for 3 rows
   with no state"); then the Load button. Below it: "Your choice" (only values with a real decision: a close
   spelling or shared town name, and one compact row per insurer with a tick for each line, the most common
   first, the rest behind "Show the rest"); "Tidied" (one closed line by kind, "7 specialties, 5 tags, 1 town",
   opened to see or change them); "Need a look" (each row with its row number in the file and the reason: no
   name and no doctor, a totals row, the column names again, a name alone, a place that cannot be split); and
   "Not loaded" (columns with data that are not loaded). Each answer shows at once and the counts follow; nothing
   is written yet, and the review takes no lock.
6. **Load**: one press. Afterwards the person can download the rows that were left out, with the reason beside each,
   fix them and load the file again; rows already in the directory are in that file too, marked as such. Offices
   already added are found as already there, so a second load adds only the fixed rows.
7. **The map.** The done page offers the map's switch (docs/map.md): with the map off, the same switch and sentence
   as in Master settings; with it on, how many of the clinic's offices are on the map so far. The offices just added
   are placed from their street addresses after the load is saved, never during it.

## The rules

- **Master only, own clinic only.** No route takes an organization.
- **Only the chosen columns are sent**, under the list's own names (`name`, `town`, `state`, `phone`, `fax`,
  `county`, `specialty`, `subspecialty`, `tags`, `street`, `postal code`, `website`, `new patients`, `children`,
  `Spanish`, `doctor`, `insurer:<name>`). A list needs a `name` or a `doctor` column. At most 5,000 rows and 200 characters a cell (400 for `tags` and the
  subspecialty together, the office editor's cap), inside the API's 1 MB request limit. The browser reads only
  filled rows and columns (at most 50,000 and 300), so a cell far out or a very wide line never freezes it, and a
  workbook part that declares entities is refused. At most 400 different values of a kind are read one by one in
  the review; the rest are kept as typed and counted.
- **The spreadsheet's own values make the clinic's lists.** Nothing is left out because a value is not on a list
  the server ships. Each typed town, specialty, subspecialty, tag and insurance heading has one of three outcomes,
  decided once for every row with that value. They are the answers `GET /vocabulary/standard` gives for the same
  value (see docs/standard-names.md):
  - *standard*: a known spelling takes its standard name ("St Louis, MO" -> "St. Louis"; "PT" -> "Physical
    Therapy"), shown in the review with its office count. For a town the person can keep their own spelling.
  - *suggest*: a name several towns of the state share (shown with their counties), or a close spelling, is
    offered and applied only if the person accepts it. Every suggestion starts on "Keep ... as written"; when three
    or more values each have one suggestion, one "Use all suggestions" control accepts them together.
  - *own*: anything else is kept as typed, as the clinic's own town or specialty, and works in search and filters.
- **Tags** (services, procedures, conditions, tests) come from one column of names separated by ; or , and from
  yes/no columns whose heading is a known tag (the app turns those into the same column: the heading, for each
  row marked yes; `GET /list-import` lists the standard tag names it compares headings with). Each tag is read on its own, with the three outcomes above, and the office keeps its tags as the
  office editor does: one text with the subspecialty cell ("Sleep Medicine, Sleep Study"), each name once. Where
  the clinic's saves link names to its catalog, a known tag is linked as the editor links it; a tag of the clinic's
  own is kept in the office's text, as the editor keeps one.
- **ZIP and county** settle a town name two Census towns of the state share ("Hamilton", 08619, or Mercer County).
  Each settled town is its own line in the review, under the town it is. When they settle nothing the town is read
  as if neither were given. A town that is the clinic's own keeps the county.
- **Towns** are linked to the geography loaded with `python -m app.admin db load-reference` when it names them
  (a town's name, the name it is shown by, "Name, County", or one of its other names such as a village). In a state
  the geography does not cover, every town is the clinic's own, as typed. A town of the clinic's own works like any
  other: it is a "Town or county" option with its count, a saved search or link keeps it (`own:<id>`), and the
  office editor can pick it. Its offices have no map point. Two spellings that differ only in case,
  spacing or "St"/"Saint" are one town. A row with no town is added without one; a row with a town but no state,
  or a state that cannot be read, needs a look.
- **Insurance is insurer x line**, read against the insurance list the database holds (the U.S. list by default). A
  heading the list knows exactly ("Aetna Medicare", "TennCare", "Aetna Better Health") becomes that line, and the
  plan made is linked to it, so every clinic's plan for it has the same value; the person can keep the heading
  instead. A heading that names a known insurer alone ("Aetna") asks which lines it covers, the lines that insurer
  sells in the clinic's state first; each line chosen is a plan linked to it, and none chosen keeps one plan,
  "Aetna". A heading no insurer on the list is close to stays the clinic's own plan; when it names no line the
  review asks the same question with Commercial, Medicaid, Medicare and Duals, each its own plan ("Glimmer
  Medicaid"). A plan of the same name already there is used.
- **Repeats.** Two rows are one office when they have the same name, town and specialty and no phone, fax or street
  that differs; the repeat is listed with the row it repeats. The same name in two towns, or two departments at one
  address, stay two offices. The same rule finds offices already in the directory, which are never changed, only
  counted and listed.
- **Values are kept as the spreadsheet gives them.** New patients, children and Spanish: yes is yes, no is no;
  a yes or no followed by more ("yes - 3 month wait") is that, and a word that answers the column ("Sí", "S" for
  Spanish; "Kids only" for children; "18+" for children is no) is read. Blank or anything else ("Waitlist", "12+",
  "?") is unknown, never a guessed yes. Insurance cells: Y and N are kept against the chosen plan; blank or U is
  unknown. A ZIP or website that cannot be read is left blank and said.
- **Patient information** refuses the whole spreadsheet, naming the row (or the insurance column), never the value.

## Yes or no answers: one closed rule

An answer of taken or not taken (an insurance plan, new patients, children, Spanish) is stored only from a plain
answer. Nothing is guessed from a cell's first words, in the browser or on the server; both read cells by the same
rule (`app/plain_answers.py`, the web app's `src/lib/plainAnswers.ts`) and test it against one shared file of
cases.

- **Plain answers** are whole cells: Y, Yes, True, X, a check mark, Sí, Accepting, Open, Taken, Accepted, and
  similar phrases for yes; N, No, False, Closed, Full, Not accepting, Not taken and similar for no. Some answer one
  field only: "Kids only" and "Pediatrics" are a children yes, "Adults only" and "18+" a no; "S" and "Se habla
  español" a Spanish yes; "In network" and "PAR" a plan taken, "Out of network", "Non-par" and "Termed" not taken.
- **A plain answer with a note** ("Y - 3 month wait", "N - full until Feb", "Yes (waitlist)") keeps the answer,
  unless the note says the opposite ("Y - not until March", "Yes, but not Medicaid"): then it is unknown.
- **Everything else is unknown**: "N/A", "Not sure", "Closed Saturdays", "Full time", "0+", "Ages 0+", a cell with
  a question mark. The review counts them and shows the most common: "14 answers were not a plain yes or no and
  are left unknown: 'N/A', 'Not sure', ...". A cell never refuses the load.
- **A lone 0 or 1** is an answer only in a column that holds nothing but 0 and 1.

Headings:

- A yes or no field is matched without asking only by a plain heading of its own closed list ("New patients",
  "Accepting new pts?", "Peds", "Spanish (Y/N)"). Any other heading that points to the field is asked: the
  question shows what a Y will be loaded as ("Y is loaded as: taking new patients") with the reverse as the other
  choice. When the heading has a negative or doubtful sense ("Closed to new patients", "Pediatric exclusion",
  "Ins NOT accepted", "No Medicaid") nothing is chosen until the person answers.
- A column is read the other way round only when the person says so, and then only a plain yes or no is turned
  round; blank, unknown and "N/A" stay unknown.
- "Ages seen" and other age headings are not a children yes or no column.
- The server reads no heading but an insurer column's name: one whose name says NOT is not read at all, its answers
  left unknown and named in the review (`unread_columns`), whatever sent it.

Lists of plans in one cell:

- An entry is taken only when the whole entry is a plan's name ("Aetna", "BCBS PPO", a name of the clinic's own).
- An entry with a qualifier (a colon, dash or brackets and more words, "except", "pending", "termed", "non-par",
  "N") is not taken when the qualifier is a plain no ("Medicaid: no", "No Medicaid", "All except Medicaid",
  "Medicaid - termed"), and unknown otherwise ("Aetna (no HMO)", "Aetna - pending"), with the plan's name cleaned
  and a note in the review.
- A plan taken in one column and not in another is unknown on that row, and listed.

A column that names a doctor on some rows and a facility on others ("Dr. / Facility") is read row by row: a doctor
loads under the doctor, with the doctor listed; a facility as an office.

## Lists kept by doctor

A `doctor` cell names one or more people (separated by ; or a line break), written any common way: "Ames, Rita
MD", "Dr. Sam Bowen, D.O.", "Kim Diaz LCSW". Each is stored as the office editor stores people: a provider of the
clinic (first and last name and credentials), linked to the office, so the "Office or doctor" search finds them
and the office page lists them. One person at three offices is one provider linked three times.

- With a group or practice column as well, the group is the office and each doctor a provider at it. Rows with
  the same office name, town and specialty, and no phone, fax or street that differs, are one office with all
  their doctors. Their tags join; their insurance answers join, and where the doctors of one office differ on a
  plan the review says so and that answer is left unknown.
- With only a doctor column, each office is named after its doctor, as when an office is added by hand.
- A row with no office name but a doctor is loaded under the doctor. Only a row with neither needs a look.
- Undo of a load removes the doctors that load added, never one who was already there or is linked elsewhere.

## Undo

The load takes the clinic's list lock and makes an undo point first, in one transaction. **Advanced settings > Undo
history** lists it as "Added from a spreadsheet"; restoring it removes the offices that load added (and only
those: each load's offices carry its own key), except any office someone has changed, verified or used since. Plans the load added are hidden, never deleted; towns it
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
heading, one per line), `{column, plan_id}` (one of the clinic's plans), `{column, ref_ids}` or `{column, ref_id}`
(lines of the insurance list) or `{column, keep: true}` (the clinic's own plan even for a heading the list knows);
`answers` is `[{kind, typed, ref, choice}]`, where `ref` is the `names` entry's own key, sent back as it came, and
`choice` is `"keep"` or one of the value's suggestions (anything else is not applied). They answer the counts (`to_add`, `already_there`, `needs_look`,
`towns_added`, `plans_added`, `insurance_answers`), the rows behind them (`adding`, `already`, `look`, `blanked`,
`no_town`, each with its row number), `names` (each typed value with its kind, state, office count, outcome,
standard name, suggestions, the answer applied and its `ref`; an insurer heading that asks its lines has
`ask_lines` and each suggestion `in_state`), `new_plans`, `unclear` (the yes or no cells that were not a plain
answer, `[{text, count}]`), `unread_columns` and, after a load, `added` and `snapshot_id`.

The outcomes come from one function, `app/list_names.py`'s `suggest`, which reads `app/standard_names.py` with the
row's state, ZIP and county and the database's insurance list; the clinic's own towns are found first.
