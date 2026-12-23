"""The location filter and its option counts (one function builds both).

A `locations` value is a typed id (app/geo_ids.py) or LEGACY text. Typed ids match through one relation, the
(office, key) pairs `_key_selects` spells out, one SELECT per rule:

    town:<geoid>         the office's town row carries that geoid -- so an office known by a village of the town
                         ("Jamaica Plain (Boston)", whose town row is Boston) is found by the town
                         Also an office with NO town row whose location text, case-folded, is the town's name or
                         its reference label, and whose state (its place's) is blank or the town's state; and an
                         office whose town row has NO geoid (not placed yet) when its location text or its town
                         row's name, case-folded, is the town's name or label and the town row's state is blank or
                         the town's state
    place:<geoid>:<key>  the office's place_alias_id
    county:<fips>        the office's town row lies in that county (geo_towns.county_id)
    area:<region id>     the office's town row is one of the area's region_towns
    own:<town row id>    the office's town row is that row: a town the clinic keeps as typed (no geoid), so it has
                         an option, a count and a link of its own like any other town. Only a row no Census town of
                         its state names (`own_town`); a row a Census town names is found under that town instead

The filter (`location_clause`) is "the office has a pair whose key is one of the picked ids"; the counts
(`option_counts`) are the distinct offices per key over the same pairs, restricted to the offices the page's other
filters keep. So a count is, by construction, the list its option opens. LEGACY text is answered by
`directory_search.location_predicate` unchanged (open tabs, pasted links, browser Recents).
A mixed list is OR-ed. Nothing else in the query changes: closed offices, reserved categories and ledgered rows are
whatever the caller's query already does.

`place_options` is GET /catalog/places' option list. Reads only; never logs a value.
"""
from __future__ import annotations

from functools import cache

from sqlalchemy import String, and_, cast, distinct, exists, func, literal, or_, select, union_all
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import Subquery

from . import geo_reference
from .geo_ids import parse_location_value
from .models import Facility, GeoCounty, GeoPlace, GeoTown, Office, Region, RegionTown, Town

# One fixed sentence: the value itself is never echoed (it may be clinic text).
BAD_LOCATION = "A town, county or area in this search could not be read. Reload the page and pick it again."
MAX_LOCATIONS = 100
MAX_LEGACY = 50
MAX_LEGACY_LENGTH = 200
BAD_LEGACY = "Too many old town names, or one too long, to look up at once."

KIND_ORDER = ("town", "place", "county", "area")
# Typed-id kinds the filter reads: an own town is listed as a town (KIND_ORDER) but keyed `own:`.
ID_KINDS = KIND_ORDER + ("own",)


def parse_locations(values) -> tuple[dict, list[str]]:
    """({'town': set, 'county': set, 'place': set, 'area': set}, legacy texts in order). ValueError on a malformed
    typed id or too many values (the message names no value)."""
    values = list(values or [])
    if len(values) > MAX_LOCATIONS:
        raise ValueError("too many locations")
    typed: dict = {k: set() for k in ID_KINDS}
    legacy: list = []
    for value in values:
        kind, parsed = parse_location_value(value)
        if kind == "legacy":
            legacy.append(parsed)
        else:
            typed[kind].add(parsed)
    return typed, legacy


def own_town(t):
    """The SQL test for a town row that is the clinic's own: no geoid, and no Census town of its state (any state,
    when the row's state is blank) carries its name or label. A row whose name a Census town carries is a town not
    placed yet, found under that town (the `town:` rule above), never a second option of its own."""
    t_state = func.upper(func.trim(func.coalesce(t.state, "")))
    named = []
    # One indexed lookup per spelling (ix_geo_towns_lower_name, ix_geo_towns_lower_label): the equality alone, so
    # the database finds the few Census towns of that name before it compares their state.
    for column in ("name", "label"):
        g = aliased(GeoTown, name=f"geo_named_{column}")
        named.append(exists().where(func.lower(getattr(g, column)) == func.lower(t.name),
                                    or_(t_state == "", g.state == t_state)))
    return and_(t.geoid.is_(None), ~named[0], ~named[1])


def is_own_town(db: Session, row) -> bool:
    """`own_town` for one loaded row, read once per session and row."""
    if row is None or row.geoid:
        return False
    seen = db.info.setdefault("rfx_own_towns", {})
    if row.id not in seen:
        seen[row.id] = db.execute(select(Town.id).where(Town.id == row.id, own_town(Town))).first() is not None
    return seen[row.id]


def _key_selects(org_id: str, typed: dict | None = None, scope=None) -> list:
    """SELECT (office_id, key) per rule. `typed` narrows each rule to the picked ids (None = every key, for
    counting); `scope` (a SELECT of office ids) narrows the offices."""
    o = aliased(Office, name="geo_o")
    t = aliased(Town, name="geo_t")
    g = aliased(GeoTown, name="geo_g")
    where = [o.org_id == org_id]
    if scope is not None:
        where.append(o.id.in_(scope))

    def wanted(kind):
        return typed is None or bool(typed.get(kind))

    def picked(kind):
        return sorted(typed[kind]) if typed is not None else None

    out = []
    if wanted("town"):
        s = (select(o.id.label("office_id"), (literal("town:") + t.geoid).label("key"))
             .select_from(o).join(t, and_(t.org_id == org_id, t.id == o.town_id))
             .where(*where, t.geoid.isnot(None)))
        if typed is not None:
            s = s.where(t.geoid.in_(picked("town")))
        out.append(s)
        # An office with no town row, by its text. Two SELECTs (name, label) so each is a plain equality join.
        f = aliased(Facility, name="geo_f")
        state = func.upper(func.trim(func.coalesce(f.state, "")))
        state_ok = or_(state == "", state == g.state)
        for column in (g.name, g.label):
            s = (select(o.id.label("office_id"), (literal("town:") + g.geoid).label("key"))
                 .select_from(o)
                 .outerjoin(f, and_(f.org_id == o.org_id, f.id == o.facility_id))
                 .join(g, func.lower(o.location) == func.lower(column))
                 .where(*where, o.town_id.is_(None), state_ok))
            if typed is not None:
                s = s.where(g.geoid.in_(picked("town")))
            out.append(s)
        # An office whose town row has no geoid (not placed yet), by its own text or its town row's name, when the
        # town row's state is blank or the town's.
        t_state = func.upper(func.trim(func.coalesce(t.state, "")))
        for column in (g.name, g.label):
            for text_col in (o.location, t.name):
                s = (select(o.id.label("office_id"), (literal("town:") + g.geoid).label("key"))
                     .select_from(o)
                     .join(t, and_(t.org_id == org_id, t.id == o.town_id))
                     .join(g, func.lower(text_col) == func.lower(column))
                     .where(*where, t.geoid.is_(None), or_(t_state == "", t_state == g.state)))
                if typed is not None:
                    s = s.where(g.geoid.in_(picked("town")))
                out.append(s)
    if wanted("own"):
        s = (select(o.id.label("office_id"), (literal("own:") + cast(t.id, String)).label("key"))
             .select_from(o).join(t, and_(t.org_id == org_id, t.id == o.town_id))
             .where(*where, own_town(t)))
        if typed is not None:
            s = s.where(t.id.in_(picked("own")))
        out.append(s)
    if wanted("place"):
        s = (select(o.id.label("office_id"), (literal("place:") + o.place_alias_id).label("key"))
             .where(*where, o.place_alias_id.isnot(None)))
        if typed is not None:
            s = s.where(o.place_alias_id.in_(picked("place")))
        out.append(s)
    if wanted("county"):
        s = (select(o.id.label("office_id"), (literal("county:") + g.county_id).label("key"))
             .select_from(o).join(t, and_(t.org_id == org_id, t.id == o.town_id))
             .join(g, g.geoid == t.geoid)
             .where(*where))
        if typed is not None:
            s = s.where(g.county_id.in_(picked("county")))
        out.append(s)
    if wanted("area"):
        rt = aliased(RegionTown, name="geo_rt")
        s = (select(o.id.label("office_id"), (literal("area:") + cast(rt.region_id, String)).label("key"))
             .select_from(o).join(rt, and_(rt.org_id == org_id, rt.town_id == o.town_id))
             .where(*where))
        if typed is not None:
            s = s.where(rt.region_id.in_(picked("area")))
        out.append(s)
    return out


def typed_clause(org_id: str, typed: dict):
    """Office.id has a (office, key) pair among the picked typed ids."""
    keys = union_all(*_key_selects(org_id, typed=typed)).subquery("geo_keys")
    return Office.id.in_(select(keys.c.office_id))


def location_clause(org_id: str, locations):
    """The WHERE for a `locations` list: typed ids through the key relation, legacy text through today's
    predicate, OR-ed. ValueError on a malformed typed id (the router answers 400 with BAD_LOCATION)."""
    typed, legacy = parse_locations(locations)
    parts = []
    if legacy:
        from . import directory_search
        parts.append(directory_search.location_predicate(org_id, legacy))
    if any(typed.values()):
        parts.append(typed_clause(org_id, typed))
    return or_(*parts)


def _as_select(base_ids):
    if isinstance(base_ids, Subquery):
        return select(*base_ids.c)
    return base_ids


def option_counts(db: Session, org_id: str, base_ids) -> dict[str, int]:
    """{typed id: distinct offices of `base_ids` it finds} for every key any office of the org has."""
    keys = union_all(*_key_selects(org_id, scope=_as_select(base_ids))).subquery("geo_keys")
    rows = db.execute(select(keys.c.key, func.count(distinct(keys.c.office_id))).group_by(keys.c.key)).all()
    return {key: int(n) for key, n in rows}


def place_cards(db: Session, place_ids) -> dict[str, str]:
    """{geo_places.id: card} ("Jamaica Plain (Boston)") for the ids given."""
    ids = sorted({p for p in place_ids if p})
    if not ids:
        return {}
    return dict(db.execute(select(GeoPlace.id, GeoPlace.card).where(GeoPlace.id.in_(ids))).all())


def _with_state_tails(options: list[dict]) -> None:
    """Append ', <ST>' to a label that repeats across states within its kind (Bristol RI / Bristol CT)."""
    states_by_label: dict[tuple, set] = {}
    for opt in options:
        if opt["state"]:
            states_by_label.setdefault((opt["kind"], opt["label"].casefold()), set()).add(opt["state"])
    for opt in options:
        if opt["state"] and len(states_by_label.get((opt["kind"], opt["label"].casefold()), ())) > 1:
            opt["label"] = f"{opt['label']}, {opt['state']}"


# The reference places a person picks on a form: another name of part of a town (a village, a postal name, a
# neighborhood), listed once per town by its card. Spellings, type words and short forms name the town itself
# (their card is the town's, or another place's), and zip-scoped names hold only for some of a town's zips.
REFERENCE_PLACE_KINDS = ("village", "postal", "neighbourhood")


@cache
def _reference_state_options(state: str) -> tuple:
    """GET /catalog/places?scope=reference's rows for one state, from the vendored reference (built once per state
    per process; a new reference ships with a new release). Town label = the reference label, place label = its
    card, county label = its name (so a form shows a town's county from its county_id); no counts here."""
    ref = geo_reference.reference()
    rows = []
    for t in ref.towns.values():
        if t["state"] == state:
            rows.append({"id": f"town:{t['geoid']}", "kind": "town", "label": t["label"], "state": state,
                         "county_id": t["county_id"], "parent": None, "geoid": t["geoid"]})
    for c in ref.counties.values():
        if c["state"] == state:
            rows.append({"id": f"county:{c['id']}", "kind": "county", "label": c["name"], "state": state,
                         "county_id": None, "parent": None, "geoid": None})
    seen = set()
    for p in sorted(ref.places.values(), key=lambda r: r["id"]):
        if p["state"] != state or p["scope"] != "name" or p["kind"] not in REFERENCE_PLACE_KINDS:
            continue
        if (p["geoid"], p["card"].casefold()) in seen:
            continue
        seen.add((p["geoid"], p["card"].casefold()))
        rows.append({"id": f"place:{p['id']}", "kind": "place", "label": p["card"], "state": state,
                     "county_id": None, "parent": f"town:{p['geoid']}", "geoid": None})
    return tuple(rows)


def clinic_states(db: Session, org_id: str) -> list[str]:
    """The states the org has towns or offices' places in (towns.state, facilities.state), on the reference."""
    states = {(st or "").strip().upper() for (st,) in db.execute(
        select(Town.state).where(Town.org_id == org_id).union(
            select(Facility.state).where(Facility.org_id == org_id))).all()}
    known = {t["state"] for t in geo_reference.reference().towns.values()}
    return sorted(states & known)


def reference_options(db: Session, org_id: str) -> list[dict]:
    """GET /catalog/places?scope=reference (the forms' town list): every official town of the org's states and
    the places a person picks there, and those states' counties, in place_options' shape; `count` is the org's
    own (0 where it has no office), `town_id` the org's own towns.id when it has that town. Places an office of
    the org already carries are listed too, whatever their kind. No areas."""
    states = clinic_states(db, org_id)
    own = db.execute(select(Town.id, Town.name, Town.state)
                     .where(Town.org_id == org_id, own_town(Town), Town.is_active.is_(True))).all()
    if not states and not own:
        return []
    from . import filter_counts
    base = filter_counts.matching_offices(db, org_id, filter_counts.empty_query(), Office.id).subquery()
    counts = option_counts(db, org_id, select(base.c.id))
    town_ids = dict(db.execute(select(Town.geoid, Town.id).where(Town.org_id == org_id, Town.geoid.isnot(None))).all())
    options = []
    for state in states:
        for row in _reference_state_options(state):
            opt = {k: v for k, v in row.items() if k != "geoid"}
            opt["town_id"] = town_ids.get(row["geoid"]) if row["geoid"] else None
            opt["count"] = counts.get(opt["id"], 0)
            options.append(opt)
    # The clinic's own towns (kept as typed): a form can pick them like any other town.
    for town_id, name, state in own:
        options.append({"id": f"own:{town_id}", "kind": "town", "label": name, "state": state or None,
                        "county_id": None, "parent": None, "town_id": town_id,
                        "count": counts.get(f"own:{town_id}", 0)})
    listed = {o["id"] for o in options}
    carried = (select(Office.place_alias_id)
               .where(Office.org_id == org_id, Office.place_alias_id.isnot(None)).distinct().scalar_subquery())
    for pid, card, state, geoid in db.execute(
            select(GeoPlace.id, GeoPlace.card, GeoPlace.state, GeoPlace.geoid).where(GeoPlace.id.in_(carried))):
        if f"place:{pid}" not in listed:
            options.append({"id": f"place:{pid}", "kind": "place", "label": card, "state": state,
                            "county_id": None, "parent": f"town:{geoid}", "town_id": None,
                            "count": counts.get(f"place:{pid}", 0)})
    _with_state_tails(options)
    options.sort(key=lambda o: (KIND_ORDER.index(o["kind"]), o["label"].casefold(), o["id"]))
    return options


def place_options(db: Session, org_id: str) -> list[dict]:
    """GET /catalog/places' options: every town the filter finds an office of the empty search in, the counties it
    finds one in, the places some office of the org carries, and the org's areas (active regions holding towns).
    Each `count` is `option_counts` over the empty search (open offices, the directory's own rules)."""
    from . import filter_counts
    base = filter_counts.matching_offices(db, org_id, filter_counts.empty_query(), Office.id).subquery()
    counts = option_counts(db, org_id, select(base.c.id))

    def option(id_, kind, label, state, county_id=None, parent=None, town_id=None):
        return {"id": id_, "kind": kind, "label": label, "state": state or None,
                "county_id": county_id, "parent": parent, "town_id": town_id, "count": counts.get(id_, 0)}

    def found(kind):
        return sorted(key.partition(":")[2] for key in counts if key.startswith(f"{kind}:"))

    options = []
    # A town option carries the org's own towns.id (one row per geoid, uq (org_id, geoid)) so the app can log the
    # picked town for GET /analytics/demand; None when its offices' town rows have no geoid.
    town_ids = dict(db.execute(select(Town.geoid, Town.id).where(Town.org_id == org_id, Town.geoid.isnot(None))).all())
    for geoid, label, state, county_id in db.execute(
            select(GeoTown.geoid, GeoTown.label, GeoTown.state, GeoTown.county_id)
            .where(GeoTown.geoid.in_(found("town")))):
        options.append(option(f"town:{geoid}", "town", label, state, county_id=county_id, town_id=town_ids.get(geoid)))
    for fips, name, state in db.execute(
            select(GeoCounty.id, GeoCounty.name, GeoCounty.state).where(GeoCounty.id.in_(found("county")))):
        options.append(option(f"county:{fips}", "county", name, state))
    # The clinic's own towns (kept as typed, no Census town): listed as towns, keyed by their row.
    for town_id, name, state in db.execute(
            select(Town.id, Town.name, Town.state).where(Town.org_id == org_id, own_town(Town))).all():
        if counts.get(f"own:{town_id}", 0) > 0:
            options.append(option(f"own:{town_id}", "town", name, state, town_id=town_id))
    carried = (select(Office.place_alias_id)
               .where(Office.org_id == org_id, Office.place_alias_id.isnot(None)).distinct().scalar_subquery())
    for pid, card, state, geoid in db.execute(
            select(GeoPlace.id, GeoPlace.card, GeoPlace.state, GeoPlace.geoid).where(GeoPlace.id.in_(carried))):
        options.append(option(f"place:{pid}", "place", card, state, parent=f"town:{geoid}"))
    holds_towns = select(RegionTown.region_id).where(RegionTown.org_id == org_id).distinct().scalar_subquery()
    for region_id, name in db.execute(
            select(Region.id, Region.name)
            .where(Region.org_id == org_id, Region.is_active.is_(True), Region.id.in_(holds_towns))):
        options.append(option(f"area:{region_id}", "area", name, None))
    _with_state_tails(options)
    options.sort(key=lambda o: (KIND_ORDER.index(o["kind"]), o["label"].casefold(), o["id"]))
    return options
