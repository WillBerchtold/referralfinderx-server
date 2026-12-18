"""The pre-batching `/directory/search` page builder, copied verbatim from
app/directory_search.py as it was before batching, so
the golden test can prove the batched builder returns the same JSON in the
same order. Test-only reference: never imported by the app. Helpers the old
code called (and the new code still calls, unchanged) are read through the
module as `ds.<name>`.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app import directory_search as ds
from app.models import DirectoryGroup, Facility, GroupAlias, Office


def build_search_tree(db: Session, org_id: str, f, limit: int, offset: int):
    """`GET /directory/search`'s tree: (entries, total_entries,
    total_site_count). Raises TooManyOfficesError above the first-pass cap."""
    matched = ds._matched_offices(db, org_id, f)
    total_site_count = len(matched)
    matched_ids = {m["id"] for m in matched}

    groups: dict = {}
    standalone: list = []
    for m in matched:
        if m["group_id"] is not None:
            g = groups.setdefault(m["group_id"], {"tier": None, "office_ids": set()})
            g["office_ids"].add(m["id"])
            if m["tier"] is not None:
                g["tier"] = m["tier"] if g["tier"] is None else min(g["tier"], m["tier"])
        else:
            standalone.append(m)

    layer_rows_by_group: dict = {}
    passing: dict = {}
    if f.specialty:
        live_rows, passing = ds._live_layer_rows(db, org_id, f, ds.layer_matches(db, org_id, f.specialty))
        for lr in live_rows:
            gid = lr.id if lr.layer == "group" else lr.group_id
            if gid is None:
                continue
            g = groups.setdefault(gid, {"tier": None, "office_ids": set()})
            g["tier"] = 3 if g["tier"] is None else min(g["tier"], 3)
            layer_rows_by_group.setdefault(gid, []).append(lr)

    group_ids = list(groups.keys())
    group_names = {}
    if group_ids:
        for gid, name in db.query(DirectoryGroup.id, DirectoryGroup.name).filter(
            DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(group_ids)
        ).all():
            group_names[gid] = name

    entry_keys = []
    for gid in group_ids:
        tier = groups[gid]["tier"] if groups[gid]["tier"] is not None else 3
        entry_keys.append((tier, (group_names.get(gid, "") or "").lower(), "group", gid))
    for m in standalone:
        tier = m["tier"] if m["tier"] is not None else 0
        entry_keys.append((tier, (m["provider_name"] or "").lower(), "office", m["id"]))
    entry_keys.sort(key=lambda k: (k[0], k[1], k[2], k[3]))

    total_entries = len(entry_keys)
    page_keys = entry_keys[offset: offset + limit]

    entries = []
    for _tier, _, kind, eid in page_keys:
        if kind == "group":
            entries.append(_hydrate_group_entry(
                db, org_id, eid, groups[eid], f, layer_rows_by_group.get(eid, []), matched_ids, passing))
        else:
            office = next(m for m in standalone if m["id"] == eid)
            entries.append(_hydrate_office_entry(db, org_id, office, f))
    return entries, total_entries, total_site_count


def matched_alias_for(db: Session, org_id: str, group, f) -> Optional[str]:
    """The group alias a `provider_name` substring search matched through
    for "Formerly <alias>": the first
    alias, in alias order, whose text holds the term, when the group's own
    name does not. The same `ilike` and the same legal-name exclusion as
    `provider_name_predicate`, so an alias shown here is one the search
    could match, and the legal name is never one of them. None for any
    other search."""
    if group is None or not f.name or f.name_exact:
        return None
    searched = f.search_field if (f.search_field in ds.SEARCHABLE or f.search_field == "person") else ds.DEFAULT_SEARCH_FIELD
    if searched != "provider_name":
        return None
    like = f"%{f.name}%"
    name_hit = db.query(DirectoryGroup.id).filter(
        DirectoryGroup.org_id == org_id, DirectoryGroup.id == group.id, DirectoryGroup.name.ilike(like),
    ).first()
    if name_hit is not None:
        return None
    q = db.query(GroupAlias.alias).filter(
        GroupAlias.org_id == org_id, GroupAlias.group_id == group.id, GroupAlias.alias.ilike(like))
    excluded = ds.excluded_alias_ids(db, org_id)
    if excluded:
        q = q.filter(~GroupAlias.id.in_(excluded))
    row = q.order_by(GroupAlias.alias, GroupAlias.id).first()
    return row[0] if row else None


def _node_order(node: dict):
    """Offices inside an entry: by (tier, context last, then name)."""
    tier = node["match"]["tier"] if node["match"] else 9
    return (tier, 1 if node["context"] else 0, (node["name"] or "").lower(), node["id"])


def _hydrate_group_entry(db: Session, org_id: str, group_id: int, g: dict, f, layer_rows: list,
                         matched_ids: set, passing: dict) -> dict:
    group = db.query(DirectoryGroup).filter(DirectoryGroup.org_id == org_id, DirectoryGroup.id == group_id).first()
    office_ids = list(g["office_ids"])
    offices = (
        db.query(Office).filter(Office.org_id == org_id, Office.id.in_(office_ids)).all()
        if office_ids else []
    )
    extras = ds.office_extras_for(db, org_id, f.specialty, office_ids) if office_ids else {}
    people_by_office = ds._people_for_offices(db, org_id, office_ids, f.specialty)
    practice_names = ds._practice_names(db, org_id, {o.practice_id for o in offices})

    by_facility: dict = {}
    for o in offices:
        by_facility.setdefault(o.facility_id, []).append(o)

    layer_place_ids = {lr.id for lr in layer_rows if lr.layer == "place"}
    facility_ids = [fid for fid in by_facility if fid is not None] + [
        fid for fid in layer_place_ids if fid not in by_facility]
    facilities = {}
    if facility_ids:
        facilities = {
            fac.id: fac
            for fac in db.query(Facility).filter(Facility.org_id == org_id, Facility.id.in_(facility_ids)).all()
        }
    towns = ds._towns(db, org_id, [fac.town_id for fac in facilities.values()])

    def _context_total(layer: str, layer_id: int) -> int:
        return len(passing.get((layer, layer_id), set()) - matched_ids)

    def _nodes(rows, extra_map, people_map, names_map, context: bool) -> list:
        return [
            ds._office_node(o, extra_map.get(o.id, {}), people_map.get(o.id), names_map.get(o.practice_id, ""),
                         context=context)
            for o in rows
        ]

    places = []
    for fid in facility_ids:
        facility = facilities.get(fid)
        if facility is None:
            continue
        office_nodes = _nodes(by_facility.get(fid, []), extras, people_by_office, practice_names, context=False)
        place_match = None
        context_total = 0
        if fid in layer_place_ids:
            lr = next(lr for lr in layer_rows if lr.layer == "place" and lr.id == fid)
            place_match = {"tier": 3, "reason": ds.REASON_BY_LAYER["place"], "label": lr.label, "people": [], "people_count": 0}
            ctx_rows, context_total = ds._context_offices_for_layer(
                db, org_id, f, Office.facility_id, fid, matched_ids)
            ctx_extras = ds.office_extras_for(db, org_id, f.specialty, [r.id for r in ctx_rows])
            ctx_people = ds._people_for_offices(db, org_id, [r.id for r in ctx_rows], f.specialty)
            ctx_practice_names = ds._practice_names(db, org_id, {r.practice_id for r in ctx_rows})
            office_nodes += _nodes(ctx_rows, ctx_extras, ctx_people, ctx_practice_names, context=True)
        if not office_nodes:
            # A place-layer node with no matched or context office is dropped.
            continue
        places.append({
            "id": facility.id, "name": ds._place_name(facility), "kind": facility.kind,
            "address_line": facility.address_line, "town": towns.get(facility.town_id, ""),
            "state": facility.state, "postal_code": facility.postal_code, "website": facility.website,
            "match": place_match, "context_total": context_total, "offices": office_nodes,
        })

    def _place_tier(p):
        matched_tiers = [o["match"]["tier"] for o in p["offices"] if o["match"] and not o["context"]]
        if matched_tiers:
            return min(matched_tiers)
        return 3 if p["match"] else 4
    places.sort(key=lambda p: (_place_tier(p), p["name"].lower()))

    # A matched office with a group and no place is a
    # direct child of its group, so every office counted in `office_matches`
    # is a node of the tree.
    direct_offices = sorted(
        _nodes(by_facility.get(None, []), extras, people_by_office, practice_names, context=False),
        key=ds._node_order,
    )

    practice_matches = []
    for lr in layer_rows:
        if lr.layer != "practice":
            continue
        practice_matches.append({
            "id": lr.id, "name": lr.name,
            "match": {"tier": 3, "reason": ds.REASON_BY_LAYER["practice"], "label": lr.label, "people": [], "people_count": 0},
            "context_total": _context_total("practice", lr.id),
        })

    best_tier = g["tier"] if g["tier"] is not None else 3
    group_match = None
    group_context_total = 0
    for lr in layer_rows:
        if lr.layer == "group":
            group_match = {"tier": 3, "reason": ds.REASON_BY_LAYER["group"], "label": lr.label, "people": [], "people_count": 0}
            group_context_total = _context_total("group", lr.id)

    return {
        "kind": "group", "best_tier": best_tier, "office_matches": len(office_ids),
        "group": ({
            "id": group.id, "name": group.name, "kind": group.kind, "website": group.website,
            "matched_alias": matched_alias_for(db, org_id, group, f), "match": group_match,
            "context_total": group_context_total,
        } if group else None),
        "practice_matches": practice_matches, "places": places, "offices": direct_offices, "office": None,
    }


def _hydrate_office_entry(db: Session, org_id: str, m: dict, f) -> dict:
    office = db.query(Office).filter(Office.org_id == org_id, Office.id == m["id"]).first()
    extras = ds.office_extras_for(db, org_id, f.specialty, [m["id"]])
    people = ds._people_for_offices(db, org_id, [m["id"]], f.specialty)
    practice_names = ds._practice_names(db, org_id, [office.practice_id] if office else [])
    node = ds._office_node(
        office, extras.get(m["id"], {}), people.get(m["id"]),
        practice_names.get(office.practice_id, "") if office else "", context=False,
    )
    tier = m["tier"] if m["tier"] is not None else 0
    return {"kind": "office", "best_tier": tier, "office_matches": 1, "group": None,
            "practice_matches": [], "places": [], "offices": [], "office": node}
