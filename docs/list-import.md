# Loading a clinic's own spreadsheet

A Master can load the spreadsheet of offices the clinic already keeps (.xlsx or .csv) into the clinic's own
directory from the web app: **Master settings > Load a spreadsheet**, or **Load your spreadsheet** on an empty
directory. Nothing has to be reformatted first, and nothing is run on the server's shell.

## What happens

1. **Choose the file.** The web app reads it on your own computer; the file itself is never sent.
2. **Match the columns.** You see each column beside the directory field it will fill. The ones the app is sure of
   fold into one line ("14 columns matched"); the others are asked, each with sample values and the likeliest answer
   first. A list needs an office-name or a doctor column. Notes and dates are never loaded. A town, state and ZIP in
   one cell, or a phone and a fax in one cell, are split. A workbook with one sheet per specialty is read as one list.
3. **Match the insurance.** Each insurance column becomes a plan in your clinic's list, answers one you already have,
   or is left out. One "Insurance" column that lists plans by name ("Aetna; Medicaid") becomes one plan per name. A
   Y/N column that names no insurer is asked about first.
4. **Patient information.** The app checks every cell and names the rows that look like it; the server checks again.
5. **Review.** You see how many offices, doctors, towns and insurance answers will load, one question about the
   state when some rows give none, and the Load button. Below it: *Your choice* (close spellings, shared town names,
   an insurer's lines), *Tidied* (what was put into standard names), *Need a look* (rows that cannot load, with their
   row number and the reason) and *Not loaded* (columns left out). Nothing is written yet.
6. **Load.** One press. Then download the rows that were left out, with the reason beside each, fix them and load the
   file again: offices already in the directory are found, not added twice.
7. **The map.** The last page offers the map's switch ([map.md](map.md)), or says how many offices are on it so far.

To take a load back, see [Undo](#undo).

## The rules

- **Master only, own clinic only.** No route takes an organization.
- **Only the chosen columns are sent**, under the list's own names (`name`, `town`, `state`, `phone`, `fax`,
  `county`, `specialty`, `subspecialty`, `tags`, `street`, `postal code`, `website`, `new patients`, `children`,
  `Spanish`, `doctor`, `wait time`, `ages seen`, `insurer:<name>`). A list needs a `name` or a `doctor` column. At most 5,000 rows and 200 characters a cell (400 for `tags` and the
  subspecialty together and 120 for `wait time`, the office editor's caps), inside the API's 1 MB request limit. The browser reads only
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
- **Wait time** is how long a new patient waits for a visit, the same line as on the office's page. It is kept as typed: "2
  weeks", "<1 week", "None". "N/A", "Unknown" and "?" are left blank. In a column headed with one unit ("Wait (weeks)")
  the app adds it to a bare number: "4" is sent as "4 weeks". A wait that is only a date ("3-Feb") is kept and named in
  the review, because a spreadsheet program can turn "2-3" into one. So is a wait that is only a number ("4") in a column
  whose heading names no unit.
- **Ages seen** are the ages the whole office sees, as a range or up to four: "5 to 12", "Ages 5 through 12", "18 and
  over", "18+", "18 plus", "Under 18", "<18", "Birth to 5", "6 months to 4 years", "Adults", "Adults (18+)", "All
  ages", or "0 to 12; 65 and over" with ";" between two. The last age is included, so "5 to 12" is until the 13th
  birthday; only "0 to 3" by itself is until the third, as early childhood programs use it. "Over 18" is 18 and over,
  as adults; "over" a younger age could start at that age or the next, so it is not read. An office page reads them
  back in its own words ("Ages 5 through 12"). "5-12" is read too, but a spreadsheet program can turn it into a date.
  A cell that cannot be read so ("Children", "ask"), or ranges that overlap, leaves the ages blank. The review lists
  how each different cell was read, with its number of offices, and names each row whose ages could not be read, with
  the office and what was typed.
- **Ages and the children answer.** A row that says no to children beside ages that start below 18, or yes beside ages
  that start at 18 or later, keeps its answer, has its ages left blank, and is named in the review.
- **A blank cell never clears anything.** A load adds offices and never changes one already there, so neither a blank
  nor a filled cell touches what an office already has. On a new office a blank cell leaves the field blank.
- **Rows of one office.** Where a row repeats an office above it, its wait time and ages fill what the rows above left
  blank. Ages that differ leave the office's ages blank; a wait that differs is not used, and the first one is kept. Both
  are named in the review. A children answer in one row is held against the ages in another in the same way.
- **Patient information** refuses the whole spreadsheet, naming the row (or the insurance column), never the value.

## Yes or no answers: one closed rule

An answer of taken or not taken (an insurance plan, new patients, children, Spanish) is stored only when the WHOLE
cell is a plain answer. Nothing is read from part of a cell, in the browser or on the server; both use the same
rule (`app/plain_answers.py`, the web app's `src/lib/plainAnswers.ts`) and test it against one shared file of
cases, with a property test of thousands of answers followed by a separator and more words.

- **Plain answers** are whole cells from closed lists, with case, accents, spacing and a final period set aside:
  Y, Yes, True, X, a check mark, Sí, Accepting, Open, Taken, Accepted for yes; N, No, False, Closed, Full,
  Not accepting, Not taken for no. Some answer one field only: "Kids only" is a children yes, "Adults only" and
  "18+" a no; "S" and "Se habla español" a Spanish yes; "In-network" a plan taken, "Non-par" and "Termed" not.
- **Everything else is unknown**: a plain answer with more words ("Y - 3 month wait", "Yes - 18 and up",
  "Si - solo ingles"), "N/A", "Not sure", "Closed Saturdays", "0+", a cell with a question mark. No cell ever
  refuses the load.
- **The review asks** each such value once, under Your choice, with its column and office count
  ("Accepting New Pts?: 'yes - 3 month wait', 1 office"): Yes, No, or Leave unknown, which it starts on. An answer
  is sent as a plain yes or no for every row with that value. The server reports what is left as `unclear`.
- **A lone 0 or 1** is an answer only in a column that holds nothing but 0 and 1.

Headings:

- A yes or no field is matched without asking only by a heading of its own closed list ("New patients",
  "Accepting new pts?", "Peds", "Spanish (Y/N)"). Any other heading that points to it ("Closed to new patients",
  "Spanish interpreter needed") is asked, nothing chosen: "Y is loaded as: taking new patients", or the reverse.
- "Age" alone is asked, never matched as the ages seen: such a column may hold a patient's age.
- A single-plan column is matched without asking only when its whole heading is a plan or program the standard
  list knows (or one of the clinic's own plans), or it sits under an insurer group heading. Any other heading,
  including a known plan with more words ("Medicaid termed", "Aetna dropped"), is asked, nothing chosen.
- A column is read the other way round only when the person says so, and then only a plain yes or no is turned
  round.
- The server reads no heading but an insurer column's name: one whose name says NOT is not read at all, its answers
  left unknown and named in the review (`unread_columns`), whatever sent it.

Lists of plans in one cell:

- An entry is taken only when the whole entry is a plan's name: a known insurer or line ("Aetna", "BCBS PPO"), or a
  name with no known insurer in it, kept as the clinic's own plan.
- An entry with a plain no qualifier ("Medicaid: no", "No Medicaid", "All except Medicaid", "Medicaid - termed")
  is not taken. Any other entry ("Aetna (no HMO)", "Aetna - pending", "Aetna inactive", "Aetna until 2024") is asked
  in the review as that plan, never a new plan taken.
- A plan taken in one column and not in another is unknown on that row, and listed.

A column that names a doctor on some rows and a facility on others ("Dr. / Facility") is read row by row: a doctor
loads under the doctor, with the doctor listed; a facility as an office.

## Offices in more than one state

An insurance heading is read in the states of the rows that use it, never in one state for the whole list.

- A name whose standard meaning depends on the state ("Medicaid", "BCBS", "Blue Cross") is changed by itself only
  when every row that uses it is in one state. Otherwise it starts as written (the clinic's own plan "Medicaid")
  and the review asks once: "Your offices are in 3 states. Which Medicaid is this?", with Keep "Medicaid" as
  written (the default), the most common state's plan for all ("New York Medicaid for all"), or Each office's own
  state.
- Each office's own state stores, row by row, that state's line of the list ("Rhode Island Medicaid" in RI); where
  the name means an insurer but no line ("BCBS" is Florida Blue in Florida), that insurer as a plan of the clinic's
  own; where the state has neither, the name as written.
- A name that says its state ("Florida Medicaid") or means the same everywhere ("Medicare", "Aetna") is read as
  before. An insurer's lines are marked as not sold only when none of the states of its rows has them.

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

## Your own list, downloaded

**Download your list**, on the same tab, saves the clinic's whole list as `referralfinderx-offices.csv`: every open
office, one row each, under the column names above, with one `insurer:<name>` column for each plan. The columns match
by themselves when the file is chosen again, and loading it into an empty directory gives the same offices.

The app knows the file by its header row, which has every column (a file from a server before `wait time` and `ages
seen` lacks those two and is still known), and tells the server (`own_list`). The rules here are for that file only; any
other spreadsheet is read as described above.

- **Cells are taken as written.** A street is not split and a phone number is not rewritten. Names still go through
  the review.
- **Longer cells.** A name or subspecialty may have 400 characters, a street 300, a website 500 and a doctor cell
  10,000.
- **Plans keep their names.** "Takes Medicaid?" or "Non-Medicaid" is a plan of that name, with its answers. A plan
  named exactly as a line of the insurance list is linked to that line; any other is your own plan.
- **Formulas.** A cell that starts with =, +, - or @ gets an apostrophe in front, so a spreadsheet program shows it as
  text. The load takes that apostrophe off again.
- **Doctors** are written as "Rita Ames, MD", with ";" between two. Credentials that would not be read that way go in
  brackets, "Rita Ames [LMHCA]", and are kept as they are.
- **Wait time** is what the office has, "N/A" included. **Ages seen** are in the words of the office page, with " · "
  between two ranges, and are read back as the same ranges. Where the children answer goes against them, both are
  kept and the review names the row.
- **Line breaks** in a cell, and several spaces in a row, are read back as one space.
- **Not in the file:** closed offices, hidden plans, notes, ages for one program or one doctor, where the ages came from,
  an office's second and later specialties, site labels, NPI and license numbers, links to a group or practice, your own
  columns and the dates offices were checked. The file is not a backup; see
  [upgrade-and-backup.md](upgrade-and-backup.md).
- **What the load leaves out or joins.** An office with a name and nothing else is in the file, but is not loaded. Two
  offices with the same name, town and specialty load as one when they have no different phone, fax or street: one of
  them has none, or only their site labels differ.
- **More than 5,000 offices** must be split to be loaded: keep the column names at the top of each part, and load the
  parts one after another.

## Undo

The load takes the clinic's list lock and makes an undo point first, in one transaction. **Advanced settings > Undo
history** lists it as "Added from a spreadsheet"; restoring it removes the offices that load added (and only
those: each load's offices carry its own key), except any office someone has changed, verified or used since. Plans the load added are hidden, never deleted; towns it
added stay (they hold no office).

## What is recorded

Each office gets a history row, "Added from your list". The load writes one `directory.list_loaded` row in the
clinic's Logs with counts only: rows, to add, already there, needs a look, towns and plans added, insurance answers
and the undo point's id. A download writes one `directory.list_exported` row with the number of offices and plans.
Never a cell, a column name or a file name.

## The routes

| Method | Path | Least role | What it does |
|---|---|---|---|
| GET | `/list-import` | Master | The clinic's open office count, its towns' states, whether the town list is loaded, and the names of the columns this server takes (`columns`). |
| POST | `/list-import/preview` | Master | What a load would do. Writes nothing. |
| POST | `/list-import/apply` | Master | The load. |
| POST | `/list-export` | Master | The clinic's whole list as a CSV file. No body. |

Both `/list-import` POST routes take `{columns, rows, state, plans, answers, own_list}`: `own_list` is true only for
the clinic's own downloaded list; `state` is the two-letter state for rows that give none; `plans` has one entry per
`insurer:` column: `{column}` or `{column, lines}` (the clinic's own plan by the heading, one per line), `{column, plan_id}` (one of the clinic's plans), `{column, ref_ids}` or `{column, ref_id}`
(lines of the insurance list) or `{column, keep: true}` (the clinic's own plan even for a heading the list knows);
`answers` is `[{kind, typed, ref, choice}]`, where `ref` is the `names` entry's own key, sent back as it came, and
`choice` is `"keep"` or one of the value's suggestions (anything else is not applied). They answer the counts (`to_add`, `already_there`, `needs_look`,
`towns_added`, `plans_added`, `insurance_answers`), the rows behind them (`adding`, `already`, `look`, `blanked`,
`no_town`, each with its row number), `names` (each typed value with its kind, state, office count, outcome,
standard name, suggestions, the answer applied and its `ref`; an insurer heading that asks its lines has
`ask_lines` and each suggestion `in_state`), `new_plans`, `unclear` (the yes or no cells that were not a plain
answer, `[{text, count}]`), `unread_columns` and, after a load, `added` and `snapshot_id`. `ages_read` is how each
different ages cell was read, `[{typed, read_as, offices}]`. Each `blanked` entry has the office's `name`, the `field`,
what was `typed` and the `reason` in words (empty when the cell simply could not be read).

A column the server does not know refuses the list, so the web app offers `wait time` and `ages seen` only when `columns`
names them; a server from before the two answers no `columns`.

The outcomes come from one function, `app/list_names.py`'s `suggest`, which reads `app/standard_names.py` with the
row's state, ZIP and county and the database's insurance list; the clinic's own towns are found first.
