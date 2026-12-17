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

- `us` (`insurance-tree-us-2026.2.json`): U.S. insurers by line (Commercial, Medicaid, Medicare, Duals) with the
  states where each sells the line, plus Medicare, each state's Medicaid program (MassHealth, Medi-Cal, TennCare and
  so on, or "<State> Medicaid"), TRICARE, VA health care and Self-pay, and the short names people type ("UHC",
  "BCBS RI", "STAR"). No individual plan products. `tools/build_insurers.py` builds it from public CMS and
  Medicaid.gov files: the Medicare Advantage contract and enrollment files, the special needs plan report, the
  Medicaid managed care enrollment table, the rate review filings and the medical loss ratio reports; the file
  lists each with its checksum. A Commercial line comes from the rate filings (individual and small group) and
  from the medical loss ratio reports, which cover the large group market too, so an insurer that sells mostly to
  employers (Aetna, Cigna) has its Commercial line in the states where it reports at least 1,000 covered lives.
- `sample` (`insurance-tree-sample.1.json`): the invented insurers the sample directory uses.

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
