"""Remake the U.S. insurance list (app/data/insurance/insurance-tree-us-2026.5.json) from public federal files.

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

One insurer is one brand, shown by its everyday name, with the legal and marketing names of its filings kept as
other names. A filing's brand comes from the files' own columns first (marketing name before legal name; the loss
ratio report's parent group for Commercial filings), then from tools/sources/insurer-brands.json (each entry with
the public page read for it), then from its name: names are compared after legal words ("Inc.", "Company",
"Insurance Company", "Health Plan" ...) and line words ("Medicare", "Medicaid", "Advantage") are taken off, so "Aetna
Life Insurance Company" and "Aetna Medicare" are one insurer, Aetna. A Blue Cross or Blue Shield name keeps its state
("of Alabama"): each is its own company, and a Blue name for several states is each state's own plan. Different
companies are never merged. Individual plan products are never listed.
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

VERSION = "us-2026.5"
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
# us-2026.4 and later: filings of one brand are one insurer under its everyday name (tools/sources/insurer-brands.json gives the
# source of each). Each id below became part of the insurer after it; its lines move to that insurer's same lines.
# Ids of a Blue name for several states ("Blue Cross and Blue Shield of IL, NM, OK, TX") have no one successor: each
# state's part went to that state's own plan, so a clinic's plan on one is kept as the clinic's own.
MERGED = {
    "all-savers": "unitedhealthcare", "golden-rule": "unitedhealthcare", "mamsi": "unitedhealthcare",
    "md-individual-practice-association": "unitedhealthcare", "neighborhood-health-partnership": "unitedhealthcare",
    "optimum-choice": "unitedhealthcare", "sierra": "unitedhealthcare", "sierra-ins": "unitedhealthcare",
    "uhc": "unitedhealthcare",
    "celtic": "ambetter", "centene-venture": "ambetter", "buckeye-community-solutions": "ambetter", "qca": "ambetter",
    "blue-cross-and-blue-shield-healthcare-of-georgia": "anthem", "blue-cross-and-blue-shield-of-wisconsin": "anthem",
    "blue-cross-of-california": "anthem", "community-care-health-plan-of-nevada": "anthem",
    "community-insurance": "anthem", "compcare": "anthem", "healthkeepers": "anthem", "healthy-alliance-life": "anthem",
    "hmo-colorado": "anthem", "hmo-missouri": "anthem", "hmo-nevada": "anthem", "matthew-thornton": "anthem",
    "blue-cross-and-blue-shield-of-florida": "florida-blue", "health-options": "florida-blue",
    "ghmsi": "carefirst", "group-hospitalization-and-medical-services": "carefirst",
    "arkansas-blue": "arkansas-blue-cross-and-blue-shield", "usable": "arkansas-blue-cross-and-blue-shield",
    "usable-mutual": "arkansas-blue-cross-and-blue-shield",
    "blue-cross-and-blue-shield-of-arizona-health-choice": "blue-cross-and-blue-shield-of-arizona",
    "blue-cross-and-blue-shield-of-massachusetts-blue": "blue-cross-and-blue-shield-of-massachusetts",
    "blue-cross-and-blue-shield-of-michigan-mutual": "blue-cross-and-blue-shield-of-michigan",
    "blue-cross-of-idaho-health-service": "blue-cross-of-idaho",
    "blue-shield-of-california-promise": "blue-shield-of-california",
    "hawaii-medical-service-association": "hmsa", "hmsa-akamai": "hmsa",
    "hmo-louisiana": "blue-cross-and-blue-shield-of-louisiana",
    "louisiana-health-service-and-indemnity": "blue-cross-and-blue-shield-of-louisiana",
    "horizon-healthcare-services": "horizon-blue-cross-and-blue-shield-of-new-jersey",
    "independence": "independence-blue-cross", "keystone-east": "independence-blue-cross",
    "qcc": "independence-blue-cross", "keystone-central": "capital-blue-cross",
    "premera-blue-cross-and-blue-shield-of-alaska": "premera-blue-cross",
    "regence-blue-cross-and-blue-shield-of-oregon": "regence", "regence-blue-cross-and-blue-shield-of-utah": "regence",
    "regence-blue-shield": "regence", "regence-blue-shield-of-idaho": "regence",
    "blue-cross-and-blue-shield": "blue-cross-and-blue-shield-of-texas",
}
# Ids that lost one state's part to another insurer and keep the rest (no successor; a clinic in that state keeps
# its plan as its own): health-choice (Arizona's is AZ Blue Health Choice; Utah's stays), independent (Wisconsin's is
# iCare), priority (Maryland's is Priority Partners), wellcare (New Jersey's Medicaid is Fidelis Care).
# Doubles: one company under two spellings in the federal files (the first id joins the second, the one whose name
# the list keeps, so no id takes a name a dropped id held). Utah's "Integrated"
# plans are the same plans in its integrated physical and behavioral health program.
DOUBLES = {
    "allina-health-and-aetna": "allina-health-aetna", "health-choice-integrated": "health-choice",
    "healthy-u-integrated": "healthy-u", "selecthealth": "select-health", "select-health-integrated": "select-health",
    "metroplushealth": "metroplus", "prime-west": "primewest", "superior-health-plan": "superior-healthplan",
    "the-health-plan-of-west-virginia": "the-health-plan",
    # us-2026.5: plans each insurer's own site names as its own (the brands table gives the page read).
    "the-health-plan-of-wv": "the-health-plan", "iehp-dualchoice": "inland-empire",
    "local-initiative-health-authority-for-los-angeles-county": "l-a", "hip-combined": "emblemhealth",
    "hip-gny": "emblemhealth", "health-partners": "jefferson", "health-partners-of-philadelphia": "jefferson",
    "bluecare-plus": "volunteer-state", "excellus-community": "excellus",
    "alohacare-quest-integration": "alohacare",
}

MERGED.update(DOUBLES)
MERGED["health-of-greater"] = "emblemhealth"     # Health Insurance Plan of Greater New York (HIP)
MERGED.update({"independent-health-association": "independent",
               "hawaii-medical-service-association-quest-integration": "hmsa",
               # MassHealth ACO plans run by one health plan, and Puerto Rico's plans without "Government Health Plan"
               "fallon-365": "fallon", "fallon-community": "fallon",
               "fallon-health-atrius-health-care-collaborative": "fallon",
               "mass-general-brigham-with-mass-general-brigham-aco": "mass-general-brigham",
               **{f"wellsense-{x}": "wellsense" for x in (
                   "beth-israel-lahey-health-performance-network-aco", "boston-childrens-aco", "care-alliance",
                   "community-alliance", "essential-mco", "mercy-alliance", "signature-alliance", "southcoast-alliance")},
               "government-de-salud-menonita": "salud-menonita", "government-first-medical": "first-medical",
               "government-mmm-multi": "mmm-multi", "government-triple-s-salud": "triple-s-salud"})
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
    "Cigna": "cigna", "Wellcare": "wellcare", "Oscar": "oscar",
    "EmblemHealth": "emblemhealth", "Emblem": "emblemhealth", "Fidelis": "fidelis",
    "Healthfirst": "healthfirst", "CareSource": "caresource", "Devoted": "devoted", "Medica": "medica",
    "SCAN": "scan", "Priority": "priority", "Geisinger": "geisinger",
}
LINES = ("Commercial", "Medicaid", "Medicare", "Duals")
MIN_STATE_SHARE = 0.01
MIN_STATE_MEMBERS = 1000
# Brand keys that are the same brand under another legal name.
SAME_BRAND = {"kaiser foundation": "kaiser permanente", "kaiser": "kaiser permanente",
              "united healthcare": "unitedhealthcare", "unitedhealth": "unitedhealthcare"}  # applied to a key's start
DISPLAY = {"kaiser permanente": "Kaiser Permanente", "unitedhealthcare": "UnitedHealthcare", "cigna": "Cigna",
           "molina": "Molina Healthcare", "ambetter": "Ambetter", "oscar": "Oscar Health",
           "amerihealth caritas": "AmeriHealth Caritas", "mercy": "Mercy Care", "select health": "Select Health",
           "the health plan": "The Health Plan", "triple s salud": "Triple-S Salud",
           "superior healthplan": "Superior HealthPlan",
           "medica": "Medica"}
# Multi-state brands whose longer names ("Aetna Better Health", "Humana Healthy Horizons", "UnitedHealthcare of the
# Midlands") are one insurer with them. No other name is folded into a shorter one.
FOLD_INTO = {"aetna", "anthem", "anthem blue cross and blue shield", "unitedhealthcare", "wellcare", "humana",
             "molina", "kaiser permanente", "ambetter", "cigna", "oscar", "caresource", "tufts", "harvard pilgrim",
             "amerihealth caritas", "wellpoint", "highmark", "highmark blue cross and blue shield", "medica",
             "healthfirst", "devoted", "alignment", "scan", "emblemhealth", "fidelis care", "healthpartners",
             "priority", "geisinger", "independence blue cross", "point32health", "carefirst", "premera blue cross",
             "regence blueshield", "regence blue cross and blue shield", "healthy blue", "blue shield of california",
             "wellsense", "mass general brigham", "fallon"}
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
    name = re.sub(r"^Government Health Plan\s+(?:de\s+)?", "", name, flags=re.I)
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
    k = re.sub(r"^government health plan (de )?", "", k)       # Puerto Rico's Medicaid plans ("Vital")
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


BRANDS = ROOT / "tools" / "sources" / "insurer-brands.json"
# Generic Blue names a front desk writes with the state left to the clinic ("BCBS" in Florida is Florida Blue).
BLUE_WORDS = ("BCBS", "Blue Cross", "Blue Shield", "Blue Cross Blue Shield", "Blue Cross and Blue Shield",
              "BlueCross BlueShield", "Blue Cross & Blue Shield", "BC/BS", "Blue")


def _lf(name: str) -> str:
    """A company name folded for comparing legal names: no punctuation, legal words or ", a mutual ..." tail."""
    k = _fold(name)
    k = re.sub(r"\bblue ?cross (and )?blue ?shield\b", "blue cross and blue shield", k)
    k = re.sub(r"\bbluecross\b", "blue cross", re.sub(r"\bblueshield\b", "blue shield", k))
    k = re.sub(r"\ban? (mutual|reciprocal)\b.*$", " ", k)
    return " ".join(_LEGAL.sub(" ", k).split())


def _blue_states(name: str) -> list[str]:
    """The states a Blue name for several of them names ("... of IL, NM, OK, TX", "... of Illinois, Montana, New
    Mexico, Oklahoma and Texas"); [] for any other name."""
    m = re.search(r"\bblue\b.*?\bof\s+(.+)$", name or "", re.I)
    if not m or not re.search(r",|\band\b", m.group(1)):
        return []
    found = []
    for part in re.split(r",|\band\b", m.group(1)):
        part = part.strip(" .").casefold()
        st = part.upper() if part.upper() in STATES else BY_NAME.get(part)
        if not st:
            return []
        found.append(st)
    return found if len(found) > 1 else []


class Brands:
    """tools/sources/insurer-brands.json: which filings are one insurer and the name people use for it."""

    def __init__(self, doc: dict):
        self.doc = doc
        self.blue = doc["blue_plans"]["states"]
        self.blue_only = doc["blue_plans"].get("by_word", {})
        self.brands = {b["key"]: b for b in doc["brands"]}
        self.legal = {}
        for b in doc["brands"]:
            for n in b.get("legal", []) + ([b["name"]] if b["name"] else []) + b.get("other_names", []):
                k = _lf(n)
                if self.legal.get(k, b["key"]) != b["key"]:
                    sys.exit(f"insurer-brands.json: {n!r} is given to two brands")
                self.legal[k] = b["key"]
        self.commercial = {_lf(n): b["key"] for b in doc["brands"] for n in b.get("commercial", [])}
        self.groups = [(g, b["key"]) for b in doc["brands"] for g in b.get("groups", [])]
        self.moves = doc.get("medicaid_moves", [])

    @classmethod
    def load(cls) -> "Brands":
        return cls(json.loads(BRANDS.read_text(encoding="utf-8")))

    def _state_blue(self, st: str):
        plans = self.blue.get(st, [])
        return plans[0] if len(plans) == 1 else None

    def _brand(self, key: str, st: str):
        if key == "@state_blue":
            key = self._state_blue(st)
        return key

    def resolve(self, names, st: str, group, line: str) -> tuple:
        """(brand key, name as filed) for a filing whose names come marketing name first, legal name last: its
        parent group's rule, then the written table (by the first name, a "dba" name before its company), then a Blue
        name for several states (that state's own plan), then the first name's own brand key."""
        names = [" ".join(n.split()) for n in names if n and n.strip()]
        if not names:
            return "", ""
        first = display(names[0])
        if group:
            for g, key in self.groups:
                if (g["group"].casefold() == group.casefold() and line in g["lines"]
                        and st in g.get("states", [st])
                        and not any(re.search(g.get("unless", "^$"), n, re.I) for n in names)):
                    key = self._brand(key, st)
                    if key:
                        return key, self.name_of(key) or first
        for n in names[:1]:
            parts = re.split(r"\b(?:dba|d/b/a)\b\.?", n, maxsplit=1, flags=re.I)
            for part in reversed(parts) if len(parts) > 1 else parts:
                key = (self.commercial.get(_lf(_qualifier(part))) if line == "Commercial" else None) or \
                    self.legal.get(_lf(_qualifier(part)))
                key = self._brand(key, st) if key else None
                if key:
                    return key, self.name_of(key) or first
        for n in names[:1]:
            if _blue_states(n) or _lf(n) in ("blue cross and blue shield", "blue cross blue shield"):
                key = self._state_blue(st)
                if key:
                    return key, self.name_of(key) or first
        return brand_key(first), first

    def name_of(self, key: str):
        b = self.brands.get(key)
        return b["name"] if b and b["name"] else None

    def apply_moves(self, brands: dict) -> None:
        for m in self.moves:
            src, dst = brands.get(m["from"]), brands.get(m["to"])
            if not src or not dst or m["state"] not in src["lines"].get("Medicaid", set()):
                sys.exit(f"medicaid move {m}: nothing to move")
            src["lines"]["Medicaid"].discard(m["state"])
            dst["lines"]["Medicaid"].add(m["state"])

    def blue_territory(self, brands: dict) -> None:
        """A Blue plan's lines kept to the states the Association lists it for."""
        where = defaultdict(set)
        for st, keys in self.blue.items():
            for k in keys:
                where[k].add(st)
        for k, sts in where.items():
            for line in brands.get(k, {}).get("lines", {}).values():
                line &= sts

    def check(self, brands: dict) -> None:
        """Every brand and Blue plan the table names is in the list."""
        for k in list(self.brands) + [k for plans in self.blue.values() for k in plans]:
            if k != "@state_blue" and k not in brands:
                sys.exit(f"insurer-brands.json names {k!r}, which no source lists")


def build(src: Path) -> dict:
    f = {s["name"]: _check(src / s["file"], s["sha256"]) for s in SOURCES}
    table = Brands.load()
    brands: dict[str, dict] = {}

    def _new():
        return {"names": Counter(), "own": Counter(), "legal": {},
                "lines": defaultdict(set), "sources": set(), "ids": defaultdict(set)}

    def name_only(key: str, shown: str):
        """Count `shown` as a name of the insurer `key`, adding no line."""
        b = brands.setdefault(key, _new())
        b["names"][shown] += 1
        if brand_key(shown) == key:
            b["own"][shown] += 1

    def add(key: str, shown: str, line: str, states, source: str, ids=(), name: bool = True, legal=()):
        if not key:
            return
        b = brands.setdefault(key, _new())
        if name:
            name_only(key, shown)
        for i, n in enumerate(legal):     # the filing's own name first (2), names behind it after (1)
            if n:
                b["legal"][n] = max(b["legal"].get(n, 0), 1 if i else 2)
        b["lines"][line].update(s for s in states if s in STATES)
        b["sources"].add(source)
        for kind, value in ids:
            b["ids"][kind].add(value)

    # Medicare Advantage: a contract is filed under its marketing name, its legal name kept underneath. A Blue
    # name for several states ("Blue Cross and Blue Shield of IL, NM, OK, TX") is each state's own Blue plan.
    contracts = _zip_csv(f["ma_contracts"], ".csv")
    keep_types = {"Local CCP", "Regional CCP", "1876 Cost", "HCPP - 1833 Cost", "PFFS", "MSA"}
    contract_names = {}
    for r in contracts:
        c = r["Contract Number"]
        if r["Organization Type"] not in keep_types or not c[:1] in ("H", "R"):
            continue
        contract_names[c] = (r["Organization Marketing Name"] or r["Organization Name"], r["Organization Name"])
    members = defaultdict(Counter)
    for r in _zip_csv(f["ma_states"], ".csv"):
        if r["Contract ID"] in contract_names and r["State"] in STATES and r["Enrolled"].isdigit():
            members[r["Contract ID"]][r["State"]] += int(r["Enrolled"])
    # A state counts when it holds at least MIN_STATE_SHARE of the contract's members, or MIN_STATE_MEMBERS of them:
    # members who moved away keep their plan, so a few in a far state do not mean the plan is sold there, but a
    # thousand are patients a clinic there sees.
    states_of = {c: {st for st, n in m.items() if n >= min(MIN_STATE_SHARE * sum(m.values()), MIN_STATE_MEMBERS)}
                 for c, m in members.items()}

    def contract_add(c, line, states, source):
        market, legal = contract_names[c]
        for st in sorted(states):
            key, shown = table.resolve([market, legal], st, None, line)
            add(key, shown, line, [st], source, [("cms_contract", c)], legal=[market, legal])

    for c in sorted(contract_names):
        if states_of.get(c):
            contract_add(c, "Medicare", states_of[c], "ma_contracts")

    # Duals: D-SNP contracts
    medicaid_text = []
    rows = list(xlsx_rows(_snp_xlsx(f["snp"])))
    medicaid_text.extend(" ".join(r) for r in rows)
    head_i = next(i for i, r in enumerate(rows) if r and r[0] == "Contract Number")
    head = rows[head_i]
    ic, it, ist = head.index("Contract Number"), head.index("Special Needs Plan Type"), head.index("State(s)")
    for r in rows[head_i + 1:]:
        if len(r) <= max(ic, it, ist) or r[it] != "Dual-Eligible" or r[ic] not in contract_names:
            continue
        contract_add(r[ic], "Duals", {s for s in re.split(r"[,\s]+", r[ist]) if s in STATES}, "snp")

    # Medicaid managed care plans: each comprehensive program's plans from the states' 2025 annual reports when the
    # state filed one for it (tools/medicaid_mcpar.py), else from the 2024 national table. A plan in both keeps the
    # name the earlier sources give it (the 2024 table still names it), so a newer report's spelling never renames
    # an insurer the list already holds; only a plan new in 2025 takes its name from the report.
    reports_2025 = json.loads(MCPAR.read_text(encoding="utf-8"))
    from_2025 = {}
    for p in reports_2025["programs"]:
        if p["plans"] is not None:
            from_2025[(p["state"], p["program_2024"])] = p["plans"]

    def medicaid_key(plan, st):
        return table.resolve([plan], st, None, "Medicaid")

    kept_2025 = {(BY_NAME[state.casefold()], medicaid_key(plan, BY_NAME[state.casefold()])[0])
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
            key, shown = medicaid_key(plan, st)
            if (r["State"].strip(), program) not in from_2025:
                add(key, shown, "Medicaid", [st], "medicaid_plans", legal=[plan])
            elif (st, key) in kept_2025:
                name_only(key, shown)
    held = set(brands)
    for (state, _), plans in sorted(from_2025.items()):
        st = BY_NAME[state.casefold()]
        for plan in plans:
            key, shown = medicaid_key(plan, st)
            add(key, shown, "Medicaid", [st], "medicaid_reports_2025", name=key not in held, legal=[plan])

    # Commercial: medical loss ratio reports (individual, small group and large group markets), and the rate
    # filings (individual and small group), whose companies take the report's group by their HIOS issuer id.
    mlr, group_of = _mlr_markets(f["mlr"])
    for r in _wksh1(f["rate_review"]):
        if r["MARKET"] not in ("Individual", "Small Group") or r["STATE"] not in STATES:
            continue
        company = r["COMPANY"]
        # A brand in parentheses ("Healthy Alliance Life Co(Anthem BCBS)") is the marketing name; a short form
        # ("University Health Alliance (UHA)") is kept as another name.
        m = re.search(r"\(([^()]+)\)\s*$", company)
        plain = re.sub(r"\s*\([^()]*\)\s*$", "", company)
        brand = m.group(1) if m and " " in m.group(1).strip() and not re.search(r"\bcorp", m.group(1), re.I) else ""
        short = m.group(1).strip() if m and re.fullmatch(r"[A-Z]{2,6}", m.group(1).strip()) else ""
        key, shown = table.resolve([brand, plain], r["STATE"], group_of.get(r["ISSUER_ID"]), "Commercial")
        add(key, shown, "Commercial", [r["STATE"]], "rate_review", [("hios_issuer", r["ISSUER_ID"])],
            legal=[brand or plain, plain, short])
    for company, dba, group, st, _lives in mlr:
        key, shown = table.resolve([n for n in (dba, company) if n], st, group, "Commercial")
        add(key, shown, "Commercial", [st], "mlr", legal=[dba or company, company])

    _fold_brands(brands, keep=set(table.brands))
    slug_of = {re.sub(r"[^a-z0-9]+", "-", k).strip("-"): k for k in brands}
    for src, dst in DOUBLES.items():
        if src in slug_of and dst in slug_of:
            _merge(brands, slug_of[src], slug_of[dst])
    table.apply_moves(brands)
    table.blue_territory(brands)
    table.check(brands)
    nodes = []
    names_used = set()
    shown_of = {}
    for k in sorted(brands):
        b = brands[k]
        lines = {ln: sts for ln, sts in b["lines"].items() if sts}
        if not lines:
            continue
        name = table.name_of(k) or DISPLAY.get(k)
        if not name:
            pool = b["own"] or b["names"]
            name = sorted(pool.items(), key=lambda x: (-x[1], len(x[0]), x[0]))[0][0]
            if len(set().union(*lines.values())) > 1:
                name = _without_state(name)
        if name in names_used:
            name = f"{name} ({k})"
        names_used.add(name)
        shown_of[k] = name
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
    other_names += _brand_other_names(brands, shown_of, table)
    given = {(o["name"].casefold(), tuple(o["stands_for"])) for o in other_names}
    other_names += [o for o in _blue_names(shown_of, table)
                    if o.get("state") or (o["name"].casefold(), tuple(o["stands_for"])) not in given]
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
    """SUCCESSORS and MERGED (each merged insurer's lines to the same lines of its successor), each checked: the old
    id is not in this list and the new one is."""
    ids = {n["id"] for n in nodes}
    out = {old: new for old, (new, _why) in SUCCESSORS.items()}
    for old, new in MERGED.items():
        out[old] = new
        for line in LINES:
            if f"{new}.{line.casefold()}" in ids:
                out[f"{old}.{line.casefold()}"] = f"{new}.{line.casefold()}"
    for old, new in out.items():
        if old in ids or new not in ids:
            sys.exit(f"successor {old} -> {new}: the old id is still listed or the new one is not")
    return dict(sorted(out.items()))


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


def _fold_brands(brands: dict, keep=frozenset()) -> None:
    """Merge a key into a shorter key of FOLD_INTO that starts it word for word ("aetna better" into "aetna"), in
    place. A Blue key with a state ("... of Kansas City") and a brand of the written table never fold."""
    bases = FOLD_INTO
    for k in sorted(brands, key=lambda k: (-len(k.split()), k)):
        if k not in brands or k in keep:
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
    b["own"].update(a["own"])
    for n, w in a["legal"].items():
        b["legal"][n] = max(b["legal"].get(n, 0), w)
    for ln, sts in a["lines"].items():
        b["lines"][ln] |= sts
    b["sources"] |= a["sources"]
    for kind, v in a["ids"].items():
        b["ids"][kind] |= v


def _brand_other_names(brands: dict, shown_of: dict, table: Brands) -> list:
    """Each insurer's other names: the everyday names the written table gives it ("everyday_name") and the legal and
    marketing names its filings carry ("legal_name"). A name that is another insurer's shown name is left out; a legal
    name several insurers file under stands for all of them."""
    shown_fold = {_lf(n): k for k, n in shown_of.items()}
    out = []
    for k in sorted(shown_of):
        b = table.brands.get(k)
        seen = {_lf(shown_of[k])}
        for n in (b.get("other_names", []) if b else []):
            f = _lf(n)
            if f not in seen and shown_fold.get(f, k) == k:
                seen.add(f)
                out.append({"name": n, "stands_for": [shown_of[k]], "kind": "everyday_name"})
    # A legal name stands for the insurers that file under it as their own name ("Sunshine State Health Plan", a
    # Medicaid plan's name) before those whose plans carry another name in front of it (Wellcare's Medicare
    # contracts, filed by the same company).
    legal = defaultdict(dict)
    spelled = {}
    for k in shown_of:
        for raw, w in brands[k]["legal"].items():
            raw = " ".join(raw.split()).strip(" ,.")
            bare = " ".join(re.sub(r"\([^()]*\)", " ", raw).split())          # "Priority Partners (PPMCO)"
            bare = re.sub(r",?\s+(?:Inc|Incorporated|Corp|Corporation|LLC|L\.L\.C|Ltd)\.?$", "", bare, flags=re.I)
            dba = re.split(r"\b(?:dba|d/b/a)\b\.?\s*", raw, maxsplit=1, flags=re.I)[-1]
            for n in {raw, bare, dba}:
                f = _fold(n)
                if not f or len(n) > 80 or shown_fold.get(_lf(n), k) != k:
                    continue
                if table.commercial.get(_lf(n)) == k:
                    continue          # a company that is this brand on the Commercial line only keeps its own name
                legal[f][k] = max(legal[f].get(k, 0), w)
                spelled[f] = min(spelled.get(f, n), n, key=lambda x: (x.isupper(), len(x), x))   # not shouted
    given = {(_fold(o["name"]), o["stands_for"][0]) for o in out}
    for f in sorted(legal):
        top = max(legal[f].values())
        ks = sorted(k for k, w in legal[f].items() if w == top)
        claimed = table.legal.get(_lf(spelled[f]))
        if claimed in legal[f]:       # the written table says whose name it is
            ks = [claimed]
        if len(ks) == 1 and (f == _fold(shown_of[ks[0]]) or (f, shown_of[ks[0]]) in given):
            continue
        out.append({"name": spelled[f], "stands_for": [shown_of[k] for k in ks], "kind": "legal_name"})
    return out


def _blue_names(shown_of: dict, table: Brands) -> list:
    """Blue names with a state ("BCBS of Florida", "Blue Cross NC") for that state's Blue plan(s), and the generic
    Blue names ("BCBS", "Blue Cross") for a state's plan(s) when the clinic is in that state ("state")."""
    out = []
    for st, keys in sorted(table.blue.items()):
        plans = [shown_of[k] for k in keys]
        state = STATES[st]
        for form in (f"BCBS {st}", f"BCBS of {state}", f"BCBS {state}", f"{state} BCBS", f"Blue Cross {state}",
                     f"Blue Cross of {state}", f"{state} Blue Cross", f"Blue Cross Blue Shield of {state}",
                     f"{state} Blue Cross Blue Shield", f"Blue Cross {st}"):
            own = [p for p in plans if _lf(p) == _lf(form)]
            if not own and _lf(form) not in {_lf(n) for n in shown_of.values()}:
                out.append({"name": form, "stands_for": plans, "kind": "blue_plan"})
        by_word = table.blue_only.get(st, {})
        for word in BLUE_WORDS:
            stands = [shown_of[k] for k in by_word.get(word, keys)]
            out.append({"name": word, "stands_for": stands, "kind": "blue_plan", "state": st})
    return out


def _snp_xlsx(path: Path) -> io.BytesIO:
    with zipfile.ZipFile(path) as zf:
        return io.BytesIO(zf.read(next(n for n in zf.namelist() if n.endswith(".xlsx"))))


def _mlr_markets(path: Path) -> tuple[list, dict]:
    """(company, marketing name or "", group, state, covered lives) for each company reporting at least MLR_MIN_LIVES
    covered lives in the state's comprehensive individual, small group and large group markets together, sorted; and
    each HIOS issuer id's group. The marketing name is kept when it is one plain name (no comma, at most 45 letters)."""
    with zipfile.ZipFile(path) as zf:
        def rows(suffix):
            name = next(n for n in zf.namelist() if n.endswith(suffix))
            return csv.DictReader(io.StringIO(zf.read(name).decode("latin-1")))
        head = {r["mr_submission_template_id"]: r for r in rows("MR_Submission_Template_Header.csv")}
        group_of = {}
        for h in head.values():
            g = " ".join((h["group_affiliation"] or "").split())
            for hios in re.findall(r"\d{5}", h["hios_issuer_id"] or ""):
                if g:
                    group_of.setdefault(hios, g)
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
                company = " ".join(h["company_name"].split())
                dba = " ".join((h["dba_marketing_name"] or "").split())
                plain = dba and dba.upper() not in ("N/A", "NA", "NONE") and "," not in dba and len(dba) <= 45
                dba = dba if plain and dba != company else ""
                group = " ".join((h["group_affiliation"] or "").split())
                out[(company, dba, group, h["business_state"])] += int(lives)
    return sorted((c, d, g, st, n) for (c, d, g, st), n in out.items()), group_of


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
