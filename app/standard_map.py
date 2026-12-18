"""The standard-list mapping: every existing clinic option onto the standard lists.

Pure functions, no database. The map is proved by `tools/standard_lists_map_proof.py`.

Insurance, one class per option name, in this order:
  exact             the name is a reference display name (case, spacing and the dash ignored)
  map / by_state    an entry of the engine's insurance-lines map; a `by_state` entry is read with every state the org's
                    offices sit in ("*" when none is known); differing readings -> owner
  notes             the entry is "not a plan" (skip), or the engine insurer table calls the insurer something other
                    than a carrier or program: the printed name retires into the office's notes line
  alias_commercial  an insurer only (API `insurer-aliases.json`, the engine map's insurer aliases, or a bare
                    reference insurer name): the Commercial line, or the insurer's one line if it sells only one
  (an alias that still names several insurers in the org's states goes to the `owner` class)
  owner             a person decides: anything else (no match, a target missing from the reference, a by_state split)
Merge conflict: two options onto one reference line with different answers for one office. The touched answer with
the newest stamp stays; with none touched the engine precedence (accepted > unknown > declined) decides and the
office goes on the `owner` list.

Specialties and subspecialties: keyed (a vocab_key the vocabulary holds) -> hit (one key) -> joint (the
shorthand splits into its keys) -> reserved (stays hidden) -> `owner` (a person decides), with a proposal "same_as:<key>" or "new_name".
Specialties look up the specialty kind; subspecialties any token kind (`Vocabulary.lookup_token`).
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app.vocabulary import TOKEN_KINDS, Vocabulary, normalise

INSURANCE_CLASSES = ("exact", "map", "by_state", "notes", "alias_commercial", "owner")
SPECIALTY_CLASSES = ("keyed", "hit", "joint", "reserved", "owner")

DASH = " — "
KEPT_KINDS = ("carrier", "program")              # the kinds the engine's insurance-lines loader keeps
RANK = {"accepted": 3, "unknown": 2, "declined": 1}   # engine precedence
TOUCH_PREFIX = "insurance:"
_DASHES = re.compile(r"\s*[—–-]\s*")
# Typographic variants of one character: the same table as the engine's filing.display._TYPO (typo_key), so a
# curly "St. Agnes’ Plan" and a straight "St. Agnes' Plan" are one name on both sides.
_TYPO = str.maketrans({
    "’": "'", "‘": "'", "‛": "'", "ʼ": "'", "′": "'", "´": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
})


def name_key(text: str) -> str:
    """A plan name for comparison: case, spacing, the dash and typographic punctuation ignored (curly and straight
    apostrophes and quotes, and the dashes, fold as the engine's filing.display.typo_key folds them)."""
    folded = unicodedata.normalize("NFKC", text or "").translate(_TYPO)
    return " ".join(_DASHES.sub(" - ", folded.strip().lower()).split())


@dataclass(frozen=True)
class Mapped:
    cls: str
    targets: tuple[str, ...] = ()      # reference ids (insurance) or vocabulary keys (specialties)
    reason: str = ""
    proposal: str = ""                 # specialties' owner rows: "same_as:<key>" | "new_name"


# ---- the reference (engine data/insurance/insurance-tree-*.json: its line nodes) ---------------------------------
@dataclass(frozen=True)
class RefLine:
    id: str
    insurer: str
    line: str | None
    name: str
    kind: str = "carrier"
    states: tuple[str, ...] = ()


@dataclass
class Reference:
    lines: tuple[RefLine, ...]
    version: str = ""
    by_name: dict = field(default_factory=dict)
    by_insurer: dict = field(default_factory=dict)

    @classmethod
    def from_doc(cls, doc) -> Reference:
        """Accepts a list of entries or a dict holding one under nodes / lines / entries. From a tree only the
        line nodes are options; an entry without a level is a line. Duplicate ids or duplicate names (by name_key)
        are refused."""
        raw = doc
        version = ""
        if isinstance(doc, Mapping):
            version = str(doc.get("version", ""))
            raw = next((doc[k] for k in ("nodes", "lines", "entries") if k in doc), None)
        if not isinstance(raw, list):
            raise ValueError("reference: no list of lines found")
        raw = [e for e in raw if e.get("level", "line") == "line"]
        lines = tuple(RefLine(id=str(e["id"]), insurer=e["insurer"], line=e.get("line") or None, name=e["name"],
                              kind=e.get("kind") or "carrier", states=tuple(e.get("states") or ()))
                      for e in raw)
        ref = cls(lines=lines, version=version)
        ids = set()
        for ln in lines:
            if ln.id in ids:
                raise ValueError("reference: duplicate id")
            ids.add(ln.id)
            k = name_key(ln.name)
            if k in ref.by_name:
                raise ValueError("reference: duplicate name")
            ref.by_name[k] = ln
            ref.by_insurer.setdefault(name_key(ln.insurer), []).append(ln)
        return ref

    def find(self, option: str) -> RefLine | None:
        return self.by_name.get(name_key(option))

    def insurer_lines(self, insurer: str) -> list[RefLine]:
        return self.by_insurer.get(name_key(insurer), [])


@dataclass
class InsuranceInputs:
    reference: Reference
    map: dict                     # name_key -> engine map entry
    table: dict                   # insurer name -> engine table entry
    aliases: dict                 # name_key -> tuple of insurer names

    @classmethod
    def build(cls, reference_doc, lines_doc, table_doc, aliases_doc) -> InsuranceInputs:
        ref = reference_doc if isinstance(reference_doc, Reference) else Reference.from_doc(reference_doc)
        emap: dict = {}
        for name, entry in (lines_doc.get("map") or {}).items():
            emap.setdefault(name_key(name), entry)
        table = dict((table_doc or {}).get("insurers") or {})
        aliases: dict[str, tuple] = {}
        for e in (aliases_doc or {}).get("entries") or ():
            aliases.setdefault(name_key(e["name"]), tuple(e.get("stands_for") or ()))
        for insurer, e in ((lines_doc.get("insurers") or {}).items()):
            for alias in e.get("aliases") or ():
                aliases.setdefault(name_key(alias), (insurer,))
        for insurer_key, lns in ref.by_insurer.items():
            aliases.setdefault(insurer_key, (lns[0].insurer,))
        return cls(reference=ref, map=emap, table=table, aliases=aliases)


def _option_name(entry: dict) -> str | None:
    """engine load/insurance_lines.option_name."""
    if "skip" in entry:
        return None
    line = entry.get("line")
    return entry["insurer"] if not line else f"{entry['insurer']}{DASH}{line}"


def _read_entry(entry: dict, inputs: InsuranceInputs) -> tuple[str, str, str]:
    """One plain map reading -> ("ref", ref_id, "") | ("notes", "", why) | ("owner", "", why)."""
    option = _option_name(entry)
    if option is None:
        return "notes", "", "skip"
    insurer, _, line = option.partition(DASH)
    tab = inputs.table.get(insurer)
    if tab is not None:
        if tab.get("kind") not in KEPT_KINDS:
            return "notes", "", "not_carrier:" + str(tab.get("kind"))
        if tab.get("kind") == "program" and tab.get("line") and not line:
            option = f"{insurer}{DASH}{tab['line']}"
    found = inputs.reference.find(option)
    if found is None:
        return "owner", "", "map_target_not_on_reference"
    return "ref", found.id, ""


def _in_states(lines: Iterable[RefLine], states: set) -> bool:
    known = {s for s in states if s}
    if not known:
        return True
    return any(not ln.states or known & set(ln.states) for ln in lines)


def _insurer_line(insurer: str, inputs: InsuranceInputs) -> RefLine | None:
    """A bare insurer -> its Commercial line, or its one line when it sells only one."""
    lines = inputs.reference.insurer_lines(insurer)
    if len(lines) == 1:
        return lines[0]
    return next((ln for ln in lines if ln.line == "Commercial"), None)


def classify_insurance(name: str, org_states: set, inputs: InsuranceInputs) -> Mapped:
    """One insurance option of an org -> its class. `org_states`: the states of the org's offices ('' or empty
    when unknown)."""
    found = inputs.reference.find(name)
    if found is not None:
        return Mapped("exact", (found.id,))
    entry = inputs.map.get(name_key(name))
    if entry is not None:
        if "by_state" in entry:
            by = entry["by_state"]
            readings = set()
            for st in (sorted(org_states) or [""]):
                e = by.get(st) or by.get("*")
                if e is None:
                    return Mapped("owner", (), "by_state_no_reading")
                readings.add(_read_entry(e, inputs))
            if len(readings) != 1:
                return Mapped("owner", (), "by_state_differs")
            kind, ref_id, why = readings.pop()
            if kind == "ref":
                return Mapped("by_state", (ref_id,))
            return Mapped(kind, (), why)
        kind, ref_id, why = _read_entry(entry, inputs)
        if kind == "ref":
            return Mapped("map", (ref_id,))
        return Mapped(kind, (), why)
    insurers = inputs.aliases.get(name_key(name))
    if insurers:
        targets = []
        for insurer in insurers:
            if not _in_states(inputs.reference.insurer_lines(insurer), org_states):
                continue
            ln = _insurer_line(insurer, inputs)
            if ln is not None and ln.id not in targets:
                targets.append(ln.id)
        if len(targets) == 1:
            return Mapped("alias_commercial", tuple(targets))
        if len(targets) > 1:
            return Mapped("owner", (), "alias_several_insurers")
        return Mapped("owner", (), "alias_no_line_in_states")
    return Mapped("owner", (), "no_match")


# ---- merge conflicts ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Conflict:
    office_id: int
    plan_ids: tuple[int, ...]
    target: str
    keep_plan_id: int
    resolution: str        # touched_newest | precedence
    owner: bool            # precedence -> the office goes on the `owner` list


def touched_plan_ids(touched_fields: Mapping | None) -> dict[int, str]:
    """An office's touched_fields -> {plan id: stamp} for its `insurance:<plan_id>` keys."""
    out = {}
    for k, v in (touched_fields or {}).items():
        if isinstance(k, str) and k.startswith(TOUCH_PREFIX) and k[len(TOUCH_PREFIX):].isdigit():
            out[int(k[len(TOUCH_PREFIX):])] = v
    return out


def merge_conflicts(plan_targets: Mapping[int, tuple], statuses: Iterable[tuple],
                    touched: Mapping[int, Mapping[int, str]]) -> list[Conflict]:
    """plan_targets {plan id: targets}; statuses [(office id, plan id, status)]; touched {office: {plan id: stamp}}.
    A conflict = one office, one target, two or more of its plans with different answers."""
    groups: dict[tuple, dict[int, str]] = {}
    for office, pid, status in statuses:
        for target in plan_targets.get(pid, ()):
            groups.setdefault((office, target), {})[pid] = str(status)
    out = []
    for (office, target), answers in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if len(answers) < 2 or len(set(answers.values())) < 2:
            continue
        pids = tuple(sorted(answers))
        stamps = {pid: s for pid, s in (touched.get(office) or {}).items() if pid in answers and s}
        if stamps:
            keep = max(stamps, key=lambda p: (stamps[p], -p))
            out.append(Conflict(office, pids, target, keep, "touched_newest", False))
        else:
            keep = max(pids, key=lambda p: (RANK.get(answers[p], 0), -p))
            out.append(Conflict(office, pids, target, keep, "precedence", True))
    return out


# ---- specialties ----------------------------------------------------------------------------------------------
def _kinds_for(kind: str) -> tuple[str, ...]:
    return ("specialty",) if kind == "specialty" else TOKEN_KINDS


def _hit(text: str, vocab: Vocabulary, kind: str):
    """The vocabulary entry the text names (before a joint's split), or None."""
    if kind == "specialty":
        key = vocab.exact_key("specialty", text)          # None for a reserved hit ...
        if key is not None:
            return vocab.entry(key)
        hits = vocab.lookup("specialty", text)            # ... which lookup still finds
        return vocab.entry(hits[0][0]) if hits else None
    hits = vocab.lookup_token(text)
    return hits[0] if hits else None


def propose(text: str, vocab: Vocabulary, kind: str) -> str:
    """An `owner` row's proposal: "same_as:<key>" (abbreviation, a standard name inside the text, the text inside
    one standard name, or a close spelling) or "new_name"."""
    norm = normalise(text)
    kinds = _kinds_for(kind)
    pool = [e for e in vocab.entries if e.kind in kinds and not e.reserved and e.rule != "search_only"]
    for e in pool:
        if e.abbreviation and normalise(e.abbreviation) == norm:
            return "same_as:" + e.key
    spellings = [(normalise(s), e) for e in pool for s in (e.canonical, *e.replaces) if normalise(s)]
    inside = [(len(s), e) for s, e in spellings if len(s) >= 4 and re.search(rf"\b{re.escape(s)}\b", norm)]
    if inside:
        return "same_as:" + max(inside, key=lambda t: (t[0], t[1].key))[1].key
    holders = {e.key for s, e in spellings if len(norm) >= 4 and re.search(rf"\b{re.escape(norm)}\b", s)}
    if len(holders) == 1:
        return "same_as:" + holders.pop()
    close = difflib.get_close_matches(norm, [s for s, _ in spellings], n=1, cutoff=0.85)
    if close:
        return "same_as:" + next(e.key for s, e in spellings if s == close[0])
    return "new_name"


def classify_specialty(name: str, vocab_key: str | None, vocab: Vocabulary, kind: str) -> Mapped:
    """One specialty (kind 'specialty') or subspecialty (kind 'subspecialty') catalog row -> its class."""
    if kind not in ("specialty", "subspecialty"):
        raise ValueError("kind must be specialty or subspecialty")
    if vocab_key and vocab.entry(vocab_key) is not None:
        return Mapped("keyed", (vocab_key,))
    found = _hit(name, vocab, kind)
    if found is None:
        return Mapped("owner", (), "no_match", propose(name, vocab, kind))
    if found.reserved:
        return Mapped("reserved", (found.key,))
    if found.rule == "joint":
        keys = tuple(k for k in found.stands_for if vocab.entry(k) is not None)
        if keys:
            return Mapped("joint", keys)
        return Mapped("owner", (), "joint_without_keys", propose(name, vocab, kind))
    return Mapped("hit", (found.key,))
