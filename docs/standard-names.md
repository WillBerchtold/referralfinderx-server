# Standard names

When someone types a specialty, a tag, an insurance heading or a town, the API offers the standard name for it.
There are three outcomes, and only the first changes anything:

1. **A known spelling becomes the standard name**, and the person sees the change. "Pain mgmt" becomes Pain
   Management, "Peds GI" becomes Pediatric Gastroenterology, "BCBS RI Medicare" becomes Blue Cross & Blue Shield of
   Rhode Island — Medicare, "Jamaica Plain" becomes Jamaica Plain (Boston).
2. **A close or ambiguous value gets a suggestion**, which the person accepts or declines. A typo ("Cardiolgy"), a
   name left to a person's judgment ("Orthopedic Surgery" next to Orthopedics), an insurer without its line
   ("Aetna": which line?), a town two places share ("Springfield" in Pennsylvania). Nothing is applied for them.
   A typo keeps its first letter and nearly its length, so a real word that merely looks alike is not one:
   "Radiology" is never offered as Audiology or Cardiology, and "Biology" or "Theology" get no suggestion.
3. **Nothing close: the value is kept as typed.** It is the clinic's own name, and it shows in the directory and its
   filters like any other.

## The read route

`GET /vocabulary/standard?value=…&kind=…` (any signed-in role) answers

```json
{"value": "Peds GI", "kind": "subspecialty", "outcome": "standard",
 "standard": {"name": "Pediatric Gastroenterology", "key": "subspecialty:pediatric-gastroenterology", "kind": "subspecialty"},
 "changed": true, "suggestions": [], "reason": ""}
```

`kind` is `specialty`, `subspecialty`, `tag`, `insurance` or `town`. `state` (two letters) settles towns and
insurers that sell only in some states; `zip` and `county` settle towns. `outcome` is `standard`, `suggestion` or
`none`. The answer comes only from files and tables every clinic shares (the vocabulary, the insurance list, the
geography), so it is the same for every clinic, and nothing is sent to an outside service. The add and edit screens
and the spreadsheet load call the same function, `app/standard_names.py`.

## Where the names come from

- **Specialties and tags**: `app/vocabulary.json`. The names people type for them ("Heart doctor", "Dermatologist",
  "Peds Cards") and the names added for referral desks (dental, vision, behavioral health, therapy, equipment) are
  in `app/vocabulary_sources/standard-names.json`; `tools/apply_standard_names.py` adds them to the vocabulary and
  never changes or removes a name that is there. Every kind of place a clinic sends patients to has standard
  names: primary care, radiology and imaging, pharmacy, urgent care, laboratories, occupational medicine, anesthesiology, skilled
  nursing, surgery and endoscopy centers, general dentistry and the like are standard names too, and so are tags
  such as MRI, CT Scan, X-Ray, Ultrasound, Mammography and Wound Care. The file also lists every Medicare specialty
  and the vocabulary name that carries it, or that it is not a place a clinic sends a patient (a role inside a
  practice such as a nurse practitioner, a billing category, a hospitalist, a store).
- **Insurance**: the list the database holds (`db load-reference`, below). It says which insurers exist and where
  they sell, never who accepts them.
- **Towns**: the geography reference (`docs/data-model.md`).

## Two insurance lists

`app/data/insurance/` holds two lists, and a database holds exactly one:

- `us` (`insurance-tree-us-2026.5.json`): U.S. insurers by line (Commercial, Medicaid, Medicare, Duals) with the
  states where each sells the line, plus Medicare, each state's Medicaid program (MassHealth, Medi-Cal, TennCare and
  so on, or "<State> Medicaid"), TRICARE, VA health care and Self-pay, and the other names people type ("UHC",
  "BCBS RI", "STAR", an insurer's legal names). No individual plan products. `tools/build_insurers.py` builds it from public CMS and
  Medicaid.gov files (the table below); the file lists each with its checksum. A Commercial line comes from the rate filings (individual and small group) and
  from the medical loss ratio reports, which cover the large group market too, so an insurer that sells mostly to
  employers (Aetna, Cigna) has its Commercial line in the states where it reports at least 1,000 covered lives.
- `sample` (`insurance-tree-sample.1.json`): the invented insurers the sample directory uses.

### Where the U.S. list comes from

| Part of the list | Source | Year of the data |
|---|---|---|
| Medicare and Duals lines | CMS Medicare Advantage monthly enrollment by contract, and by state, county and contract (abridged); CMS special needs plan comprehensive report | December 2026 |
| Medicaid lines, most states | Each state's Managed Care Program Annual Report (MCPAR) for performance year 2025, comprehensive managed care programs only (Medicaid.gov, public access to state-submitted MCPARs); reporting periods end between June and December 2025 | 2025 |
| Medicaid lines, states with no 2025 report | Medicaid.gov Managed Care Enrollment by Program and Plan (table 4): Delaware, Idaho, New York, Oregon and Tennessee, and the programs Hoosier Care Connect (Indiana), Minnesota Senior Care Plus and New Jersey's FIDE SNP | 2024 |
| Commercial lines, individual and small group | CMS rate review filings (URR public use file) | plan year 2027 |
| Commercial lines, large group | CMS medical loss ratio public use file (the newest posted) | 2024 |

The list's `sources` entry `medicaid_reports_2025` says, state by state, which year its Medicaid plans come from
("2025", "2024", or "2025, 2024" when only some of its programs filed a 2025 report). A plan the 2025 report
names differently from the 2024 table (a prefix, a legal name) keeps its 2024 entry; the matches are listed in
`tools/medicaid_mcpar.py` (SAME_AS). The list's `successors` names, for an insurer or line an earlier version
had, the one that took its place, so `db upgrade-reference` can move a clinic's plan (see
`docs/upgrade-and-backup.md`).

### One insurer per brand, by its everyday name

An insurer is shown by the name people use for it ("Anthem", "Ambetter", "Florida Blue", "Medical Mutual",
"Sunshine Health"), with the legal and marketing names its filings carry kept underneath as other names
("Community Insurance Company", "Celtic Insurance Company", "Sunshine State Health Plan"), so either is found. The
build decides which filings are one insurer in this order:

1. The federal files' own columns: a Medicare contract's marketing name before its legal name, a loss ratio
   report's marketing name before its company name, and that report's parent group for Commercial filings
   (Elevance's companies in Anthem's states are Anthem; Centene's are Ambetter; UnitedHealth's are UnitedHealthcare,
   except the brands that sell under their own names, such as Oxford). A rate filing takes the group of its HIOS
   issuer id.
2. A written table, `tools/sources/insurer-brands.json`: for each brand, its everyday name, the companies that are
   it, the names people use for it, and the public page read for the entry (the insurer's own site, or the Blue
   Cross Blue Shield Association's list of companies by state). Two different companies are never one insurer:
   Priority Partners (Maryland) is not Priority Health (Michigan), iCare (Wisconsin) is not Independent Health (New
   York), and Health Choice Utah is not AZ Blue Health Choice.
3. A plain spelling double in the files ("Superior Health Plan" and "Superior HealthPlan") joins the one the list
   keeps (`DOUBLES` in `tools/build_insurers.py`).

Blue plans follow the Association's list. A Blue name for several states ("Blue Cross and Blue Shield of IL, NM, OK,
TX", or Health Care Service Corporation's filings) is split into each state's own plan, and a Blue plan's lines
stay in the states the Association lists it for (members it reports elsewhere are retirees on employer plans).
Plain "BCBS", "Blue Cross", "Blue Shield" or "Blue Cross Blue Shield" with a state means that state's Blue plan
("BCBS" in Florida is Florida Blue). Where two or more share a state (California, Washington, New York,
Pennsylvania, Missouri, Kansas, Idaho, Virginia) the answer suggests each of them, except that California's,
Idaho's and Washington's plain "Blue Cross" and "Blue Shield" each name one.

`tests/data/front-desk-insurers.json` lists, for every state, DC and Puerto Rico, the insurers a front desk names:
the five largest Commercial insurers by covered lives, every Medicaid managed care plan (typed as the state names
it), the five largest Medicare Advantage insurers, and plain "BCBS" where one Blue plan serves the state. Each must
give its insurer, or ask only which line; with the line typed too, it must give that line.

### Short names, the clinic's state, and retired names

`app/vocabulary_sources/insurer-other-names-us.json` adds the short names people type that the federal files do not
carry ("LA Care", "HPN", "MPC", "OHP", "HUSKY", "Railroad Medicare"), each with the public page read for it. An entry
can be tied to one line ("UHC Community Plan" is UnitedHealthcare's Medicaid plan), to one state ("BCBSM" is Blue
Cross Blue Shield of Michigan in Michigan, while in Minnesota the letters are that state's Blue plan; "HIP" is
EmblemHealth in New York and the Healthy Indiana Plan in Indiana), or both ("Passport" in Kentucky is Molina's
Medicaid plan). A retired name ("Optima", "AllWays", "BMC HealthNet", "Empire", "Allwell") is marked `former`: it
only ever suggests the plan that took its place, and the reason says it is a former name.

An insurer that sells in the clinic's state always comes before one that does not. When the name typed is an
insurer the list holds only elsewhere, a close insurer in the state is suggested first ("Select Health" in South
Carolina is Select Health of South Carolina, not Utah's Select Health); with none, the other insurer is suggested
with the reason saying it is not in that state. Networks and administrators that are not insurers on the list
(MultiPlan, PHCS, UMR, Optum, GEHA, a state employee plan, workers' compensation) are kept as the clinic typed them.

`tests/data/typed-shorthand-insurers.json` holds 225 names typed from outside the list, each with the answer it must
give in its state, including "none" where keeping the clinic's words is right.

### Refreshing the U.S. list

1. Download the newest files into one empty folder: the three Medicare files for the latest month and the newest
   rate review and loss ratio files from cms.gov, the managed care enrollment table from download.medicaid.gov,
   and the newest MCPAR bundle (`mcpars-reports-by-performance-year<year>.zip`) from medicaid.gov. Update the file
   names and checksums in `SOURCES` (`tools/build_insurers.py`) and `BUNDLE` (`tools/medicaid_mcpar.py`).
2. For a new MCPAR year, point each state's comprehensive programs at its new reports in `PROGRAMS`
   (`tools/medicaid_mcpar.py`) and run `python3 tools/medicaid_mcpar.py --src <folder>` (it needs `pdftotext`
   from Poppler). Compare the plans it writes to `tools/sources/medicaid-mcpar-<year>.json` with the current list
   and add a SAME_AS line for each plan that is only spelled differently, so it keeps its id.
3. Add to `SUCCESSORS` (`tools/build_insurers.py`) any dropped insurer that was renamed, and to `MERGED` any that
   became part of another (its lines move to the same lines of that insurer), with the source that says so. A new
   company of a known brand goes into `tools/sources/insurer-brands.json` with the page that says so. The build
   stops when the table names a brand no source lists. Remake `tests/data/front-desk-insurers.json` and
   `tests/data/typed-shorthand-insurers.json` and read them.
4. Raise `VERSION`, run `python3 tools/build_insurers.py --src <folder>`, and pin the new version and checksum in
   `LISTS` (`app/insurer_reference.py`). Running it twice gives the same file.

A clinic following the first-run steps loads the real list, the default:

```sh
python -m app.admin db load-reference
```

The sample directory asks for the invented one with `--insurance sample`. A database that holds one list never takes the other:
`load-reference` refuses, and `db upgrade-reference` moves a database only to a newer version of the list it holds.

## Renaming a clinic's own name

A Master or Advanced user can later rename one of the clinic's own names to a standard one everywhere it is used,
with the catalog routes that already exist: `PATCH /specialties/rename` and `POST /specialties/merge` for
specialties, `PATCH /subspecialties/rename` and `POST /subspecialties/merge` for subspecialties and tags. A rename
or merge target must be a standard name, and an undo point is kept. Insurance plans are not renamed: a plan's name
is the list's, so a clinic picks the line from the list instead.
