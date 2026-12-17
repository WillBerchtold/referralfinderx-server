"""Shared-vocabulary suggestions.

`GET /vocabulary/suggest` answers from the generated vocabulary file only:
no table, no org, no id. The query parameters are read by hand so a bad one
answers 400 in plain words -- a declared `Query(...)` would answer 422.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import insurer_reference, snapshots, specialty_links, standard_names, touch, vocabulary
from ..auth import require_role
from ..db import get_db
from ..models import InsuranceNode, InsurerReference, Role, Specialty, Subspecialty, Tag, User
from ..normalize_office import _find_or_create_tag, _key_or_create_specialty, _key_or_create_subspecialty
from ..schemas import LibraryAddIn, LibraryAddOut, LibraryOut
from ..snapshots import ADD_STANDARD_NAMES, create_snapshot

router = APIRouter(prefix="/vocabulary", tags=["vocabulary"])

_KIND_MESSAGE = (
    "kind must be one of: specialty, subspecialty, procedure, condition, "
    "test, service, tag"
)
_Q_MESSAGE = "Type 1 to 80 characters"
_LIMIT_MESSAGE = "limit must be between 1 and 20"
_DEFAULT_LIMIT = 8


_STANDARD_KIND = "kind must be one of: " + ", ".join(standard_names.KINDS)
_VALUE_MESSAGE = "Type 1 to 200 characters"
_STATE_MESSAGE = "state must be a two-letter state code"
_ZIP_MESSAGE = "zip must be five digits"
_insurance_cache: dict = {}


def _insurance_index(db: Session) -> standard_names.InsuranceIndex | None:
    """The insurance list the database holds, as an index; built once per loaded version."""
    versions = db.query(InsurerReference.version, InsurerReference.sha256).all()
    if not versions:
        return None
    stamp = tuple(sorted(versions))
    if stamp not in _insurance_cache:
        rows = [{c: getattr(n, c) for c in ("id", "level", "name", "insurer", "line", "kind", "states")}
                for n in db.query(InsuranceNode).all()]
        version, sha = stamp[0]
        if insurer_reference.list_of(version) == "us":
            us = insurer_reference.LISTS["us"]
            others = insurer_reference.reference("us").other_names if (version, sha) == us else ()
        else:
            others = standard_names.sample_other_names()
        _insurance_cache.clear()
        _insurance_cache[stamp] = standard_names.InsuranceIndex.from_rows(rows, others)
    return _insurance_cache[stamp]


@router.get("/standard")
def standard_name(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.lite)),
):
    """The standard name for a typed value: `{outcome: standard | suggestion | none, standard, changed,
    suggestions, reason}` (app/standard_names.py). `kind` is specialty, subspecialty, tag, insurance or town;
    `state` (two letters) settles towns and insurers; `zip` and `county` settle towns. The answer comes from the
    vocabulary file, the insurance list the database holds and the geography reference only, so it is the same
    for every clinic. The add and edit screens and the spreadsheet load read the same function."""
    _ = user
    params = request.query_params
    kind = params.get("kind", "")
    if kind not in standard_names.KINDS:
        raise HTTPException(status_code=400, detail=_STANDARD_KIND)
    value = params.get("value", "") or ""
    if not 1 <= len(value.strip()) <= 200:
        raise HTTPException(status_code=400, detail=_VALUE_MESSAGE)
    state = (params.get("state", "") or "").strip().upper()
    if state and (len(state) != 2 or not state.isalpha()):
        raise HTTPException(status_code=400, detail=_STATE_MESSAGE)
    zip5 = (params.get("zip", "") or "").strip()
    if zip5 and not (len(zip5) == 5 and zip5.isdigit()):
        raise HTTPException(status_code=400, detail=_ZIP_MESSAGE)
    county = (params.get("county", "") or "").strip()[:80] or None
    index = _insurance_index(db) if kind == "insurance" else None
    return standard_names.answer(value, kind, state or None, zip5=zip5 or None, county=county,
                                 insurance=index).as_dict()


@router.get("/suggest")
def suggest_vocabulary(
    request: Request,
    user: User = Depends(require_role(Role.lite)),
):
    """Up to `limit` vocabulary entries matching `q`, for the type-ahead.

    Lite+ (every signed-in role clears it): the file holds no clinic marks --
    reserved entries stay in the file but are never offered, and clinic-specific
    marks are not in it -- so there is nothing to hide per clinic. `user` is unused
    beyond the guard: the answer is identical for two orgs by construction.
    """
    _ = user
    params = request.query_params
    kind = params.get("kind", "")
    if kind != "tag" and kind not in vocabulary.KINDS:
        raise HTTPException(status_code=400, detail=_KIND_MESSAGE)
    q = (params.get("q", "") or "").strip()
    if not 1 <= len(q) <= 80:
        raise HTTPException(status_code=400, detail=_Q_MESSAGE)
    try:
        limit = int(params.get("limit", str(_DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=_LIMIT_MESSAGE) from None
    if not 1 <= limit <= 20:
        raise HTTPException(status_code=400, detail=_LIMIT_MESSAGE)

    vocab = vocabulary.load()
    if kind == "tag":
        # One type-ahead across the tag kinds, merged by the same key as
        # `suggest`; each match keeps its own kind.
        found_pairs = vocab.suggest_tags(q, limit)
        exact = vocab.exact_token_key(q)
    else:
        found_pairs = vocab.suggest(kind, q, limit)
        exact = vocab.exact_key(kind, q)
    if exact is not None:
        target = vocab.entry(exact)
        if target is None or target.reserved:
            exact = None
    matches = []
    for found, matched in _exact_first(found_pairs, vocab, exact, limit, q):
        if found.rule == "joint":
            stands_for = []
            for key in found.stands_for:
                target = vocab.entry(key)
                if target is not None and not target.reserved:
                    stands_for.append({"key": target.key, "canonical": target.canonical})
        else:
            stands_for = []
        look_alikes = []
        for key in found.look_alikes:
            target = vocab.entry(key)
            if target is not None and not target.reserved:
                look_alikes.append(
                    {"key": target.key, "canonical": target.canonical, "kind": target.kind}
                )
        matches.append({
            "key": found.key,
            "canonical": found.canonical,
            "kind": found.kind,
            "rule": found.rule,
            "matched": matched,
            "stands_for": stands_for,
            "note": found.note,
            "look_alikes": look_alikes,
            "exact": found.key == exact,
        })
    return {"kind": kind, "q": q, "matches": matches}


def _exact_first(found_pairs, vocab, exact, limit, q):
    """`found_pairs` with the exact entry first, inside `limit`."""
    if exact is None:
        return found_pairs[:limit]
    rest = [(found, matched) for (found, matched) in found_pairs
            if found.key != exact]
    exact_pair = [(found, matched) for (found, matched) in found_pairs
                  if found.key == exact]
    if not exact_pair:
        target = vocab.entry(exact)
        if target is None:
            return rest[:limit]
        exact_pair = [(target, _matched_spelling(target, q))]
    return (exact_pair + rest)[:limit]


def _matched_spelling(target, q):
    """The spelling `suggest` would have matched for an exact entry the
    cut left out: the canonical when it holds the query, else the
    replaces spelling that does (one always does for an exact entry)."""
    norm_q = vocabulary.normalise(q)
    if norm_q in vocabulary.normalise(target.canonical):
        return target.canonical
    for spelling in target.replaces:
        if norm_q in vocabulary.normalise(spelling):
            return spelling
    return target.canonical


# --- the Standard list read and the batch add -------------------------------------------------------------------

#: The Standard list's kind order (the tab's filter order).
LIBRARY_KINDS = ("specialty", "subspecialty", "service", "condition", "procedure", "test")
_LIBRARY_KIND_MESSAGE = "kind must be one of: " + ", ".join(LIBRARY_KINDS)
#: 400 for a batch holding any key that is unknown, reserved, joint or search-only. Names no key or text.
NOT_ON_STANDARD_LIST = "not_on_standard_list"
#: 409 for a clinic the `release1` search does not apply to (`specialty_links.release1_search_applies`): the app
#: shows no tab there.
STANDARD_LIST_UNAVAILABLE = "standard_list_unavailable"
#: The Undo history action one batch add writes: `snapshots.ADD_STANDARD_NAMES` ("add_standard_names").
_ADD_CLASH = "Another change landed while these names were being added. Try again."


def _offerable(entry) -> bool:
    """On the Standard list: a known entry that is not reserved, not a joint and not search-only."""
    return (entry is not None and not entry.reserved
            and entry.rule not in ("joint", "search_only") and entry.kind in LIBRARY_KINDS)


def _refuse_held(db: Session, org_id: str) -> None:
    if not specialty_links.release1_search_applies(db, org_id):
        raise HTTPException(status_code=409, detail={"code": STANDARD_LIST_UNAVAILABLE})


def _lock_clinic_list(db: Session, org_id: str) -> None:
    """One clinic's batch adds, one at a time: two identical batches at once could both read `on_list` before
    either committed, so both would answer "added" and leave two Undo entries. The lock is
    `snapshots.lock_clinic_list`, which a restore takes too, so an Undo never interleaves an add."""
    snapshots.lock_clinic_list(db, org_id)


def _key_first_twin(db: Session, org_id: str, model, entry) -> None:
    """When no `model` row carries `entry.key` and two or more keyless rows share its name (case
    ignored) -- e.g. two switched-off rows differing only by case -- key the first one (active first, then the
    lowest id: the helpers' own order), so the helper finds it by key and the add switches it back on instead of
    answering 409 every time. The others stay as they are. The snapshot taken before holds the row's old state."""
    if db.query(model.id).filter(model.org_id == org_id, model.vocab_key == entry.key).first() is not None:
        return
    twins = db.query(model).filter(
        model.org_id == org_id, func.lower(model.name) == entry.canonical.lower(), model.vocab_key.is_(None),
    ).order_by(model.is_active.desc(), model.id).all()
    if len(twins) >= 2:
        twins[0].vocab_key = entry.key
        db.flush()


def _on_list_test(db: Session, org_id: str):
    """A predicate: whether the clinic's own list already holds `entry` -- an ACTIVE row or tag carrying its
    key, or an active row of the same name and kind (an inactive one is not on the list; adding it
    switches it back on). Three org-bound statements, read once per request."""
    keys: set[str] = set()
    names: set[tuple[str, str]] = set()
    for kind, model, type_col in (("specialty", Specialty, None), ("subspecialty", Subspecialty, None),
                                  (None, Tag, Tag.tag_type)):
        cols = [model.vocab_key, model.name] + ([type_col] if type_col is not None else [])
        for row in db.query(*cols).filter(model.org_id == org_id, model.is_active.is_(True)).all():
            if row[0] is not None:
                keys.add(row[0])
            names.add((row[2] if type_col is not None else kind, vocabulary.normalise(row[1])))

    def on_list(entry) -> bool:
        return entry.key in keys or (entry.kind, vocabulary.normalise(entry.canonical)) in names

    return on_list


def _reserved_spellings(vocab) -> frozenset:
    """Every reserved entry's standard spelling and replaced spellings, normalized (never shown)."""
    out = set()
    for e in vocab.entries:
        if e.reserved:
            out.add(vocabulary.normalise(e.canonical))
            out.update(vocabulary.normalise(s) for s in e.replaces)
    return frozenset(out)


#: The kinds a requested name is matched on, by the picker field it was typed in -- the
#: specialties field (`/vocabulary/suggest?kind=specialty`) or the tags field (`kind=tag`, the tag kinds).
REQUEST_LIST_KINDS = {"specialty": ("specialty",), "subspecialty": vocabulary.TOKEN_KINDS}


def standard_name_for(vocab, list_name: str, text: str):
    """The offerable entry `text` names whole -- its standard name, abbreviation, another
    spelling or a bracketed short form (the type-ahead's whole-form tier, `Vocabulary._exact_tiers` tier 0) -- on
    the kinds `list_name` covers, or None. Never a reserved, joint or search-only entry, and a spelling any reserved
    entry carries matches nothing (a typed reserved name is just a request). The first kind in order wins."""
    norm = vocabulary.normalise(text)
    if not norm or norm in _reserved_spellings(vocab):
        return None
    for kind in REQUEST_LIST_KINDS[list_name]:
        for key, tier in vocab._exact_tiers(kind, norm).items():
            entry = vocab.entry(key)
            if tier == 0 and _offerable(entry):
                return entry
    return None


def _also(vocab, entry, reserved: frozenset) -> list[str]:
    """The entry's other standard spellings -- its `replaces`, then the names its `stands_for` keys
    carry -- deduped (case and spacing ignored), never its own name and never reserved text. Standard data
    only: nothing a clinic typed. `reserved` is `_reserved_spellings(vocab)`, built once per read."""
    seen = {vocabulary.normalise(entry.canonical)}
    out: list[str] = []
    named = [vocab.entry(k) for k in entry.stands_for]
    for spelling in list(entry.replaces) + [e.canonical for e in named if e is not None and not e.reserved]:
        norm = vocabulary.normalise(spelling)
        if norm in seen or norm in reserved:
            continue
        seen.add(norm)
        out.append(spelling)
    return out


@router.get("/library", response_model=LibraryOut)
def list_library(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """Every offerable standard name (Advanced and up), marked `on_list` for this clinic. `kind` narrows it to
    one kind. Never a reserved, joint or search-only entry. Sorted by kind, then sort order, then name."""
    params = request.query_params
    kinds = params.getlist("kind")
    if len(kinds) > 1 or (kinds and kinds[0] not in LIBRARY_KINDS):
        raise HTTPException(status_code=400, detail=_LIBRARY_KIND_MESSAGE)
    kind = kinds[0] if kinds else None
    _refuse_held(db, user.org_id)
    vocab = vocabulary.load()
    sort_orders = getattr(vocab, "_sort", {})
    order = {k: i for i, k in enumerate(LIBRARY_KINDS)}
    entries = sorted(
        (e for e in vocab.entries if _offerable(e) and (kind is None or e.kind == kind)),
        key=lambda e: (order[e.kind], sort_orders.get(e.key, 0), e.canonical.lower(), e.key))
    on_list = _on_list_test(db, user.org_id)
    reserved = _reserved_spellings(vocab)
    return {"entries": [
        {"key": e.key, "name": e.canonical, "kind": e.kind, "abbreviation": e.abbreviation or "",
         "also": _also(vocab, e, reserved), "on_list": on_list(e)}
        for e in entries
    ]}


@router.post("/library/add", response_model=LibraryAddOut)
def add_from_library(
    body: LibraryAddIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """Add up to 50 standard names to the clinic's own list at once (Advanced and up), all or nothing.

    Any key that is unknown, reserved, joint or search-only refuses the whole batch (400, a code only).
    Keys already on the list are skipped. Otherwise ONE Undo history entry, then each name through the office
    save's own helpers: a specialty makes its keyed Specialty row; a subspecialty its keyed row and tag;
    a service, condition, procedure or test its own kind of tag only, never a Subspecialty row."""
    touch.refuse_core_write(db, user.org_id)
    _refuse_held(db, user.org_id)
    vocab = vocabulary.load()
    entries = [vocab.entry(key) for key in body.keys]
    if not all(_offerable(e) for e in entries):
        raise HTTPException(status_code=400, detail={"code": NOT_ON_STANDARD_LIST})
    _lock_clinic_list(db, user.org_id)
    on_list = _on_list_test(db, user.org_id)
    to_add = [e for e in entries if not on_list(e)]
    already = [e.canonical for e in entries if on_list(e)]
    if not to_add:
        return {"added": [], "already": already, "change_id": None}
    names = [e.canonical for e in to_add]
    org_id = user.org_id
    try:
        snap = create_snapshot(db, org_id, ADD_STANDARD_NAMES, ", ".join(names), user.id)
        change_id = snap.id
        for entry in to_add:
            if entry.kind in ("specialty", "subspecialty"):
                _key_first_twin(db, org_id, Specialty if entry.kind == "specialty" else Subspecialty, entry)
            if entry.kind == "specialty":
                made = _key_or_create_specialty(db, org_id, entry.key, entry.canonical)
            elif entry.kind == "subspecialty":
                sub_row = _key_or_create_subspecialty(db, org_id, entry)
                made = sub_row and _find_or_create_tag(db, org_id, entry, sub_row.id)
            else:
                made = _find_or_create_tag(db, org_id, entry, None)
            if made is not None:
                # A name whose row (or tag) was switched off is switched back on; the snapshot taken
                # above holds its old `is_active`, so Undo switches it off again.
                made.is_active = True
                if entry.kind == "subspecialty":
                    sub_row.is_active = True
            if made is None:
                # Unreachable: two keyless same-name rows are keyed first (`_key_first_twin`); kept
                # so a helper's "merge first" answer can never half-write a batch.
                raise HTTPException(status_code=409, detail=_ADD_CLASH)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"added": names, "already": already, "change_id": change_id}
