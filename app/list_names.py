"""What a value typed in a clinic's spreadsheet is, for the spreadsheet load (app/list_load.py): one function,
`suggest`, for towns, specialties, subspecialties, tags and insurance names, so that a fuller set of standard lists can
take its place without the load changing.

Each typed value has one of three outcomes:

* `standard`: a spelling the lists know. The value becomes the standard name (`standard`), and the review shows
  the change with its office count.
* `suggest`: a close spelling, or a name that fits more than one standard value. Nothing is applied unless the
  person accepts one of `suggestions`; left alone, the value is kept as typed.
* `own`: anything else. The value is kept as typed, as the clinic's own.

Today's lookups: towns, the loaded geography (`list_load._Towns`); specialties and subspecialties, the shipped
vocabulary (app/vocabulary.py) and close spellings of its names; tags (services, procedures, conditions, tests and
subspecialties), the same vocabulary read as the office editor reads a tag; insurance names, none (the shipped insurance list
is sample data, so a clinic's plan names are always its own).
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Optional

from . import vocabulary

KINDS = ("town", "specialty", "subspecialty", "tag", "insurance")


@dataclass
class NameAnswer:
    outcome: str  # "standard", "suggest" or "own"
    standard: Optional[str] = None
    # [{value, label}]: `value` is what the load uses when accepted (a town's Census id, a specialty's name).
    suggestions: list = field(default_factory=list)


def _vocabulary_answer(kind: str, typed: str) -> NameAnswer:
    names = []
    if kind == "tag":
        # A tag is read as the office editor reads one: the first tag kind with a hit.
        hits = [(e.key, e.canonical) for e in vocabulary.lookup_token(typed)]
        kinds = vocabulary.TOKEN_KINDS
    else:
        hits = vocabulary.lookup(kind, typed)
        kinds = (kind,)
    for key, canonical in hits:
        entry = vocabulary.entry(key)
        if (entry is None or not entry.reserved) and canonical not in names:
            names.append(canonical)
    if len(names) == 1:
        return NameAnswer("standard", names[0])
    if len(names) > 1:
        return NameAnswer("suggest", None, [{"value": n, "label": n} for n in names])
    canon = {e.canonical for e in vocabulary.load().entries if e.kind in kinds and not e.reserved}
    close = difflib.get_close_matches(typed.strip(), sorted(canon), n=3, cutoff=0.85)
    if not close:
        close = difflib.get_close_matches(typed.strip().casefold(), sorted(c.casefold() for c in canon), n=3,
                                          cutoff=0.85)
        by_fold = {c.casefold(): c for c in canon}
        close = [by_fold[c] for c in close]
    if close:
        return NameAnswer("suggest", None, [{"value": n, "label": n} for n in close])
    return NameAnswer("own")


def suggest(kind: str, typed: str, *, state: str = "", towns=None) -> NameAnswer:
    """The outcome for one typed value of `kind` (a town needs its `state` and the load's town finder)."""
    if kind not in KINDS:
        raise ValueError(kind)
    if kind == "town":
        answer = towns.find(typed, state)
        if answer.kind in ("own", "linked"):
            return NameAnswer("standard", answer.standard)
        options = answer.choices if answer.kind == "choose" else answer.suggestions
        if options:
            return NameAnswer("suggest", None, [{"value": o["geoid"], "label": o["label"] or o["name"]}
                                                for o in options])
        return NameAnswer("own")
    if kind in ("specialty", "subspecialty", "tag"):
        return _vocabulary_answer(kind, typed)
    return NameAnswer("own")
