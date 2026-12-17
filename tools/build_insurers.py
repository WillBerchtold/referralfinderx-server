"""Remake the U.S. insurance list (app/data/insurance/insurance-tree-us-2026.3.json) from public federal files.

    python3 tools/build_insurers.py --src DIR [--out app/data/insurance]

DIR holds the files of SOURCES under the names given there; each is checked against its sha256 first. Nothing is
downloaded. Two builds from the same files give the same bytes.

It says which insurers exist and in which states each sells a line, never who accepts them:

* Medicare line: each Medicare Advantage contract (CMS Monthly Enrollment by Contract: local and regional plans,
  cost and PFFS and MSA plans; employer-only and PACE contracts left out) under its marketing name, in the states
  where it has members (CMS MA enrollment by state, county and contract).
* Duals line: the contracts with a dual-eligible special needs plan (CMS SNP Comprehensive Report), in the states
  that report lists.
* Medicaid line: each comprehensive managed care plan of 2024 (Medicaid.gov Managed Care Enrollment by Program and
  Plan; dental, transportation, behavioral-only, PACE and PCCM programs left out), in its state.
* Commercial line: each company that filed individual or small group rates (CMS Unified Rate Review public use
  file), in its state, under its "doing business as" name when the filing gives one; and each company that reported
  at least 1,000 covered lives in a state's comprehensive individual, small group or large group market for 2024
  (CMS Medical Loss Ratio public use file), in that state, under its marketing name when the report gives one.
  The large group market is where insurers such as Aetna and Cigna sell to employers.
* Programs: Medicare, each state's Medicaid program ("<State> Medicaid", or the whole program's public name such as
  MassHealth when the federal files use it; programs inside it such as STAR become other names), TRICARE, VA health
  care and Self-pay.

One insurer is one brand: names are compared after legal words ("Inc.", "Company", "Insurance Company", "Health
Plan" ...) and line words ("Medicare", "Medicaid", "Advantage") are taken off, so "Aetna Life Insurance Company"
and "Aetna Medicare" are one insurer, Aetna. A Blue Cross or Blue Shield name keeps its state ("of Alabama"): each is
its own company. Nothing else is merged. Individual plan products are never listed.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from build_geography import xlsx_rows  # noqa: E402

VERSION = "us-2026.3"
# An id an earlier version listed and this one no longer does -> the id that took its place (renamed or merged), with
# the source that says so. `db upgrade-reference` moves a clinic's plan from the old line to the new one. Kept
# across versions: an id is never reused. A dropped id with no successor here simply ended.
SUCCESSORS = {
    "amerigroup": ("wellpoint", "2025 state reports (DC, NJ, WA): Amerigroup's Medicaid plans are named Wellpoint"),
    "amerigroup.medicaid": ("wellpoint.medicaid", "the same"),
    "hap-empowered": ("hap-caresource", "2025 Michigan report: HAP Empowered is no longer listed; HAP CareSource is"),
    "hap-empowered.medicaid": ("hap-caresource.medicaid", "the same"),
    "nd-expansion": ("blue-cross-and-blue-shield-of-north-dakota",
                     "2025 North Dakota report: Blue Cross Blue Shield of North Dakota is the expansion's plan"),
    "nd-expansion.medicaid": ("blue-cross-and-blue-shield-of-north-dakota.medicaid", "the same"),
    "clear-health-alliance": ("simply-healthcare-plans",
                              "2024 Florida table: 'Simply dba Clear Health Alliance'; 2025 lists Simply only"),
    "clear-health-alliance.medicaid": ("simply-healthcare-plans.medicaid", "the same"),
}
OUT = ROOT / "app" / "data" / "insurance"
MCPAR = ROOT / "tools" / "sources" / "medicaid-mcpar-2025.json"   # written by tools/medicaid_mcpar.py
CMS = "https://www.cms.gov/files/zip/"
SOURCES = [
    {"name": "ma_contracts", "file": "monthly-enrollment-contract-december-2026.zip",
     "url": CMS + "monthly-enrollment-contract-december-2026.zip",
     "sha256": "ff6cc3ea25d8ae3ab2b343138632f34abb9c8331ae5c23d78950946a35179f6e"},
    {"name": "ma_states", "file": "ma-enrollment-state-county-contract-december-2026-abridged-version-exclude-rows-"
                                  "10-or-less-enrollees.zip",
     "url": CMS + "ma-enrollment-state-county-contract-december-2026-abridged-version-exclude-rows-10-or-less-"
                  "enrollees.zip",
     "sha256": "30b67af6cf189d9abdeac6cf421b7212bc37a3833242604fa34c800640611206"},
    {"name": "snp", "file": "snp-comprehensive-report-december-2026.zip",
     "url": CMS + "snp-comprehensive-report-december-2026.zip",
     "sha256": "afa98e8fa30cf1375a40de87853211ff4b432222e98aa4858e988f9ea9025173"},
    {"name": "medicaid_plans", "file": "mc-program-plan-2024.csv",
     "url": "https://download.medicaid.gov/data/managed-care-enrollment-by-program-and-plan2024-table4.csv",
     "sha256": "5de41a08f10bf3cb39135d63e224fec77283f502ab0907774263a03a45bf887c"},
    {"name": "rate_review", "file": "urr-puf-2027.zip", "url": CMS + "urr-puf-2027.zip",
     "sha256": "4ede85770aad3f85ceb3c1b038a37dc994f4c80e1ec8a27f2425ca304c79ba94"},
    {"name": "mlr", "file": "mlr-public-use-file-2024.zip", "url": CMS + "mlr-public-use-file-2024.zip",
     "sha256": "d2fe4d2e805cf6c6363f3406450019dc134eef23909ac608f169872de679d595"},
]
# Covered lives a company must report in a state's comprehensive individual and group markets to sell there: fewer
# is a closed book running off (an insurer that left the market still reports its last members).
MLR_MIN_LIVES = 1000

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico",
}
BY_NAME = {v.casefold(): k for k, v in STATES.items()}

# A state's Medicaid program is listed as "<State> Medicaid", or under the public name below when that name is the
# whole program's; the other names are programs inside it (shown as other names of the state's program). A name is
# used only when it appears in the Medicaid.gov table or the SNP report (the build checks; a name not found there is
# left out), the long form after "=" counting for the short one.
PROGRAM_NAMES = {
    "AZ": "AHCCCS=Arizona Health Care Cost Containment System", "CA": "Medi-Cal", "HI": "Med-QUEST",
    "KS": "KanCare", "MA": "MassHealth", "ME": "MaineCare", "MO": "MO HealthNet", "NJ": "NJ FamilyCare",
    "OK": "SoonerCare", "OR": "Oregon Health Plan", "TN": "TennCare", "WA": "Apple Health",
}
INNER_PROGRAMS = {
    "DE": ["Diamond State Health Plan"], "FL": ["Statewide Medicaid Managed Care"], "GA": ["Georgia Families"],
    "IA": ["IA Health Link"], "IL": ["HealthChoice Illinois"],
    "IN": ["Hoosier Healthwise", "Healthy Indiana Plan", "Hoosier Care Connect"], "LA": ["Healthy Louisiana"],
    "MI": ["Healthy Michigan Plan"], "MN": ["Medical Assistance"], "MS": ["MississippiCAN"],
    "NE": ["Heritage Health"], "NM": ["Turquoise Care"], "OH": ["MyCare Ohio"], "PA": ["HealthChoices"],
    "RI": ["RIte Care"], "SC": ["Healthy Connections"], "TX": ["STAR", "STAR+PLUS", "STAR Kids", "STAR Health"],
    "VA": ["Medallion"], "WI": ["BadgerCare Plus"], "WV": ["Mountain Health Trust"],
}

# Short names people type for an insurer, each tied to the one brand it names (by its key). The build refuses an
# alias whose brand is not in the list.
ALIASES = {
    "UHC": "unitedhealthcare", "United": "unitedhealthcare", "United Healthcare": "unitedhealthcare",
    "UnitedHealth": "unitedhealthcare", "Kaiser": "kaiser permanente", "KP": "kaiser permanente",
    "BCBS": None,  # never one insurer: each state's Blue plan is its own company
    "Harvard Pilgrim": "harvard pilgrim", "HPHC": "harvard pilgrim", "Tufts": "tufts", "THP": "tufts",
    "NHP": "neighborhood", "Molina": "molina", "Centene": None, "Humana": "humana", "Aetna": "aetna",
    "Cigna": "cigna", "Anthem": ("anthem", "anthem blue cross and blue shield"), "Wellcare": "wellcare", "Ambetter": "ambetter", "Oscar": "oscar",
    "Highmark": "highmark", "EmblemHealth": "emblemhealth", "Emblem": "emblemhealth", "Fidelis": "fidelis care",
    "Healthfirst": "healthfirst", "CareSource": "caresource", "Devoted": "devoted", "Medica": "medica",
    "SCAN": "scan", "Priority": "priority", "Geisinger": "geisinger", "Independence": "independence",
    "IBX": "independence",
}
LINES = ("Commercial", "Medicaid", "Medicare", "Duals")
MIN_STATE_SHARE = 0.01
# Brand keys that are the same brand under another legal name.
SAME_BRAND = {"kaiser foundation": "kaiser permanente", "kaiser": "kaiser permanente",
              "united healthcare": "unitedhealthcare", "unitedhealth": "unitedhealthcare"}  # applied to a key's start
DISPLAY = {"kaiser permanente": "Kaiser Permanente", "unitedhealthcare": "UnitedHealthcare", "cigna": "Cigna",
           "molina": "Molina Healthcare", "ambetter": "Ambetter", "oscar": "Oscar Health",
           "health care service": "Health Care Service Corporation", "anthem": "Anthem", "medica": "Medica"}
# Multi-state brands whose longer names ("Aetna Better Health", "Humana Healthy Horizons", "UnitedHealthcare of the
# Midlands") are one insurer with them. No other name is folded into a shorter one.
FOLD_INTO = {"aetna", "anthem", "anthem blue cross and blue shield", "unitedhealthcare", "wellcare", "humana",
             "molina", "kaiser permanente", "ambetter", "cigna", "oscar", "caresource", "tufts", "harvard pilgrim",
             "amerihealth caritas", "wellpoint", "highmark", "highmark blue cross and blue shield", "medica",
             "healthfirst", "devoted", "alignment", "scan", "emblemhealth", "fidelis care", "healthpartners",
             "priority", "geisinger", "independence blue cross", "point32health", "carefirst", "premera blue cross",
             "regence blueshield", "regence blue cross and blue shield", "healthy blue", "blue shield of california"}
# One-word keys too common to stand for a brand when folding longer names into shorter ones.
NOT_A_BASE = {"health", "care", "community", "partners", "select", "total", "first", "blue", "premier", "senior",
              "family", "national", "american", "united", "medical", "quality", "peoples", "the", "new", "true",
              "smart", "advantage", "complete", "alliance", "central", "southern", "northern", "western", "eastern",
              "healthy", "better", "choice", "prime", "optimum", "simply", "secure", "superior", "wellness"}

_LEGAL = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|companies|llc|l\s?l\s?c|ltd|plc|lp|pc|na|"
    r"of america|usa|us)\b\.?", re.I)
_GENERIC = ("health and life insurance company", "life and health insurance company", "health and life",
            "life and health", "health insurance company", "life insurance company", "insurance company", "insurance companies",
            "insurance", "health plans", "health plan", "healthplans", "healthplan", "health care plan",
            "health services", "health network", "health maintenance organization", "hmo", "ppo", "pos",
            "assurance", "benefit", "benefits", "of the", "plan", "plans", "a pa corp")
_LINE_WORDS = ("medicare advantage", "medicare", "medicaid", "advantage", "dual", "d snp", "senior", "community plan",
               "vip care plus", "vip care", "for seniors")


def _check(path: Path, want: str) -> Path:
    if not path.is_file():
        sys.exit(f"missing source file: {path.name}")
    got = hashlib.sha256(path.read_bytes()).hexdigest()
    if got != want:
        sys.exit(f"{path.name}: sha256 {got} is not the expected {want}")
    return path


def _zip_csv(path: Path, suffix: str):
    with zipfile.ZipFile(path) as zf:
        name = next(n for n in zf.namelist() if n.endswith(suffix))
        text = zf.read(name).decode("latin-1")
    return list(csv.DictReader(io.StringIO(text)))


def _fold(text: str) -> str:
    text = re.sub(r"\(.*?\)", " ", text or "")
    text = text.replace("&", " and ").replace("’", "'")
    text = re.sub(r"[^A-Za-z0-9' ]+", " ", text).casefold()
    return " ".join(text.replace("'", "").split())


def _qualifier(name: str) -> str:
    """A plan name without its county, region or program after a slash, a spaced dash or ", previously"."""
    name = re.split(r"\s*/|\s+[-–]\s+|,\s*previously\b", name or "", maxsplit=1, flags=re.I)[0]
    return name.strip()


def display(name: str) -> str:
    """A source's name as shown: "dba" name when given, parentheses, legal words and line words taken off."""
    name = " ".join((name or "").split())
    m = re.search(r"\b(?:dba|d/b/a)\b\.?\s*(.+)$", name, re.I)
    if m:
        name = m.group(1)
    name = _qualifier(name)
    name = re.sub(r",\s*an?\s+(?:mutual|reciprocal)\b.*$", "", name, flags=re.I)   # ", a Mutual Legal Reserve Company"
    if name.isupper() and len(name) > 6:                                            # "BLUE CROSS & BLUE SHIELD OF ..."
        name = " ".join(w if w in ("HMO", "PPO", "EPO", "USA") or (w.isalpha() and not re.search("[AEIOU]", w))
                        else w.lower() if w in ("OF", "AND", "THE", "FOR") else w.capitalize() for w in name.split())
    name = re.sub(r"\(.*?\)", "", name)
    name = re.sub(r",?\s*\b(Inc|Incorporated|Corp|Corporation|LLC|L\.L\.C|Ltd)\b\.?", "", name, flags=re.I)
    short = re.sub(r"\s+(Medicare Advantage Plans?|Medicare Advantage|Medicare Plans?|Medicare|Medicaid)$", "",
                   name.strip(" ,."), flags=re.I)
    if short.casefold() in NOT_A_BASE:
        short = name
    return " ".join(short.split()).strip(" ,.-")


def _without_state(name: str) -> str:
    """A multi-state brand's name without a trailing "of <State>" one company of it carries."""
    m = re.match(r"^(.*?)\s+of\s+(?:the\s+)?(.+)$", name)
    if m and not _is_blue(name.casefold()) and (m.group(2).casefold() in BY_NAME or m.group(2).upper() in STATES
                                                or m.group(2) in ("CA", "Colo", "NW")):
        return m.group(1)
    return name


def brand_key(name: str) -> str:
    """The comparison form that decides which names are one insurer (see the module docstring)."""
    m = re.search(r"\b(?:dba|d/b/a)\b\.?\s*(.+)$", name or "", re.I)
    if m:
        name = m.group(1)
    k = _fold(_qualifier(name))
    k = re.sub(r"\bblue ?cross (and )?blue ?shield\b", "blue cross and blue shield", k)
    k = re.sub(r"\bbluecross\b", "blue cross", re.sub(r"\bblueshield\b", "blue shield", k))
    whole = " ".join(_LEGAL.sub(" ", k).split())
    k = re.sub(r"\bof (" + "|".join(a.casefold() for a in STATES) + r")\b",
               lambda x: "of " + STATES[x.group(1).upper()].casefold(), k)
    blue = "blue cross" in k or "blue shield" in k
    k = _LEGAL.sub(" ", k)
    for w in _LINE_WORDS:
        k = re.sub(rf"\b{w}\b", " ", k)
    if not blue:
        k = re.sub(r"\bof (the )?(" + "|".join(re.escape(s.casefold()) for s in STATES.values()) + r")\b", " ", k)
        k = re.sub(r"\bof [a-z]{2}\b", " ", k)
        for st in sorted(STATES.values(), key=len, reverse=True):
            k = re.sub(rf"\b{re.escape(st.casefold())}\b$", " ", k.strip())
    for g in _GENERIC:
        k = re.sub(rf"\b{g}\b", " ", k)
    k = " ".join(k.split())
    for old, new in SAME_BRAND.items():
        if k == old or k.startswith(old + " "):
            k = new + k[len(old):]
            break
    words = k.split()
    while len(words) > 1 and words[-1] in ("health", "healthcare", "of", "and", "the", "care", "group"):
        words.pop()
    k = " ".join(words)
    return whole if not k or k in NOT_A_BASE else k


def build(src: Path) -> dict:
    f = {s["name"]: _check(src / s["file"], s["sha256"]) for s in SOURCES}
    brands: dict[str, dict] = {}

    def name_only(key: str, shown: str):
        """Count `shown` as a name of the insurer `key`, adding no line."""
        b = brands.setdefault(key, {"names": Counter(), "lines": defaultdict(set), "sources": set(),
                                    "ids": defaultdict(set)})
        b["names"][shown] += 1
        b.setdefault("own", Counter())
        if brand_key(shown) == key:
            b["own"][shown] += 1

    def add(key: str, shown: str, line: str, states, source: str, ids=(), name: bool = True):
        if not key:
            return
        b = brands.setdefault(key, {"names": Counter(), "lines": defaultdict(set), "sources": set(),
                                    "ids": defaultdict(set)})
        b.setdefault("own", Counter())
        if name:
            name_only(key, shown)
        b["lines"][line].update(s for s in states if s in STATES)
        b["sources"].add(source)
        for kind, value in ids:
            b["ids"][kind].add(value)

    # Medicare Advantage
    contracts = _zip_csv(f["ma_contracts"], ".csv")
    keep_types = {"Local CCP", "Regional CCP", "1876 Cost", "HCPP - 1833 Cost", "PFFS", "MSA"}
    contract_brand = {}
    for r in contracts:
        c = r["Contract Number"]
        if r["Organization Type"] not in keep_types or not c[:1] in ("H", "R"):
            continue
        shown = display(r["Organization Marketing Name"] or r["Organization Name"])
        contract_brand[c] = (brand_key(shown), shown)
    members = defaultdict(Counter)
    for r in _zip_csv(f["ma_states"], ".csv"):
        if r["Contract ID"] in contract_brand and r["State"] in STATES and r["Enrolled"].isdigit():
            members[r["Contract ID"]][r["State"]] += int(r["Enrolled"])
    # A state counts when it holds at least MIN_STATE_SHARE of the contract's members: members who moved away
    # keep their plan, so a few in a far state do not mean the plan is sold there.
    states_of = {c: {st for st, n in m.items() if n >= MIN_STATE_SHARE * sum(m.values())}
                 for c, m in members.items()}
    for c, (k, shown) in sorted(contract_brand.items()):
        if states_of.get(c):
            add(k, shown, "Medicare", states_of[c], "ma_contracts", [("cms_contract", c)])

    # Duals: D-SNP contracts
    medicaid_text = []
    rows = list(xlsx_rows(_snp_xlsx(f["snp"])))
    medicaid_text.extend(" ".join(r) for r in rows)
    head_i = next(i for i, r in enumerate(rows) if r and r[0] == "Contract Number")
    head = rows[head_i]
    ic, it, ist = head.index("Contract Number"), head.index("Special Needs Plan Type"), head.index("State(s)")
    for r in rows[head_i + 1:]:
        if len(r) <= max(ic, it, ist) or r[it] != "Dual-Eligible" or r[ic] not in contract_brand:
            continue
        k, shown = contract_brand[r[ic]]
        add(k, shown, "Duals", re.split(r"[,\s]+", r[ist]), "snp", [("cms_contract", r[ic])])

    # Medicaid managed care plans: each comprehensive program's plans from the states' 2025 annual reports when the
    # state filed one for it (tools/medicaid_mcpar.py), else from the 2024 national table. A plan in both keeps the
    # name the earlier sources give it (the 2024 table still names it), so a newer report's spelling never renames
    # an insurer the list already holds; only a plan new in 2025 takes its name from the report.
    reports_2025 = json.loads(MCPAR.read_text(encoding="utf-8"))
    from_2025 = {}
    for p in reports_2025["programs"]:
        if p["plans"] is not None:
            from_2025[(p["state"], p["program_2024"])] = p["plans"]
    kept_2025 = {(BY_NAME[state.casefold()], brand_key(display(plan)))
                 for (state, _), plans in from_2025.items() for plan in plans}
    with f["medicaid_plans"].open(encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["Year"] != "2024":
                medicaid_text.append(r["Program Name"])
                continue
            st = BY_NAME.get(r["State"].strip().casefold())
            if not st:
                continue
            program = r["Program Name"]
            medicaid_text.append(program)
            if "Comprehensive MCO" not in program:
                continue
            plan = r["Plan Name"].strip()
            if not plan or plan in ("--", "Total"):
                continue
            shown = display(plan)
            if (r["State"].strip(), program) not in from_2025:
                add(brand_key(shown), shown, "Medicaid", [st], "medicaid_plans")
            elif (st, brand_key(shown)) in kept_2025:
                name_only(brand_key(shown), shown)
    held = set(brands)
    for (state, _), plans in sorted(from_2025.items()):
        st = BY_NAME[state.casefold()]
        for plan in plans:
            shown = display(plan)
            add(brand_key(shown), shown, "Medicaid", [st], "medicaid_reports_2025",
                name=brand_key(shown) not in held)

    # Commercial: rate filings
    for r in _wksh1(f["rate_review"]):
        if r["MARKET"] not in ("Individual", "Small Group") or r["STATE"] not in STATES:
            continue
        shown = display(r["COMPANY"])
        add(brand_key(r["COMPANY"]), shown, "Commercial", [r["STATE"]], "rate_review",
            [("hios_issuer", r["ISSUER_ID"])])

    # Commercial: medical loss ratio reports (individual, small group and large group markets)
    for shown, st, lives in _mlr_markets(f["mlr"]):
        add(brand_key(display(shown)), display(shown), "Commercial", [st], "mlr")

    _fold_brands(brands)
    nodes = []
    names_used = set()
    for k in sorted(brands):
        b = brands[k]
        lines = {ln: sts for ln, sts in b["lines"].items() if sts}
        if not lines:
            continue
        pool = b.get("own") or b["names"]
        name = DISPLAY.get(k) or sorted(pool.items(), key=lambda x: (-x[1], len(x[0]), x[0]))[0][0]
        if len(set().union(*lines.values())) > 1:
            name = _without_state(name)
        if name in names_used:
            name = f"{name} ({k})"
        names_used.add(name)
        iid = re.sub(r"[^a-z0-9]+", "-", k).strip("-")
        states = sorted(set().union(*lines.values()))
        nodes.append({"id": iid, "parent_id": None, "level": "insurer", "name": name, "insurer": name, "line": None,
                      "kind": "carrier", "states": states,
                      "official_ids": {kind: sorted(v) for kind, v in sorted(b["ids"].items())}})
        for ln in LINES:
            if ln in lines:
                nodes.append({"id": f"{iid}.{ln.casefold()}", "parent_id": iid, "level": "line",
                              "name": f"{name} — {ln}", "insurer": name, "line": ln, "kind": "carrier",
                              "states": sorted(lines[ln]), "official_ids": {}})

    programs = [("medicare", "Medicare", []), ("tricare", "TRICARE", []), ("va", "VA health care", []),
                ("self-pay", "Self-pay", [])]
    evidence = "\n".join(medicaid_text)
    medicaid_names, program_other = {}, []
    for st, state in sorted(STATES.items()):
        name = f"{state} Medicaid"
        short, _, long_ = PROGRAM_NAMES.get(st, "").partition("=")
        if short and (short in evidence or (long_ and long_ in evidence)):
            name = short
            program_other.append((f"{state} Medicaid", name))
            if long_:
                program_other.append((long_, name))
        medicaid_names[st] = name
        program_other.append((f"Medicaid {st}", name))
        for inner in INNER_PROGRAMS.get(st, ()):
            if inner in evidence:
                program_other.append((inner, name))
        programs.append((f"medicaid-{st.casefold()}", name, [st]))
    for iid, name, states in programs:
        nodes.append({"id": iid, "parent_id": None, "level": "insurer", "name": name, "insurer": name, "line": None,
                      "kind": "program", "states": states, "official_ids": {}})
        nodes.append({"id": f"{iid}.program", "parent_id": iid, "level": "line", "name": name, "insurer": name,
                      "line": None, "kind": "program", "states": states, "official_ids": {}})

    by_key = {n["id"]: n["name"] for n in nodes if n["level"] == "insurer"}
    other_names = []
    for alias, ks in sorted(ALIASES.items()):
        if ks is None:
            continue
        ks = (ks,) if isinstance(ks, str) else ks
        ids = [re.sub(r"[^a-z0-9]+", "-", k).strip("-") for k in ks]
        found = [by_key[i] for i in ids if i in by_key]
        if found:             # an alias of a brand these files do not list is left out
            other_names.append({"name": alias, "stands_for": found, "kind": "short_form"})
    for n in nodes:
        if n["level"] != "insurer" or n["kind"] != "carrier":
            continue
        m = re.match(r"^Blue Cross (?:and |& )?Blue Shield of (.+)$", n["name"])
        if m and m.group(1).casefold() in BY_NAME:
            st = BY_NAME[m.group(1).casefold()]
            for alias in (f"BCBS {st}", f"BCBS of {m.group(1)}", f"BCBS {m.group(1)}"):
                other_names.append({"name": alias, "stands_for": [n["name"]], "kind": "abbreviation"})
    program_other += [(alias, "VA health care") for alias in ("VA", "Veterans Affairs", "VA Health Care",
                                                              "Veterans Health Administration", "VHA")]
    program_other += [(alias, "Medicare") for alias in ("Original Medicare", "Traditional Medicare",
                                                        "Medicare Part A", "Medicare Part B", "Medicare Fee for Service")]
    program_other += [(alias, "Self-pay") for alias in ("Self Pay", "Selfpay", "Cash Pay", "Cash")]
    program_other += [("Tricare", "TRICARE")]
    for alias, name in program_other:
        other_names.append({"name": alias, "stands_for": [name], "kind": "program_name"})

    return {
        "about": "U.S. insurers and their lines (Commercial, Medicaid, Medicare, Duals), with the states where each "
                 "sells a line, and the public programs (Medicare, each state's Medicaid, TRICARE, VA health care, "
                 "Self-pay), from CMS and Medicaid.gov public files (see sources and tools/build_insurers.py). It "
                 "says which insurers exist, never who accepts them. No individual plan products.",
        "version": VERSION,
        "sources": SOURCES + [_mcpar_source(reports_2025, from_2025)],
        "nodes": nodes,
        "other_names": other_names,
        "successors": _successors(nodes),
    }


def _successors(nodes) -> dict:
    """SUCCESSORS, each checked: the old id is not in this list and the new one is."""
    ids = {n["id"] for n in nodes}
    for old, (new, _why) in SUCCESSORS.items():
        if old in ids or new not in ids:
            sys.exit(f"successor {old} -> {new}: the old id is still listed or the new one is not")
    return {old: new for old, (new, _why) in sorted(SUCCESSORS.items())}


def _mcpar_source(doc: dict, from_2025: dict) -> dict:
    """The 2025 state reports as a source: the bundle, the extract this build read, and the year each state's
    Medicaid plans come from (2025 when every comprehensive program of the state has a 2025 report, "2024" when
    none has, "2025, 2024" when some have)."""
    years = defaultdict(set)
    for p in doc["programs"]:
        years[BY_NAME[p["state"].casefold()]].add("2025" if (p["state"], p["program_2024"]) in from_2025 else "2024")
    return {"name": "medicaid_reports_2025", "file": "tools/sources/medicaid-mcpar-2025.json",
            "sha256": hashlib.sha256(MCPAR.read_bytes()).hexdigest(), "url": doc["bundle"]["url"],
            "bundle_sha256": doc["bundle"]["sha256"],
            "medicaid_year_by_state": {st: ", ".join(sorted(y, reverse=True)) for st, y in sorted(years.items())}}


def _is_blue(key: str) -> bool:
    return "blue cross" in key or "blue shield" in key


def _fold_brands(brands: dict) -> None:
    """Merge a key into a shorter key of FOLD_INTO that starts it word for word ("aetna better" into "aetna"), in
    place. A Blue key with a state ("... of Kansas City") never folds."""
    bases = FOLD_INTO
    for k in sorted(brands, key=lambda k: (-len(k.split()), k)):
        if k not in brands:
            continue
        words = k.split()
        for n in range(len(words) - 1, 0, -1):
            base = " ".join(words[:n])
            rest = words[n:]
            if base in brands and base in bases and (not _is_blue(k) or " of " not in f" {base} " and "of" not in rest):
                _merge(brands, k, base)
                break


def _merge(brands: dict, src: str, dst: str) -> None:
    a, b = brands.pop(src), brands[dst]
    b["names"].update(a["names"])
    b.setdefault("own", Counter())
    for ln, sts in a["lines"].items():
        b["lines"][ln] |= sts
    b["sources"] |= a["sources"]
    for kind, v in a["ids"].items():
        b["ids"][kind] |= v


def _snp_xlsx(path: Path) -> io.BytesIO:
    with zipfile.ZipFile(path) as zf:
        return io.BytesIO(zf.read(next(n for n in zf.namelist() if n.endswith(".xlsx"))))


def _mlr_markets(path: Path) -> list[tuple[str, str, int]]:
    """(name, state, covered lives) for each company reporting at least MLR_MIN_LIVES covered lives in the state's
    comprehensive individual, small group and large group markets together, sorted. The name is the report's
    marketing name when it is one plain name (no comma, at most 45 letters), else the company's name."""
    with zipfile.ZipFile(path) as zf:
        def rows(suffix):
            name = next(n for n in zf.namelist() if n.endswith(suffix))
            return csv.DictReader(io.StringIO(zf.read(name).decode("latin-1")))
        head = {r["mr_submission_template_id"]: r for r in rows("MR_Submission_Template_Header.csv")}
        out = Counter()
        for r in rows("Part1_2_Summary_Data_Premium_Claims.csv"):
            if r["row_lookup_code"] != "NUMBER_OF_COVERED_LIVES":
                continue
            h = head.get(r["mr_submission_template_id"])
            if h is None or h["business_state"] not in STATES:
                continue
            lives = sum(float(r[c] or 0) for c in ("cmm_individual_yearly", "cmm_small_group_yearly",
                                                    "cmm_large_group_yearly"))
            if lives >= MLR_MIN_LIVES:
                dba = " ".join((h["dba_marketing_name"] or "").split())
                plain = dba and dba.upper() not in ("N/A", "NA", "NONE") and "," not in dba and len(dba) <= 45
                shown = dba if plain else " ".join(h["company_name"].split())
                out[(shown, h["business_state"])] += int(lives)
    return sorted((name, st, n) for (name, st), n in out.items())


def _wksh1(path: Path):
    with zipfile.ZipFile(path) as zf:
        name = next(n for n in zf.namelist() if "WKSH1" in n and n.endswith(".csv"))
        text = zf.read(name).decode("latin-1")
    return list(csv.DictReader(io.StringIO(text)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    doc = build(args.src)
    body = (json.dumps(doc, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    path = args.out / f"insurance-tree-{VERSION}.json"
    path.write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    (args.out / f"insurance-tree-{VERSION}.sha256").write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    levels = Counter((n["level"], n["kind"]) for n in doc["nodes"])
    print(path.name, len(body), digest, dict(levels), len(doc["other_names"]), "other names")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
