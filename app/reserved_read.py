r"""Reserved categories, hidden at read time, including any office a clinic added itself.

The marker is the switch file the copy tools already apply,
`app/vocabulary_sources/reserved.json` (the engine's `vocab/reserved.json`,
byte-copied): its reserved `specialty` entries, plus the printed specialties
its `office_kind_specialties` maps to a reserved office kind (Dentistry ->
general_dentistry). Switching a category on in that file shows it again; no
list is written here.

The rule is the copy tools' own (`_reserved_filter`): an office is hidden when
it names at least one specialty -- its text `specialty`, its `specialty_id`'s
name, or a live `office_specialties` link -- and every one it names is
reserved. An office with one shown specialty stays shown.

`shown(org_id)` is the one SQL predicate; `routers.offices._apply_filters`
applies it, so every directory read built on `apply_office_filters` /
`directory_search.apply_directory_filters` (the office list and groups, the
directory search tree and its context rows, the filter counts, the onboarding
baseline) carries it. The reads that do not go through that helper call
`shown` or `is_hidden` themselves.

The keep rule: the
switch file's `office_kind_keep` patterns (infusion, oral surgery and the
dental specialties, special-care dentistry) are never a hidden kind. An office
whose own name, its printed subspecialty text, or one of its live
subspecialty names (`office_subspecialties` -> an active `subspecialties` row)
matches one stays shown, whatever specialties it names. The patterns are
Python regexes; `translate_keep_pattern` turns each, once per file change,
into the same rule for both databases (Postgres `~*` with `\y` for `\b`;
SQLite through SQLAlchemy's `regexp` function with `(?i)`). A space in a
pattern matches any run of whitespace, so "Pediatric  Dentistry" counts. A
pattern the translator cannot convert safely is logged once and left out of
the SQL (tests/test_reserved_keep_rules.py fails on it).

What it cannot see: the switch file's `office_kind_patterns` (the engine's
hide patterns on an office's own name, applied when it files a row). A
clinic-added office carries no stored kind; an office hidden only by its name
pattern is not hidden here. Names alone never hide; they only keep.

The master, the engine routes and the copy tools never call this module.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import NamedTuple, Optional

from sqlalchemy import String, and_, bindparam, exists, false, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.types import TypeDecorator

from . import reserved_lifts
from .models import Office, OfficeSpecialty, OfficeSubspecialty, Specialty, Subspecialty

logger = logging.getLogger(__name__)

RESERVED_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "reserved.json"

_lock = threading.Lock()


class KeepRule(NamedTuple):
    """The switch file's keep patterns, ready for SQL: `py` (SQLite, Python
    `re`) and `pg` (Postgres ARE) are one alternation each; `skipped` are the
    patterns that could not be translated safely (left out, logged once)."""
    patterns: tuple
    py: str
    pg: str
    skipped: tuple


_NO_KEEP = KeepRule((), "", "", ())
_cache: dict = {"stamp": None, "names": frozenset(), "keep": _NO_KEEP}


def _norm(name) -> str:
    return " ".join(str(name or "").split()).lower()


def _parse(doc: dict) -> frozenset:
    entries = doc.get("entries") or []
    names = {_norm(e["name"]) for e in entries
             if isinstance(e, dict) and e.get("kind") == "specialty" and e.get("reserved") is True}
    kinds = {_norm(e["name"]).replace(" ", "_") for e in entries
             if isinstance(e, dict) and e.get("kind") == "office_kind" and e.get("reserved") is True}
    lifts = reserved_lifts.kind_lifts(doc)
    for printed, kind in (doc.get("office_kind_specialties") or {}).items():
        # A kind lifted for this very specialty never hides it (Home Health is never hidden as home_health).
        if _norm(kind).replace(" ", "_") in kinds and not reserved_lifts.kind_lifted(kind, [printed], lifts):
            names.add(_norm(printed))
    # A specialty a lift names is a shown specialty, whatever else maps to it.
    names -= reserved_lifts.lifted_specialty_names(lifts)
    names.discard("")
    return frozenset(names)


# Escapes both dialects read the same way (outside a [...] class).
_SAME_ESCAPES = set("wsdWSD")
# Inside a class, Postgres refuses \W \S \D and reads \b as backspace.
_CLASS_ESCAPES = set("wsd")


def translate_keep_pattern(pattern: str) -> Optional[tuple]:
    r"""(python_form, postgres_form) for one keep pattern, or None when it uses
    anything the two engines might read differently. Allowed: literals,
    `.`, `^`, `$`, `|`, groups `( )` `(?: )` `(?= )` `(?! )`, classes
    `[...]`, greedy `? * + {m,n}`, `\b` (Postgres `\y`), `\w \s \d` (and
    their capitals outside a class) and escaped punctuation. A space becomes
    `\s+` (`\s` inside a class), so runs of whitespace match."""
    try:
        re.compile(pattern)
    except re.error:
        return None
    py, pg = [], []
    i, n, in_class = 0, len(pattern), False
    prev_quant = False  # the last token was a quantifier (a following ? would make it lazy)
    while i < n:
        c = pattern[i]
        quant = False
        if c == "\\":
            if i + 1 >= n:
                return None
            e = pattern[i + 1]
            if e == "b" and not in_class:
                py.append("\\b")
                pg.append("\\y")
            elif e in (_CLASS_ESCAPES if in_class else _SAME_ESCAPES):
                py.append("\\" + e)
                pg.append("\\" + e)
            elif not e.isalnum() and e not in " _":
                py.append("\\" + e)
                pg.append("\\" + e)
            else:
                return None
            i += 2
            prev_quant = False
            continue
        if in_class:
            if c == "]":
                in_class = False
                py.append(c)
                pg.append(c)
            elif c == " ":
                py.append("\\s")
                pg.append("\\s")
            elif c == "[":
                return None  # nested class / POSIX class syntax differs
            else:
                py.append(c)
                pg.append(c)
            i += 1
            continue
        if c == "[":
            in_class = True
            py.append(c)
            pg.append(c)
            if pattern[i + 1:i + 2] == "^":
                py.append("^")
                pg.append("^")
                i += 1
            if pattern[i + 1:i + 2] == "]":
                py.append("\\]")
                pg.append("\\]")
                i += 1
        elif c == "(":
            if pattern[i + 1:i + 2] == "?":
                head = pattern[i:i + 3]
                if head not in ("(?:", "(?=", "(?!"):
                    return None
                py.append(head)
                pg.append(head)
                i += 3
                prev_quant = False
                continue
            py.append(c)
            pg.append(c)
        elif c == " ":
            # A run of whitespace; grouped when a quantifier follows, so
            # "a ?b" never becomes the lazy "\\s+?".
            ws = "(?:\\s+)" if pattern[i + 1:i + 2] in ("?", "*", "+", "{") else "\\s+"
            py.append(ws)
            pg.append(ws)
        elif c in "?*+":
            if prev_quant:
                return None  # lazy or possessive quantifier
            quant = True
            py.append(c)
            pg.append(c)
        elif c == "{":
            j = pattern.find("}", i)
            if j < 0 or not re.fullmatch(r"\d+(?:,\d*)?", pattern[i + 1:j]):
                return None
            if prev_quant:
                return None
            py.append(pattern[i:j + 1])
            pg.append(pattern[i:j + 1])
            i = j + 1
            prev_quant = True
            continue
        else:
            py.append(c)
            pg.append(c)
        prev_quant = quant
        i += 1
    if in_class:
        return None
    return "".join(py), "".join(pg)


def _build_keep(patterns) -> KeepRule:
    kept, py, pg, skipped = [], [], [], []
    for p in patterns:
        if not isinstance(p, str) or not p:
            continue
        pair = translate_keep_pattern(p)
        if pair is None:
            skipped.append(p)
            logger.warning("reserved.json keep pattern %r cannot be run in SQL; it is left out of the read-time "
                           "keep rule", p)
            continue
        kept.append(p)
        py.append(f"(?:{pair[0]})")
        pg.append(f"(?:{pair[1]})")
    if not kept:
        return KeepRule((), "", "", tuple(skipped))
    return KeepRule(tuple(kept), "(?i)" + "|".join(py), "|".join(pg), tuple(skipped))


def _load(path: Path) -> dict:
    """Re-read the switch file when it changes; a file that will not parse
    keeps the last good reserved names and keep rule (logged once)."""
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return _cache
    with _lock:
        if _cache["stamp"] != stamp:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                names = _parse(doc)
                keep = _build_keep(doc.get("office_kind_keep") or [])
                _cache["names"], _cache["keep"] = names, keep
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.error("reserved.json could not be read; the last good reserved list stays in use")
            _cache["stamp"] = stamp
        return _cache


def reserved_names(path: Path = RESERVED_FILE) -> frozenset:
    """The reserved specialty names, lower-cased. Re-read when the file
    changes; a file that will not parse keeps the last good set (logged once)."""
    return _load(path)["names"]


def keep_rule(path: Path = RESERVED_FILE) -> KeepRule:
    """The switch file's `office_kind_keep` patterns, translated for SQL
    (same file, same reload as `reserved_names`)."""
    return _load(path)["keep"]


def is_reserved_name(name) -> bool:
    """A specialty name the switch file reserves:
    never offered as a pick, never counted."""
    return _norm(name) in reserved_names()


def _named(col):
    return func.lower(func.trim(func.coalesce(col, "")))


def shown(org_id: str):
    """SQL: this office is shown (not every specialty it names is reserved,
    or its name or a live subspecialty matches a keep pattern)."""
    by_specialty, kept = shown_parts()
    if by_specialty is None:
        return ~false()
    return by_specialty if kept is None else or_(by_specialty, kept)


def shown_parts():
    """(by_specialty, kept): the two halves of `shown`, each SQL correlated to
    Office, or None when the file holds no reserved name / no usable keep
    pattern. `by_specialty` is the specialty rule alone; both are compiled for
    Postgres as they are, so a count
    is this predicate, not a copy of it."""
    names = tuple(sorted(reserved_names()))
    if not names:
        return None, None
    text = _named(Office.specialty)
    # Own aliases, correlated to Office alone, so a caller whose query
    # already joins specialties or office links keeps its own FROM.
    main_s = aliased(Specialty)
    link_s = aliased(Specialty)
    link = aliased(OfficeSpecialty)

    def main(*clauses):
        return exists(select(main_s.id).where(
            main_s.org_id == Office.org_id, main_s.id == Office.specialty_id, *clauses).correlate(Office))

    def linked(*clauses):
        return exists(select(link.office_id)
                      .join(link_s, and_(link_s.org_id == link.org_id, link_s.id == link.specialty_id))
                      .where(link.org_id == Office.org_id, link.office_id == Office.id, link.ended_at.is_(None),
                             *clauses).correlate(Office))

    main_name, link_name = _named(main_s.name), _named(link_s.name)
    any_reserved = or_(text.in_(names), main(main_name.in_(names)), linked(link_name.in_(names)))
    any_shown = or_(
        and_(text != "", text.notin_(names)),
        main(main_name != "", main_name.notin_(names)),
        linked(link_name != "", link_name.notin_(names)),
    )
    keep = keep_rule()
    return or_(~any_reserved, any_shown), (_kept(keep) if keep.patterns else None)


class _KeepPattern(TypeDecorator):
    """The keep alternation as a bound value: the Python form on SQLite, the
    Postgres form on Postgres (one statement, cached per dialect)."""
    impl = String
    cache_ok = True

    def __init__(self, pg: str):
        super().__init__()
        self.pg = pg

    def process_bind_param(self, value, dialect):
        return self.pg if dialect.name == "postgresql" else value

    def process_literal_param(self, value, dialect):  # a compiled-with-literals statement
        return self.pg if dialect.name == "postgresql" else value


def _kept(keep: KeepRule):
    """SQL: the office's own name, its printed subspecialty text, or one of
    its live subspecialty names matches a keep pattern."""
    def match(col):
        return func.coalesce(col, "").regexp_match(
            bindparam(None, keep.py, type_=_KeepPattern(keep.pg)), flags="i")

    sub = aliased(Subspecialty)
    osub = aliased(OfficeSubspecialty)
    linked_sub = exists(select(osub.office_id)
                        .join(sub, sub.id == osub.subspecialty_id)
                        .where(osub.office_id == Office.id, sub.org_id == Office.org_id,
                               sub.is_active.is_(True), match(sub.name)).correlate(Office))
    return or_(match(Office.provider_name), match(Office.subspecialty), linked_sub)


def is_hidden(db, org_id: str, office_id) -> bool:
    """True when that office of `org_id` exists and is hidden as reserved
    (a by-id read answers it like a missing office)."""
    row = db.query(Office.id).filter(Office.org_id == org_id, Office.id == office_id, ~shown(org_id)).first()
    return row is not None
