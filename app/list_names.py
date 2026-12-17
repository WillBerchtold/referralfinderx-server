"""What a value typed in a clinic's spreadsheet is, for the spreadsheet load (app/list_load.py).

One function, `suggest`, for towns, specialties, subspecialties, tags and insurance headings. Its answer is the one
`GET /vocabulary/standard` gives for the same value (app/standard_names.py), read in the review's words:

* `standard`: a known spelling of exactly one standard name. The value becomes the standard name (`standard`), and
  the review shows the change with its office count.
* `suggest`: a close spelling, or a name that fits more than one standard value (a town two places share, an
  insurer without its line). Nothing is applied unless the person accepts one of `suggestions`; left alone, the
  value is kept as typed.
* `own`: nothing close. The value is kept as typed, as the clinic's own.

A town is answered with the row's state, ZIP and county; the clinic's own towns come first (list_load._Towns). An
insurance heading is answered against the insurance list the database holds, in the clinic's state.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from . import standard_names

KINDS = ("town", "specialty", "subspecialty", "tag", "insurance")


@dataclass
class NameAnswer:
    outcome: str  # "standard", "suggest" or "own"
    standard: Optional[str] = None
    # [{value, label}]: `value` is what the load uses when accepted (a town's Census id, a specialty's name, an
    # insurance line's id as text).
    suggestions: list = field(default_factory=list)
    # An insurance heading's standard line, as the list holds it (the load links the clinic's plan to it).
    node: Optional[dict] = None
    # An insurance heading that names an insurer the list knows but no line ("Aetna"): its `suggestions` are that
    # insurer's lines, the ones it sells in the clinic's state first (`in_state`), and the review asks which it covers.
    ask_lines: bool = False
    # A specialty cell that names one part of a specialty ("Peds dentist"): `standard` is the specialty
    # ("Dentistry") and this the part ("Pediatric Dentistry"), kept as a tag.
    subspecialty: Optional[str] = None
    # A heading written as a question ("Takes Medicaid?"): what was read ("Medicaid").
    read_as: Optional[str] = None


def _vocabulary_answer(kind: str, typed: str) -> NameAnswer:
    got = standard_names.answer(typed, kind)
    if kind == "specialty" and got.outcome == standard_names.NONE:
        part = _part_of_specialty(typed)
        if part is not None:
            return part
    if got.outcome == standard_names.STANDARD:
        return NameAnswer("standard", got.standard["name"])
    if got.outcome == standard_names.SUGGESTION:
        names: list = []
        for s in got.suggestions:
            if s["name"] not in names:
                names.append(s["name"])
        return NameAnswer("suggest", None, [{"value": n, "label": n} for n in names])
    return NameAnswer("own")


def _part_of_specialty(typed: str) -> Optional[NameAnswer]:
    """A specialty cell that is a standard subspecialty of exactly one specialty: that specialty, with the part."""
    from . import vocabulary

    got = standard_names.answer(typed, "subspecialty")
    if got.outcome != standard_names.STANDARD:
        return None
    entry = vocabulary.load().entry(got.standard.get("key")) if got.standard.get("key") else None
    parents = [vocabulary.load().entry(k) for k in (getattr(entry, "parents", None) or ())]
    parents = [e for e in parents if e is not None and e.kind == "specialty"]
    if len(parents) != 1:
        return None
    return NameAnswer("standard", parents[0].canonical, subspecialty=got.standard["name"])


# A heading written as a question or a sentence: the words around the plan's name ("Takes Medicaid?", "Accepts
# Aetna", "In network with BCBS?", "¿Acepta Medicaid?").
_QUESTION = re.compile(
    r"^\s*[¿¡]?\s*(?:(?:do|does)\s+(?:you|we|they|it|the\s+office)\s+)?"
    r"(?:takes?|taking|accepts?|accepting|accepted|participates?\s+in|participating\s+in|contracted\s+with|"
    r"in[\s-]+network\s+(?:with|for)|in[\s-]+network|credentialed\s+(?:with|for)|acepta[n]?|aceptamos)\s+",
    re.I)
_QUESTION_TAIL = re.compile(r"(?:\s+(?:accepted|in[\s-]+network|taken|y\s*/\s*n|yes\s*/\s*no))?\s*[?:]*\s*$", re.I)


def plain_heading(typed: str) -> str:
    """An insurance heading without the words around the plan's name; the heading itself when nothing is left."""
    text = _QUESTION_TAIL.sub("", _QUESTION.sub("", typed or "", count=1)).strip(" ?¿:-")
    return text or (typed or "").strip()


def _insurance_answer(typed: str, state: str, index) -> NameAnswer:
    plain = plain_heading(typed)
    if plain != typed.strip():
        got = _insurance_answer(plain, state, index)
        got.read_as = plain
        return got
    got = standard_names.answer(typed, "insurance", state or None, insurance=index)
    if got.outcome == standard_names.STANDARD:
        return NameAnswer("standard", got.standard["name"], node=got.standard)
    if got.outcome == standard_names.SUGGESTION:
        head, line = standard_names._split_line(standard_names.fold(typed))
        ask = (index is not None and line is None and bool(index.names.get(head))
               and all(s["insurer"] in index.names[head] for s in got.suggestions))
        options = []
        for s in got.suggestions:
            option = {"value": str(s["id"]), "label": s["name"]}
            if ask:
                node = index.full.get(standard_names.fold(s["name"])) or {}
                option["in_state"] = not state or not node.get("states") or state in node["states"]
            options.append(option)
        return NameAnswer("suggest", None, options, ask_lines=ask)
    return NameAnswer("own")


def suggest(kind: str, typed: str, *, state: str = "", zip5: str = "", county: str = "", towns=None,
            insurance=None) -> NameAnswer:
    """The outcome for one typed value of `kind`. A town needs its `state` (and its row's `zip5` and `county`) and
    the load's town finder; an insurance heading the clinic's `state` and the database's insurance list."""
    if kind not in KINDS:
        raise ValueError(kind)
    if kind == "town":
        answer = towns.find(typed, state, zip5, county)
        if answer.kind in ("own", "linked"):
            return NameAnswer("standard", answer.standard)
        options = answer.choices if answer.kind == "choose" else answer.suggestions
        if options:
            return NameAnswer("suggest", None, [{"value": o["geoid"], "label": o["label"] or o["name"]}
                                                for o in options])
        return NameAnswer("own")
    if kind == "insurance":
        return _insurance_answer(typed, state, insurance)
    return _vocabulary_answer(kind, typed)
