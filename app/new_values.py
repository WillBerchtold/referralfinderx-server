"""Which values in a pending request the directory doesn't have yet.

Specialty and subspecialty are free text on Office, not catalog tables -- the
vocabulary is whatever the office rows happen to contain. So approving a request
is the act that mints a new specialty, and there is nothing to "insert" first.
That makes review the only place a typo can be caught before it becomes a
permanent option in everyone's filter list.

Locations: a town is known when the geography reference
(app/geo_reference.py) names it (a town, its display or label, or one of its other names or
cards) or the clinic already has a town row of that name. Nothing is created
at approval from text any more: a typed town (`town: 'town:<geoid>'`) files the
office through app/geo_write.py, and text alone stays the office's own text
until a typed town files it. A region is known when it is one of the clinic's
areas or a county of the reference.

Computed per read rather than stored on the request. The set of known values
moves while a request sits in the queue -- another approval may have introduced
the same value in the meantime -- and a stored flag would go stale.
"""
import difflib
from functools import lru_cache
from typing import Any

from sqlalchemy.orm import Session

from . import geo_reference
from .age_filter import AGE_PAYLOAD_KEYS
from .models import InsurancePlan, Office, Region, Town

# Below this, suggestions are noise. Deliberately lower than the 0.86 the
# quality report uses: a steward is reading these and deciding, so an extra
# candidate costs a glance and a missed one costs a duplicate value.
SUGGEST_CUTOFF = 0.72
MAX_SUGGESTIONS = 3

# `_suggest` runs `SequenceMatcher` against every name in the org's
# vocabulary, so its cost is (probe length) x (vocabulary size) -- and a
# pending value can be far longer than any real town, specialty or plan
# name (a synthetic town near MAX_PAYLOAD_CHARS, about 90k characters,
# took 14s against 300 synthetic towns, and every GET /change-requests or
# /change-requests/mine that lists the request pays it on every read). A
# real name this long would never usefully match anything in the pool
# anyway, so a value past this length skips suggestion entirely rather than
# being truncated and scored -- there is nothing to suggest for
# typo-correction on a value nobody typed as a name.
MAX_SUGGEST_VALUE_LEN = 200


def _suggest(value: str, pool: set[str]) -> list[dict]:
    probe = value.strip().lower()
    if len(probe) > MAX_SUGGEST_VALUE_LEN:
        return []
    scored: list[dict[str, Any]] = []
    for candidate in pool:
        ratio = difflib.SequenceMatcher(None, probe, candidate.lower()).ratio()
        if ratio >= SUGGEST_CUTOFF and candidate.lower() != probe:
            scored.append({"value": candidate, "similarity": round(ratio, 3)})
    scored.sort(key=lambda s: -s["similarity"])
    return scored[:MAX_SUGGESTIONS]


def _known(db: Session, org_id: str) -> dict[str, set[str]]:
    specialties = {
        v for (v,) in db.query(Office.specialty).filter(Office.org_id == org_id, Office.specialty != "").distinct()
    }
    # A known value from a live office link name is not "new". Widen only: one
    # query.
    from . import specialty_links

    if specialty_links.release1_search_applies(db, org_id):
        from .models import OfficeSpecialty, Specialty

        specialties.update(
            name for (name,) in db.query(Specialty.name)
            .join(OfficeSpecialty, (OfficeSpecialty.specialty_id == Specialty.id)
                  & (OfficeSpecialty.org_id == Specialty.org_id))
            .filter(OfficeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    OfficeSpecialty.ended_at.is_(None))
            .distinct().all()
        )
    # subspecialty is a comma-joined string per office, so the vocabulary is the
    # union of its parts rather than the column's distinct values.
    subs: set[str] = set()
    for (v,) in db.query(Office.subspecialty).filter(Office.org_id == org_id, Office.subspecialty != "").distinct():
        subs.update(part.strip() for part in (v or "").split(",") if part.strip())

    # The clinic's own towns and areas (the suggestion pool); the reference's names are checked
    # beside them in `new_values_in` (too many to score one by one).
    towns = {t for (t,) in db.query(Town.name).filter(Town.org_id == org_id)}
    regions = {r for (r,) in db.query(Region.name).filter(Region.org_id == org_id)}
    plans = {p for (p,) in db.query(InsurancePlan.name).filter(
        InsurancePlan.org_id == org_id, InsurancePlan.hidden.is_(False))}
    return {"specialty": specialties, "subspecialty": subs, "location": towns, "region": regions, "insurance": plans}


@lru_cache(maxsize=1)
def _reference_names() -> dict[str, frozenset[str]]:
    """Case-folded names the reference holds: towns (name, display, label), their other names (name, card), and
    counties ("Kent County", "Kent", "Kent County (RI)")."""
    ref = geo_reference.reference()
    towns: set[str] = set()
    for t in ref.towns.values():
        towns.update(v.casefold() for v in (t["name"], t["display"], t["label"]) if v)
    for p in ref.places.values():
        towns.update(v.casefold() for v in (p["name"], p["card"]) if v)
    regions: set[str] = set()
    for c in ref.counties.values():
        name = c["name"].casefold()
        regions.update({name, f"{name} ({c['state'].casefold()})"})
        for tail in (" county", " planning region"):
            if name.endswith(tail):
                regions.add(name[: -len(tail)])
    return {"location": frozenset(towns), "region": frozenset(regions)}


def page_known(db: Session, org_id: str) -> dict[str, set[str]]:
    """The organization's known values for a whole listing: what `new_values_in`
    reads per request, read once, so a queue of thousands is not a thousand reads of the same sets."""
    return _known(db, org_id)


def _site_pairs(payload: dict) -> list[tuple[str, str, str]]:
    """(field, kind, value) for each town/region in an add_offices payload.

    An add_offices request carries its towns in a list instead of in
    `location`/`region`, so anything reading only those two keys sees a request
    that introduces no locations at all -- which would walk every new town in a
    multi-site submission straight past the review that exists to catch typos.

    The field names are addressable ("locations.0.location") so a steward can
    remap one site without touching the others.
    """
    from .routers.change_requests import normalized_sites
    out = []
    for i, site in enumerate(normalized_sites(payload)):
        out.append((f"locations.{i}.location", "location", site["location"]))
        if site["region"]:
            out.append((f"locations.{i}.region", "region", site["region"]))
    return out


def _payload_values(payload: dict) -> list[tuple[str, str]]:
    """(kind, value) pairs a payload would introduce, before checking novelty."""
    from .routers.change_requests import RESERVED_PAYLOAD_KEYS
    pairs = [
        ("specialty", payload.get("specialty", "")),
        ("location", payload.get("location", "")),
        ("region", payload.get("region", "")),
    ]
    subspecialty = payload.get("subspecialty")
    if isinstance(subspecialty, str):
        pairs += [("subspecialty", part) for part in subspecialty.split(",")]
    # Each name in the `specialties` list reads as a
    # `specialty` value -- the list itself is never an insurance plan (it is
    # in RESERVED_PAYLOAD_KEYS, so the plan loop below skips it).
    specialties = payload.get("specialties")
    if isinstance(specialties, list):
        pairs += [("specialty", name) for name in specialties if isinstance(name, str)]
    pairs += [(kind, value) for _field, kind, value in _site_pairs(payload)]
    # The age keys are skipped by name as well as through RESERVED_PAYLOAD_KEYS:
    # ages are never vocabulary, so a request carrying them proposes no new
    # value.
    pairs += [("insurance", k) for k in payload
              if k not in RESERVED_PAYLOAD_KEYS and k not in AGE_PAYLOAD_KEYS]
    # The door refuses a non-null, non-string STATIC_FIELDS value at submit
    # and at remap, but a row written earlier (or by a script) can still hold
    # one. `isinstance(v, str)` before `.strip()` is the difference between
    # that showing up here as "nothing new to review" and crashing every
    # listing that reads a pending request's new-value index.
    return [(kind, v.strip()) for kind, v in pairs if isinstance(v, str) and v.strip()]


def pending_value_index(db: Session, org_id: str) -> dict[tuple[str, str], set[str]]:
    """(kind, lowered value) -> ids of the pending requests proposing it.

    Built once per listing rather than per row: doing it inside the per-request
    computation would be a query per request in the queue.
    """
    from .models import ChangeRequest
    index: dict[tuple[str, str], set[str]] = {}
    rows = db.query(ChangeRequest.id, ChangeRequest.payload).filter(
        ChangeRequest.org_id == org_id,
        ChangeRequest.status == "Pending",
        # Closure requests carry metadata rather than office values; their keys
        # are not candidate vocabulary and must not enter this index.
        ChangeRequest.change_type.notin_(("close_office", "reopen_office")),
    ).all()
    for cr_id, payload in rows:
        for kind, value in _payload_values(payload or {}):
            index.setdefault((kind, value.lower()), set()).add(cr_id)
    return index


def new_values_in(
    db: Session,
    org_id: str,
    payload: dict,
    *,
    pending_index: dict[tuple[str, str], set[str]] | None = None,
    exclude_request_id: str | None = None,
    known: dict[str, set[str]] | None = None,
) -> list[dict]:
    # A listing passes the organization's known values, read once for the whole page
    # (`page_known`); one request on its own reads them here.
    if known is None:
        known = _known(db, org_id)
    out: list[dict] = []

    def add(field: str, value: str, kind: str) -> None:
        # A stored non-string business value -- from a row written before the
        # door's type check -- is skipped, not crashed on: `.strip()` on a
        # non-string (an int `location`, say) would raise AttributeError. The door
        # refuses that at submit and remap; this is the defense in depth for
        # whatever is already on disk.
        if not isinstance(value, str):
            return
        v = value.strip()
        if not v:
            return
        pool = known[kind]
        if any(v.lower() == existing.lower() for existing in pool):
            return
        if kind in ("location", "region") and v.casefold() in _reference_names()[kind]:
            return
        # How many *other* pending requests would introduce this same value.
        # Without it a steward approving one of a pair has no idea the second
        # exists, and the two can be resolved inconsistently -- one remapped,
        # one not -- which is how near-duplicate values get created by the very
        # process meant to prevent them.
        others = set()
        if pending_index is not None:
            others = set(pending_index.get((kind, v.lower()), set()))
            others.discard(exclude_request_id)
        out.append({
            "field": field, "value": v, "kind": kind,
            "suggestions": _suggest(v, pool),
            "also_pending": len(others),
        })

    add("specialty", payload.get("specialty", ""), "specialty")
    _specialties = payload.get("specialties")
    if isinstance(_specialties, list):
        for name in _specialties:
            add("specialties", name, "specialty")
    _subspecialty = payload.get("subspecialty")
    if isinstance(_subspecialty, str):
        for part in _subspecialty.split(","):
            add("subspecialty", part, "subspecialty")
    add("location", payload.get("location", ""), "location")
    add("region", payload.get("region", ""), "region")
    # A multi-site request keeps its towns in a list instead; each is reported
    # under its own field so it can be remapped individually.
    for field, kind, value in _site_pairs(payload):
        add(field, value, kind)

    # Any payload key that isn't a static office field is an insurance plan
    # name. An unknown one would 400 at approval, so surface it here instead.
    from .routers.change_requests import RESERVED_PAYLOAD_KEYS
    for key in payload:
        if key not in RESERVED_PAYLOAD_KEYS and key not in AGE_PAYLOAD_KEYS:
            add(key, key, "insurance")

    return out


def ensure_location_mapping(db: Session, org_id: str, payload: dict) -> None:
    """Writes nothing and answers None. A town is no longer made
    reachable by a town-to-region row: the search finds an office by its town
    (towns.geoid) or, until a typed town files it, by its own text. Kept so
    an older caller does not break; approval files offices through
    app/geo_write.py instead."""
    return None
