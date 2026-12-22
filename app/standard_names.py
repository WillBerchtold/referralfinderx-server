"""Standard names for what people type: one answer for a specialty, a tag, an insurance heading or a town.

    answer(value, kind, state=None, *, zip5=None, county=None, insurance=None) -> Answer

`kind` is specialty | subspecialty | tag | insurance | town. Every answer has one of three outcomes:

* "standard"   -- the value is a known spelling of exactly one standard name (`standard`). `changed` says whether
                  the standard name differs from what was typed, so a screen can show the change.
* "suggestion" -- the value is close to, or could be, one or more standard names (`suggestions`); a person accepts
                  one or declines. Nothing is applied for them.
* "none"       -- nothing is close: the value is kept as typed.

Only an exact spelling becomes a standard name: a spelling the vocabulary lists for one entry, an insurer name or
one of its other names with a line, or a town the geography settles (geo_names.resolve). A close match (a typo, a
prefix, a name two entries share, a town two places carry, an insurer without its line) is only ever a suggestion.

Sources, all local: the vocabulary file (app/vocabulary.py), the insurance list rows the database holds (passed in
as `insurance`, see InsuranceIndex), and the geography reference (app/geo_names.py). No outside service.
"""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import geo_names, geo_reference, vocabulary

KINDS = ("specialty", "subspecialty", "tag", "insurance", "town")
STANDARD, SUGGESTION, NONE = "standard", "suggestion", "none"
MAX_SUGGESTIONS = 5
MAX_VALUE = 200
CLOSE = 0.84        # difflib ratio for a typo to be offered (never applied)
TOWN_CLOSE = 0.88   # the same for a town's name (many short names sit close together)
LINES = ("Commercial", "Medicaid", "Medicare", "Duals")
# Words people put beside an insurer to name a line. "Advantage" and "MA" name the Medicare line.
LINE_WORDS = {
    "commercial": "Commercial", "comm": "Commercial", "employer": "Commercial", "marketplace": "Commercial",
    "exchange": "Commercial",
    "medicaid": "Medicaid", "mcd": "Medicaid", "managed medicaid": "Medicaid",
    "medicare": "Medicare", "medicare advantage": "Medicare", "advantage": "Medicare", "ma": "Medicare",
    "mcr": "Medicare",
    "duals": "Duals", "dual": "Duals", "dsnp": "Duals", "d snp": "Duals", "dual complete": "Duals",
    "medicare medicaid": "Duals", "dual eligible": "Duals",
}
ALIASES_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "insurer-aliases.json"


@dataclass(frozen=True)
class Answer:
    value: str
    kind: str
    outcome: str
    standard: dict | None = None
    changed: bool = False
    suggestions: tuple = ()
    reason: str = ""

    def as_dict(self) -> dict:
        return {"value": self.value, "kind": self.kind, "outcome": self.outcome, "standard": self.standard,
                "changed": self.changed, "suggestions": list(self.suggestions), "reason": self.reason}


def fold(text: str) -> str:
    """Case, accents, '&', dashes and punctuation folded away; spaces collapsed."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = text.casefold().replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9+]+", " ", text).split())


def _ratio(a: str, b: str) -> float:
    """How close two folded names are, as a misspelling: 0 unless they start with the same letter and differ in
    length by at most two letters (a typo keeps the first letter and the length: "Radiology" is not a misspelling
    of "Audiology" or "Cardiology"; "Biology" is none of "Radiology"). Two letters swapped ("atena", "aetna") counts
    as close; otherwise the difflib ratio."""
    if not a or not b or a[0] != b[0] or abs(len(a) - len(b)) > 2:
        return 0.0
    if len(a) >= 4 and len(a) == len(b) and sorted(a) == sorted(b):
        if sum(x != y for x, y in zip(a, b)) == 2:
            return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()


# ─── Vocabulary: specialty, subspecialty, tag ───────────────────────────

def _entry_dict(e, spelling: str | None = None) -> dict:
    out = {"name": e.canonical, "key": e.key, "kind": e.kind}
    if e.rule == "joint":
        vocab = vocabulary.load()
        out["stands_for"] = [vocab.entry(k).canonical for k in e.stands_for if vocab.entry(k)]
    if spelling and fold(spelling) != fold(e.canonical):
        out["matched"] = spelling
    return out


def _offerable(e) -> bool:
    """Every entry a clinic can be given. An entry a deployment's optional hidden list names (docs/configuration.md)
    is still a standard name: the list narrows what a directory shows, not what a name is. Search-only entries are
    not names."""
    return e is not None and e.rule != "search_only"


def _vocab_kinds(kind: str) -> tuple:
    return vocabulary.TOKEN_KINDS if kind == "tag" else (kind,)


def _vocab_answer(value: str, kind: str) -> Answer:
    vocab = vocabulary.load()
    kinds = _vocab_kinds(kind)
    exact = []
    for k in kinds:
        key = vocab.exact_key(k, value, include_reserved=True)
        e = vocab.entry(key) if key else None
        if _offerable(e) and e not in exact:
            exact.append(e)
    if kind == "tag" and len(exact) > 1:
        # One spelling, two tag kinds: the token rule picks one, or none (then it is a choice for a person).
        token = vocab.exact_token_key(value)
        exact = [vocab.entry(token)] if token and _offerable(vocab.entry(token)) else exact
    if len(exact) == 1:
        e = exact[0]
        return Answer(value, kind, STANDARD, _entry_dict(e), changed=value.strip() != e.canonical)
    if len(exact) > 1:
        return Answer(value, kind, SUGGESTION, suggestions=tuple(_entry_dict(e) for e in exact),
                      reason="That spelling names more than one standard name.")
    # A word that fits several standard names ("Therapist"): every one is offered, none applied.
    shared = [vocab.entry(k) for k in _shared_spellings().get((kind, fold(value)), ())]
    shared = [e for e in shared if _offerable(e) and e.kind in kinds]
    if shared:
        return Answer(value, kind, SUGGESTION, suggestions=tuple(_entry_dict(e) for e in shared),
                      reason="That word fits more than one standard name.")
    # A close call: a name the vocabulary leaves to a person, with the entry it is near.
    norm = vocabulary.normalise(value)
    for c in _close_calls():
        if c["printed"] == norm and c.get("target_key"):
            e = vocab.entry(c["target_key"])
            if _offerable(e) and e.kind in kinds:
                return Answer(value, kind, SUGGESTION, suggestions=(_entry_dict(e),),
                              reason="Close to a standard name; it is not changed without you.")
    found = _near(value, vocab, kinds)
    if found:
        return Answer(value, kind, SUGGESTION, suggestions=tuple(found),
                      reason="Close to a standard name; it is not changed without you.")
    return Answer(value, kind, NONE, reason="No standard name is close; it is kept as typed.")


SHARED_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "shared-spellings.json"


@lru_cache(maxsize=1)
def _shared_spellings() -> dict:
    """{(kind, folded word): (entry keys)}: words a referral desk writes that fit several standard names
    (app/vocabulary_sources/shared-spellings.json)."""
    data = json.loads(SHARED_FILE.read_text(encoding="utf-8"))
    return {(e["kind"], fold(e["spelling"])): tuple(e["keys"]) for e in data["entries"]}


@lru_cache(maxsize=4)
def _close_calls_for(_stamp) -> tuple:
    path = vocabulary.DEFAULT_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    return tuple({"printed": vocabulary.normalise(c["printed"]), "target_key": c.get("target_key"),
                  "why": c.get("why")} for c in data.get("close_calls", ()))


def _close_calls() -> tuple:
    st = vocabulary.DEFAULT_PATH.stat()
    return _close_calls_for((st.st_mtime_ns, st.st_size))


def _near(value: str, vocab, kinds) -> list[dict]:
    """Entries close to `value`: a shortened spelling (its whole first words, or 6+ letters and most of it), or a
    typo of a spelling (`_ratio` >= CLOSE: same first letter, length within two letters)."""
    probe = fold(value)
    if not probe or len(probe) > MAX_VALUE:
        return []
    scored: dict[str, tuple[float, Any, str]] = {}
    for e in vocab.entries:
        if e.kind not in kinds or not _offerable(e):
            continue
        for spelling in (e.canonical, *e.replaces):
            s = fold(spelling)
            if not s:
                continue
            score = _ratio(probe, s)
            # A shortened name: the whole first words of a spelling, or most of it (6+ letters, 60% of it).
            if len(probe) >= 4 and (s.startswith(probe + " ")
                                    or (s.startswith(probe) and len(probe) >= 6 and len(probe) >= 0.6 * len(s))):
                score = max(score, 0.9)
            if score >= CLOSE and score > scored.get(e.key, (0,))[0]:
                scored[e.key] = (score, e, spelling)
    best = sorted(scored.values(), key=lambda t: (-t[0], t[1].canonical))[:MAX_SUGGESTIONS]
    return [dict(_entry_dict(e, spelling), score=round(score, 3)) for score, e, spelling in best]


# ─── Insurance ──────────────────────────────────────────────────────────

@dataclass
class InsuranceIndex:
    """The insurance list a database holds, ready for lookups: its line nodes (a clinic's options) by insurer, and
    other names. Build it with `from_rows` from `insurance_nodes` rows and the list's other names."""
    lines: dict = field(default_factory=dict)        # insurer name -> {line|None: node}
    states: dict = field(default_factory=dict)       # insurer name -> set of states ([] national)
    programs: dict = field(default_factory=dict)     # fold(program name) -> node
    names: dict = field(default_factory=dict)        # fold(insurer name or other name) -> [insurer names]
    full: dict = field(default_factory=dict)         # fold(line node name) -> node
    medicaid: set = field(default_factory=set)       # the state Medicaid programs (insurer names)
    by_state: dict = field(default_factory=dict)     # (fold(name), state) -> [insurer names]: "BCBS" in Florida
    state_lines: dict = field(default_factory=dict)  # (fold(name), state) -> [line nodes]: "Passport" in Kentucky
    former: dict = field(default_factory=dict)       # (fold(name), state or None) -> [insurer names]: "Optima"

    @classmethod
    def from_rows(cls, rows, other_names=()) -> InsuranceIndex:
        ix = cls()
        for r in rows:
            if r["level"] == "insurer":
                ix.states[r["insurer"]] = set(r.get("states") or ())
                ix.names.setdefault(fold(r["insurer"]), []).append(r["insurer"])
            elif r["level"] == "line":
                ix.lines.setdefault(r["insurer"], {})[r.get("line")] = r
                ix.full[fold(r["name"])] = r
                if r.get("line") is None:
                    ix.programs[fold(r["name"])] = r
        for o in other_names:
            held = [n for n in o["stands_for"] if n in ix.lines]
            if held and o.get("former"):
                # A retired name ("Optima" is now Sentara Health Plans): only ever a suggestion.
                bucket = ix.former.setdefault((fold(o["name"]), o.get("state")), [])
                bucket.extend(n for n in held if n not in bucket)
                continue
            if held and o.get("state") and o.get("line"):
                # One line of an insurer in one state ("Passport" in Kentucky is Molina's Medicaid plan).
                bucket = ix.state_lines.setdefault((fold(o["name"]), o["state"]), [])
                bucket.extend(ix.lines[n][o["line"]] for n in held
                              if o["line"] in ix.lines[n] and ix.lines[n][o["line"]] not in bucket)
                continue
            if held and o.get("state"):
                # A name that means a state's own insurer ("BCBS" in Florida is Florida Blue).
                bucket = ix.by_state.setdefault((fold(o["name"]), o["state"]), [])
                bucket.extend(n for n in held if n not in bucket)
                continue
            if held and o.get("line"):
                # A name for one line of an insurer ("Aetna Better Health": Aetna's Medicaid plans).
                nodes = [ix.lines[n][o["line"]] for n in held if o["line"] in ix.lines[n]]
                if len(nodes) == 1:
                    ix.full.setdefault(fold(o["name"]), nodes[0])
                continue
            if held:
                bucket = ix.names.setdefault(fold(o["name"]), [])
                bucket.extend(n for n in held if n not in bucket)
        ix.medicaid = {i for k, held in ix.names.items() if "medicaid" in k.split()
                       for i in held if None in ix.lines.get(i, {})}
        return ix

    def sells_in(self, insurer: str, state: str | None) -> bool:
        if not state:
            return True
        st = self.states.get(insurer) or set()
        lines = self.lines.get(insurer, {})
        return not st or state in st or any(not n.get("states") or state in n["states"] for n in lines.values())


def _node(n: dict) -> dict:
    return {"name": n["name"], "id": n["id"], "insurer": n["insurer"], "line": n.get("line"), "kind": "insurance"}


def _split_line(text: str) -> tuple[str, str | None]:
    """(insurer part, line) for a folded heading: a line word at its end or start ("aetna medicare", "medicaid
    nhp"); the longest such word wins."""
    words = text.split()
    for n in (3, 2, 1):
        if len(words) > n:
            tail, head = " ".join(words[-n:]), " ".join(words[:-n])
            if tail in LINE_WORDS:
                return head, LINE_WORDS[tail]
            lead, rest = " ".join(words[:n]), " ".join(words[n:])
            if lead in LINE_WORDS:
                return rest, LINE_WORDS[lead]
    return text, None


def _insurance_answer(value: str, ix: InsuranceIndex | None, state: str | None) -> Answer:
    kind = "insurance"
    if ix is None or not ix.lines:
        return Answer(value, kind, NONE, reason="No insurance list is loaded; it is kept as typed.")
    probe = fold(value)
    if probe in ix.full:
        node = ix.full[probe]
        return Answer(value, kind, STANDARD, _node(node), changed=value.strip() != node["name"])
    # A program by name or other name ("Medicare", "MassHealth", "Medicaid" with a state).
    insurers = ix.names.get(probe, [])
    programs = [i for i in insurers if None in ix.lines.get(i, {})]
    if probe == "medicaid":
        programs = sorted(ix.medicaid)
    if programs:
        local = [i for i in programs if ix.sells_in(i, state)] if state else programs
        if probe == "medicaid" and state:
            local = [i for i in programs if state in ix.states.get(i, set())]
        if len(local) == 1:
            node = ix.lines[local[0]][None]
            return Answer(value, kind, STANDARD, _node(node), changed=value.strip() != node["name"])
        pool = local or programs
        return Answer(value, kind, SUGGESTION,
                      suggestions=tuple(_node(ix.lines[i][None]) for i in sorted(pool)[:MAX_SUGGESTIONS]),
                      reason="That name fits more than one program; a state settles it.")
    head, line = _split_line(probe)
    # A name that means one line of an insurer in the clinic's state ("Passport" in Kentucky), with any other insurer
    # in the state that carries the name.
    for key, ln in ((probe, None), (head, line)):
        nodes = ix.state_lines.get((key, state), []) if state else []
        if ln is not None:
            nodes = [n for n in nodes if n.get("line") == ln]
        if nodes:
            others = [n for i in ix.names.get(key, []) if ix.sells_in(i, state) and i not in {m["insurer"] for m in nodes}
                      for l_, n in sorted(ix.lines.get(i, {}).items(), key=_line_order)
                      if (ln is None or l_ == ln) and _in_state(n, state)]
            held = {m["insurer"] for m in nodes} | {n["insurer"] for n in others}
            others += [n for n in _options(ix, [i for i in _near_insurer(key, ix, state) if i not in held], ln, state)
                       if _in_state(n, state)]
            if len(nodes) == 1 and not others:
                return Answer(value, kind, STANDARD, _node(nodes[0]), changed=value.strip() != nodes[0]["name"])
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in (nodes + others)[:MAX_SUGGESTIONS]),
                          reason="That name fits more than one plan in this state.")
    # A retired name ("Optima", "AllWays"): the insurer that took its place, as a suggestion only.
    for key, ln in ((probe, None), (head, line)):
        gone = (ix.former.get((key, state), []) if state else []) or (
            ix.former.get((key, None), []) if not any(ix.sells_in(i, state) for i in ix.names.get(key, [])) else [])
        if gone:
            return _former_answer(value, ix, gone, ln, state)
    found = ix.by_state.get((head, state), []) if state else []
    found = found or ix.names.get(head, [])
    if not found and line is not None and probe in ix.names:
        # A name with a line word inside it ("VillageCareMAX Total Advantage", "Medicare Platino") is one insurer.
        head, line, found = probe, None, ix.names[probe]
    if found and state and not any(ix.sells_in(i, state) for i in found):
        # The name is an insurer that does not sell in the clinic's state: an insurer close to it that does comes
        # first; the other one is offered only with the reason said.
        near = _near_insurer(head, ix, state)
        options = _options(ix, near, line, state)
        if options:
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                          reason="Close to an insurer in this state; it is not changed without you.")
        options = _options(ix, found, line, None)
        if options:
            names = ", ".join(sorted(set(found)))
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                          reason=f"{names} is on the list, but not in {state}; it is not changed without you.")
    if found:
        local = [i for i in found if ix.sells_in(i, state)] or found
        if line is None:
            # An insurer with no line named: which line is the person's choice.
            # The lines it sells in the clinic's state first, then its others.
            every = [n for i in local for _, n in sorted(ix.lines.get(i, {}).items(), key=_line_order)]
            options = [n for n in every if _in_state(n, state)] + [n for n in every if not _in_state(n, state)]
            if len(options) == 1 and options[0].get("line") is None:
                return Answer(value, kind, STANDARD, _node(options[0]), changed=value.strip() != options[0]["name"])
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                          reason="Which line (Commercial, Medicaid, Medicare, Duals) is it?")
        hits = [ix.lines[i][line] for i in local if line in ix.lines.get(i, {})]
        if len(hits) == 1:
            return Answer(value, kind, STANDARD, _node(hits[0]), changed=value.strip() != hits[0]["name"])
        if hits:
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in hits[:MAX_SUGGESTIONS]),
                          reason="That name fits more than one insurer.")
        options = [n for i in local for n in ix.lines.get(i, {}).values()]
        return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                      reason=f"The list holds no {line} line for that insurer.")
    near = _near_insurer(head, ix, state)
    if near:
        options = []
        for i in near:
            lines = ix.lines.get(i, {})
            if line is not None and line in lines:
                options.append(lines[line])
            elif line is None:
                options.extend(n for _, n in sorted(lines.items(), key=_line_order))
        if options:
            return Answer(value, kind, SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                          reason="Close to an insurer on the list; it is not changed without you.")
    return Answer(value, kind, NONE, reason="No insurer on the list is close; it is kept as typed.")


def _options(ix: InsuranceIndex, insurers, line: str | None, state: str | None) -> list:
    """The line nodes to offer for some insurers: the line typed, or all their lines, those in the state first."""
    every = []
    for i in insurers:
        lines = ix.lines.get(i, {})
        if line is not None:
            every.extend([lines[line]] if line in lines else [])
        else:
            every.extend(n for _, n in sorted(lines.items(), key=_line_order))
    return [n for n in every if _in_state(n, state)] + [n for n in every if not _in_state(n, state)]


def _former_answer(value: str, ix: InsuranceIndex, insurers, line: str | None, state: str | None) -> Answer:
    options = _options(ix, insurers, line, state) or _options(ix, insurers, None, state)
    names = ", ".join(sorted(set(insurers)))
    where = "" if not state or any(ix.sells_in(i, state) for i in insurers) else f" (not in {state})"
    return Answer(value, "insurance", SUGGESTION, suggestions=tuple(_node(n) for n in options[:MAX_SUGGESTIONS]),
                  reason=f"That is a former name; the plan is now {names}{where}. It is not changed without you.")


def _line_order(item) -> tuple:
    ln = item[0]
    return (LINES.index(ln) if ln in LINES else len(LINES),)


def _in_state(node: dict, state: str | None) -> bool:
    return not state or not node.get("states") or state in node["states"]


def _near_insurer(head: str, ix: InsuranceIndex, state: str | None) -> list[str]:
    if not head or len(head) > MAX_VALUE:
        return []
    scored = {}
    # A state written as its code ("Neighborhood Health Plan of RI") is compared as the state's name too.
    m = re.search(r"\b([a-z]{2})$", head)
    spelled = None
    if m and m.group(1).upper() in geo_names.STATE_NAMES and len(head) > 3:
        spelled = fold(head[: m.start()] + geo_names.STATE_NAMES[m.group(1).upper()])
    for name, insurers in ix.names.items():
        score = max(_ratio(head, name), _ratio(spelled, name) if spelled else 0.0)
        if len(head) >= 4 and name.startswith(head + " "):
            score = max(score, 0.9)
        if score >= CLOSE:
            for i in insurers:
                if ix.sells_in(i, state) and score > scored.get(i, 0):
                    scored[i] = score
    return [i for i, _ in sorted(scored.items(), key=lambda t: (-t[1], t[0]))][:MAX_SUGGESTIONS]


_index_cache: dict = {}


def insurance_index(db) -> InsuranceIndex | None:
    """The insurance list a database holds, as an index; built once per loaded version (None when none is loaded).
    The read route and the spreadsheet load share it."""
    from . import insurer_reference
    from .models import InsuranceNode, InsurerReference

    versions = db.query(InsurerReference.version, InsurerReference.sha256).all()
    if not versions:
        return None
    stamp = tuple(sorted(versions))
    if stamp not in _index_cache:
        rows = [{c: getattr(n, c) for c in ("id", "level", "name", "insurer", "line", "kind", "states")}
                for n in db.query(InsuranceNode).all()]
        version, sha = stamp[0]
        if insurer_reference.list_of(version) == "us":
            us = insurer_reference.LISTS["us"]
            others = (insurer_reference.reference("us").other_names + us_other_names()) if (version, sha) == us else ()
        else:
            others = sample_other_names()
        _index_cache.clear()
        _index_cache[stamp] = InsuranceIndex.from_rows(rows, others)
    return _index_cache[stamp]


US_NAMES_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "insurer-other-names-us.json"


@lru_cache(maxsize=1)
def us_other_names() -> tuple:
    """Names people write for insurers of the U.S. list that it does not carry, each with its public source
    (app/vocabulary_sources/insurer-other-names-us.json)."""
    doc = json.loads(US_NAMES_FILE.read_text(encoding="utf-8"))
    return tuple(doc["entries"])


@lru_cache(maxsize=1)
def sample_other_names() -> tuple:
    """The sample list's other names (app/vocabulary_sources/insurer-aliases.json)."""
    data = json.loads(ALIASES_FILE.read_text(encoding="utf-8"))
    return tuple({"name": e["name"], "stands_for": list(e["stands_for"])} for e in data.get("entries", ()))


# ─── Towns ──────────────────────────────────────────────────────────────

def _town_dict(geoid: str, place_id: str | None = None, plain: bool = False) -> dict:
    """A town as an answer: "name" is its everyday name when it is the answer (plain), its label among
    suggestions (the label tells same-named towns apart: "Springfield, Delaware County"); "label", the Census
    GEOID and the official Census name ("official_name": "Nashville-Davidson") are kept underneath."""
    t = geo_reference.town(geoid) or {}
    label = t.get("label") or t.get("display") or t.get("name") or geoid
    name = (t.get("display") or label) if plain else label
    if place_id:
        p = geo_reference.place(place_id) or {}
        if p.get("card"):
            name = label = p["card"]
    out = {"name": name, "label": label, "official_name": t.get("name"), "geoid": geoid,
           "state": t.get("state"), "county_id": t.get("county_id"), "kind": "town"}
    if place_id:
        out["place_id"] = place_id
    return out


def _town_answer(value: str, state: str | None, zip5: str | None, county: str | None) -> Answer:
    r = geo_names.resolve(value, state or "", zip5=zip5, county=county)
    if r.settled:
        town = _town_dict(r.geoid, r.place_id, plain=True)
        return Answer(value, "town", STANDARD, town, changed=value.strip() != town["name"])
    if r.status == "unsettled" and r.candidates:
        return Answer(value, "town", SUGGESTION,
                      suggestions=tuple(_town_dict(g) for g in r.candidates[:MAX_SUGGESTIONS * 2]),
                      reason=r.reason)
    near = _near_towns(value, state) if r.reason != "The name ends with another state." else []
    if near:
        return Answer(value, "town", SUGGESTION, suggestions=tuple(_town_dict(g) for g in near),
                      reason="Close to a town's name; it is not changed without you.")
    return Answer(value, "town", NONE, reason=r.reason or "No town is close; it is kept as typed.")


def place_answer(value: str, place: dict) -> Answer:
    """The standard answer for a part of a town (a `geo_reference` place row): its town, under the place's name."""
    town = _town_dict(place["geoid"], place["id"], plain=True)
    return Answer(value, "town", STANDARD, town, changed=value.strip() != town["name"])


def _near_towns(value: str, state: str | None) -> list[str]:
    """Towns of the state whose name is a typo away from `value` (ratio >= TOWN_CLOSE)."""
    if not state or state not in geo_names.STATE_NAMES:
        return []
    probe = geo_names.key(value)
    if len(probe) < 4:
        return []
    ix = geo_names._index(state)
    scored: dict[str, float] = {}
    for k, geoids in ix.exact.items():
        if abs(len(k) - len(probe)) > 3 and not k.startswith(probe):
            continue
        score = _ratio(probe, k)
        if len(probe) >= 6 and k.startswith(probe):     # a short form of the name ("St. Pete")
            score = max(score, TOWN_CLOSE)
        if score >= TOWN_CLOSE:
            for g in geoids:
                scored[g] = max(scored.get(g, 0), score)
    return [g for g, _ in sorted(scored.items(), key=lambda t: (-t[1], t[0]))][:MAX_SUGGESTIONS]


# ─── The one entry point ────────────────────────────────────────────────

def answer(value: str, kind: str, state: str | None = None, *, zip5: str | None = None, county: str | None = None,
           insurance: InsuranceIndex | None = None) -> Answer:
    """The standard name for `value` (see the module docstring)."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of: {', '.join(KINDS)}")
    value = value or ""
    if not value.strip() or len(value) > MAX_VALUE:
        return Answer(value, kind, NONE, reason="Nothing to match; it is kept as typed.")
    state = (state or "").strip().upper() or None
    if kind == "town":
        return _town_answer(value, state, zip5, county)
    if kind == "insurance":
        return _insurance_answer(value, insurance, state)
    return _vocab_answer(value, kind)
