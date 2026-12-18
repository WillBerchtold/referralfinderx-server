"""
Point-in-time History/Undo for catalog-level state: specialty/subspecialty
text on offices, the insurance-plan and custom-column catalogs (+ every
office's status/value against them), and location mapping. Scoped to
Advanced Settings catalog mutations -- not office roster membership, so restoring never has
to delete an Office row that a change_request or personal_note might
reference.

A payload carries `payload_version`. Version 2 holds the
clinic's areas (`regions`, `region_towns`) and no `location_mappings` (nothing
writes or reads them any more); its restore puts the areas back. A payload
with no version restores everything else, ignores
its `location_mappings` rows and keeps the current areas -- except a snapshot
taken before a town mapping was removed, which only ever held that mapping:
it is refused in one plain sentence (OLD_MAPPING_SNAPSHOT).
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from . import clinic_tags, phi, phi_guard, touch
from .models import (
    AgeRange,
    ContactLine,
    CustomColumn,
    FacilityTag,
    GroupTag,
    InsurancePlan,
    InsuranceStatusSource,
    Office,
    OfficeCustomValue,
    OfficeInsuranceStatus,
    OfficeSpecialty,
    OfficeSubspecialty,
    OfficeTag,
    Practice,
    PracticeSpecialty,
    PracticeTag,
    Provider,
    ProviderSpecialty,
    ProviderTag,
    Region,
    RegionTown,
    Role,
    Snapshot,
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
    Tag,
    Town,
    UsageEvent,
    User,
)
from .notifications import create_notification
from .serializers import insurance_verified_available
from .specialty_links import save_paths_write_links

SNAPSHOT_RETENTION_DAYS = 7

# 2 = the payload carries the clinic's areas and no location_mappings.
PAYLOAD_VERSION = 2
OLD_MAPPING_ACTIONS = frozenset({"remove_location_mapping"})
OLD_MAPPING_SNAPSHOT = ("This undo point only held a town list that areas have replaced, so there is nothing "
                        "left to put back.")

# The touch keys Undo covers on each row kind. Offices
# also carry every `insurance:<id>`/`custom:<id>` key that appears in either
# the current row or the snapshot -- computed per row, not listed here.
_OFFICE_STATIC_TOUCH_KEYS = {"specialty", "subspecialty"}
_CATALOG_LINK_TOUCH_KEYS = {"specialty"}


def _with_vocab_key(row: dict, key) -> dict:
    """A snapshot catalog row carries `vocab_key` only when it is set --
    otherwise the field is absent (an organization with specialty links off
    keeps the plain payload shape, and restore leaves a missing key
    alone)."""
    if key is not None:
        row["vocab_key"] = key
    return row


def _touch_snapshot(rows) -> dict:
    """`{id: {touched_at, touched_fields}}` for every row that carries a
    stamp -- a row with no stamp at all needs no entry."""
    out = {}
    for row in rows:
        if row.touched_fields:
            out[row.id] = {
                "touched_at": row.touched_at.isoformat() if row.touched_at else None,
                "touched_fields": dict(row.touched_fields),
            }
    return out


def build_snapshot_payload(db, org_id) -> dict:
    offices = db.query(Office).filter_by(org_id=org_id).all()
    plans = db.query(InsurancePlan).filter_by(org_id=org_id).all()
    cols = db.query(CustomColumn).filter_by(org_id=org_id).all()
    regions = db.query(Region).filter_by(org_id=org_id).order_by(Region.id).all()
    region_towns = (db.query(RegionTown).filter_by(org_id=org_id)
                    .order_by(RegionTown.region_id, RegionTown.town_id).all())
    practices = db.query(Practice).filter_by(org_id=org_id).all()
    providers = db.query(Provider).filter_by(org_id=org_id).all()
    specialties = db.query(Specialty).filter_by(org_id=org_id).all()
    subspecialties = db.query(Subspecialty).filter_by(org_id=org_id).all()
    tags = db.query(Tag).filter_by(org_id=org_id).all()
    office_ids = [o.id for o in offices]
    statuses = (
        db.query(OfficeInsuranceStatus).filter(OfficeInsuranceStatus.office_id.in_(office_ids)).all()
        if office_ids else []
    )
    values = (
        db.query(OfficeCustomValue).filter(OfficeCustomValue.office_id.in_(office_ids)).all()
        if office_ids else []
    )
    office_subs = (
        db.query(OfficeSubspecialty).filter(OfficeSubspecialty.office_id.in_(office_ids)).all()
        if office_ids else []
    )
    links = _office_specialty_rows(db, org_id)
    # The three more link kinds, beside the office links.
    practice_links = _specialty_link_rows(db, org_id, PracticeSpecialty, "practice_id")
    provider_links = _specialty_link_rows(db, org_id, ProviderSpecialty, "provider_id")
    subspecialty_links = _specialty_link_rows(db, org_id, SubspecialtySpecialty, "subspecialty_id")
    held = not save_paths_write_links(db, org_id)
    payload = {
        "payload_version": PAYLOAD_VERSION,
        "offices": [
            {"id": o.id, "specialty": o.specialty, "subspecialty": o.subspecialty,
             "specialty_id": o.specialty_id}
            for o in offices
        ],
        # Each plan's reference line and hidden flag travel with it (an older payload has
        # neither key; `_restore_insurance_plans` reads them as unlinked and shown).
        "insurance_plans": [{"id": p.id, "name": p.name, "insurance_node_id": p.insurance_node_id,
                             "hidden": bool(p.hidden)} for p in plans],
        "custom_columns": [{"id": c.id, "name": c.name} for c in cols],
        # The clinic's areas, by id, in place of location_mappings.
        "regions": [{"id": r.id, "name": r.name, "sort_order": r.sort_order, "is_active": r.is_active}
                    for r in regions],
        "region_towns": [{"region_id": rt.region_id, "town_id": rt.town_id} for rt in region_towns],
        "office_insurance_status": [
            {"office_id": s.office_id, "plan_id": s.plan_id, "status": s.status.value} for s in statuses
        ],
        "office_custom_values": [
            {"office_id": v.office_id, "column_id": v.column_id, "value": v.value} for v in values
        ],
        # The catalog rows a
        # specialty/subspecialty operation can move or delete, the links that
        # point at them, and every row's touch stamp state.
        "practices": [{"id": p.id, "specialty_id": p.specialty_id} for p in practices],
        "providers": [{"id": p.id, "specialty_id": p.specialty_id} for p in providers],
        # Each catalog row carries its `vocab_key`, so an
        # Undo that puts the row back keeps the shared vocabulary entry (an older
        # payload has no key; restore leaves a
        # missing key alone). The key rides only when set: an organization with
        # specialty links off keeps the plain payload shape.
        # Written from the standard lists on, so a restore
        # puts back the clinic's own rows as they were (an off-list name a
        # steward later merged or deleted included); only a payload without
        # this mark is from before the lists and checked.
        "standard_lists": 1,
        "specialties": [
            _with_vocab_key(
                {"id": s.id, "name": s.name, "abbreviation": s.abbreviation,
                 "sort_order": s.sort_order, "is_active": s.is_active},
                s.vocab_key)
            for s in specialties
        ],
        "subspecialties": [
            _with_vocab_key(
                {"id": s.id, "name": s.name, "specialty_id": s.specialty_id,
                 "sort_order": s.sort_order, "is_active": s.is_active},
                s.vocab_key)
            for s in subspecialties
        ],
        "office_subspecialties": [
            {"office_id": l.office_id, "subspecialty_id": l.subspecialty_id} for l in office_subs
        ],
        # An inactive tag carries `is_active: false` (never when specialty links are off), so Undo of a
        # Standard list add that switched it back on switches it off again; an active tag carries no key.
        "tags": [_with_inactive(_with_vocab_key(
            {"id": t.id, "name": t.name, "subspecialty_id": t.subspecialty_id},
            t.vocab_key), t, held) for t in tags],
        # The office specialty links a catalog operation
        # moves or drops (`office_aliases` deliberately not: an Undo must
        # never delete an alias written after the snapshot).
        "office_specialties": links,
        # The three more link kinds, beside the office links.
        "practice_specialties": practice_links,
        "provider_specialties": provider_links,
        "subspecialty_specialties": subspecialty_links,
        "touch": {
            "offices": _touch_snapshot(offices),
            "practices": _touch_snapshot(practices),
            "providers": _touch_snapshot(providers),
        },
    }
    if held:
        # An organization with specialty links off writes no links, so each
        # empty link key is dropped and its payload keeps the plain shape
        # (GET /snapshots/{id} returns it); restore leaves links alone when
        # the key is absent.
        for key in ("office_specialties", "practice_specialties", "provider_specialties",
                    "subspecialty_specialties"):
            if not payload[key]:
                del payload[key]
    return payload


def create_snapshot(db, org_id, action: str, description: str = "", created_by: str = None) -> Snapshot:
    cleanup_old_snapshots(db, org_id)
    snap = Snapshot(
        id=ordered_snapshot_id(), org_id=org_id, action=action, description=description, created_by=created_by,
        payload=build_snapshot_payload(db, org_id),
    )
    db.add(snap)
    db.flush()
    return snap


def cleanup_old_snapshots(db, org_id, retention_days: int = SNAPSHOT_RETENTION_DAYS) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    old = db.query(Snapshot).filter(Snapshot.org_id == org_id, Snapshot.created_at < cutoff).all()
    for s in old:
        db.delete(s)
    return len(old)


def _reconcile_catalog(db, org_id, model, rows, name_field="name", keep_ids=frozenset()):
    """Restore a name-keyed catalog (insurance_plans / custom_columns / location_mappings)
    to match the snapshot: update existing ids, recreate removed ones, drop added ones
    -- except an added one in `keep_ids` (a plan the engine's insurance citations name)."""
    current = {row.id: row for row in db.query(model).filter_by(org_id=org_id).all()}
    snapshot_ids = set()
    for row in rows:
        snapshot_ids.add(row["id"])
        obj = current.get(row["id"])
        if obj is None:
            kwargs = {k: v for k, v in row.items() if k != "id"}
            obj = model(id=row["id"], org_id=org_id, **kwargs)
            db.add(obj)
        else:
            for k, v in row.items():
                if k != "id":
                    setattr(obj, k, v)
    for oid, obj in current.items():
        if oid not in snapshot_ids and oid not in keep_ids:
            db.delete(obj)  # cascades to dependent office_insurance_status / office_custom_values rows


def _masters(db, org_id: str) -> list[User]:
    return (
        db.query(User)
        .filter(User.org_id == org_id, User.role == Role.owner, User.disabled_at.is_(None))
        .order_by(User.id)
        .all()
    )


def _added_after(db, org_id: str, model, kept_ids: set[int]) -> list:
    """Every row of `model` in `org_id` whose id the snapshot does not hold --
    the catalog rows added after the snapshot."""
    q = db.query(model).filter(model.org_id == org_id)
    if kept_ids:
        q = q.filter(~model.id.in_(kept_ids))
    return q.all()


def _check_catalog_restore(db, org_id: str, payload: dict) -> None:
    """Step 1: refuse (409), before anything is written, when a
    name the snapshot will put back now belongs to a different, newer
    catalog row that something added since the snapshot still points at."""
    for model, rows in (
        (Specialty, payload.get("specialties", [])),
        (Subspecialty, payload.get("subspecialties", [])),
    ):
        kept_ids = {r["id"] for r in rows}
        restored_names = {r["name"].strip().lower() for r in rows}
        for row in _added_after(db, org_id, model, kept_ids):
            if row.name.strip().lower() not in restored_names:
                continue
            if model is Specialty:
                pointing = (
                    db.query(Office.id).filter(Office.org_id == org_id, Office.specialty_id == row.id).first()
                    or db.query(Practice.id).filter(Practice.org_id == org_id, Practice.specialty_id == row.id).first()
                    or db.query(Provider.id).filter(Provider.org_id == org_id, Provider.specialty_id == row.id).first()
                    or db.query(Subspecialty.id).filter(
                        Subspecialty.org_id == org_id, Subspecialty.specialty_id == row.id
                    ).first()
                    or _link_pointing(db, org_id, row.id, payload)
                )
            else:
                pointing = (
                    db.query(Tag.id).filter(Tag.org_id == org_id, Tag.subspecialty_id == row.id).first()
                    or db.query(OfficeSubspecialty.subspecialty_id).filter(
                        OfficeSubspecialty.subspecialty_id == row.id
                    ).first()
                )
            if pointing:
                raise HTTPException(
                    409,
                    f"Undo cannot put back {row.name!r}: offices added since use the {row.name!r} "
                    "that replaced it. Merge them into another specialty first, then undo.",
                )


def _clear_catalog_way(db, org_id: str, payload: dict, drop_added_tags: bool = False) -> None:
    """Step 2: detach the snapshot's rows from the catalog before
    putting the catalog itself back, and drop what nothing points at any
    more."""
    office_ids = {r["id"] for r in payload["offices"]}
    practice_ids = {r["id"] for r in payload.get("practices", [])}
    provider_ids = {r["id"] for r in payload.get("providers", [])}
    specialty_ids = {r["id"] for r in payload.get("specialties", [])}
    subspecialty_ids = {r["id"] for r in payload.get("subspecialties", [])}

    # `synchronize_session="fetch"` on every nulling write below (as the
    # link deletes beside them already use): a `False` here leaves the
    # session's loaded rows holding their old ids while the database holds
    # None, so step 4's put-back assigns a value the session already has and
    # silently writes nothing -- the office keeps None instead of its id.
    if office_ids:
        db.query(Office).filter(Office.org_id == org_id, Office.id.in_(office_ids)).update(
            {Office.specialty_id: None}, synchronize_session="fetch")
        db.query(OfficeSubspecialty).filter(OfficeSubspecialty.office_id.in_(office_ids)).delete(
            synchronize_session=False)
        _clear_office_specialties(db, org_id, payload, office_ids)
    if practice_ids:
        db.query(Practice).filter(Practice.org_id == org_id, Practice.id.in_(practice_ids)).update(
            {Practice.specialty_id: None}, synchronize_session="fetch")
        # Each kind's links clear only when its key is
        # present; a payload without the new keys leaves those
        # links alone.
        _clear_specialty_links(db, org_id, payload, "practice_specialties", PracticeSpecialty,
                               "practice_id", practice_ids)
    if provider_ids:
        db.query(Provider).filter(Provider.org_id == org_id, Provider.id.in_(provider_ids)).update(
            {Provider.specialty_id: None}, synchronize_session="fetch")
        _clear_specialty_links(db, org_id, payload, "provider_specialties", ProviderSpecialty,
                               "provider_id", provider_ids)
    if subspecialty_ids:
        # A merge target created because it was missing
        # from the catalog stays pointed at by the subspecialty the merge
        # moved there unless this clears it too -- otherwise it survives
        # Undo as an empty, unreachable catalog row.
        db.query(Subspecialty).filter(Subspecialty.org_id == org_id, Subspecialty.id.in_(subspecialty_ids)).update(
            {Subspecialty.specialty_id: None}, synchronize_session="fetch")
        db.query(Tag).filter(Tag.org_id == org_id, Tag.subspecialty_id.in_(subspecialty_ids)).update(
            {Tag.subspecialty_id: None}, synchronize_session="fetch")
        _clear_specialty_links(db, org_id, payload, "subspecialty_specialties", SubspecialtySpecialty,
                               "subspecialty_id", subspecialty_ids)
    db.flush()

    if drop_added_tags and "tags" in payload:
        # A tag the Standard list's batch add made goes too -- but only when nothing links
        # it, Undo's rule for linked rows. Only for that batch's own snapshot: every other restore
        # keeps added tags. Before the subspecialty drop below, so an added subspecialty row loses
        # the added tag that pointed at it.
        db.flush()
        for row in _added_after(db, org_id, Tag, {r["id"] for r in payload["tags"]}):
            if not _tag_linked(db, org_id, row.id):
                db.delete(row)
        db.flush()
    for row in _added_after(db, org_id, Subspecialty, subspecialty_ids):
        pointed = (
            db.query(Tag.id).filter(Tag.org_id == org_id, Tag.subspecialty_id == row.id).first()
            or db.query(OfficeSubspecialty.subspecialty_id).filter(
                OfficeSubspecialty.subspecialty_id == row.id
            ).first()
        )
        if not pointed:
            db.delete(row)
    db.flush()
    # Added specialties last, after the added subspecialties above are gone -- an added subspecialty
    # points at its added parent and would otherwise keep it.
    for row in _added_after(db, org_id, Specialty, specialty_ids):
        pointed = (
            db.query(Office.id).filter(Office.org_id == org_id, Office.specialty_id == row.id).first()
            or db.query(Practice.id).filter(Practice.org_id == org_id, Practice.specialty_id == row.id).first()
            or db.query(Provider.id).filter(Provider.org_id == org_id, Provider.specialty_id == row.id).first()
            or db.query(Subspecialty.id).filter(Subspecialty.org_id == org_id, Subspecialty.specialty_id == row.id).first()
            or _link_pointing(db, org_id, row.id, payload)
        )
        if not pointed:
            db.delete(row)
    db.flush()


#: The Standard list's batch add; its restore alone drops the unlinked tags added since.
ADD_STANDARD_NAMES = "add_standard_names"


def _with_inactive(row: dict, tag, held: bool) -> dict:
    """Mark an inactive tag `is_active: false`; an active tag, or any tag when specialty links are off, is left unmarked."""
    if not held and tag.is_active is False:
        row["is_active"] = False
    return row


def _tag_linked(db, org_id: str, tag_id: int) -> bool:
    """Whether anything in `org_id` links tag `tag_id`: an office, a provider, a place, a practice or a group,
    a contact line or an age range."""
    for model in (OfficeTag, ProviderTag, FacilityTag, PracticeTag, GroupTag, ContactLine, AgeRange):
        if db.query(model.tag_id).filter(model.org_id == org_id, model.tag_id == tag_id).first() is not None:
            return True
    return False


def _restore_catalog_rows(db, org_id: str, payload: dict) -> None:
    """Step 3: put the specialty and subspecialty rows back, with
    their old ids. Names go back in two passes, through a temporary unique
    name first, so two rows that swapped names cannot trip the unique index."""
    for model, key in ((Specialty, "specialties"), (Subspecialty, "subspecialties")):
        rows = payload.get(key, [])
        if not rows:
            continue
        current = {row.id: row for row in db.query(model).filter_by(org_id=org_id).all()}
        for row in rows:
            key = row.get("vocab_key")
            if key is not None:
                # A key this row takes back may sit on another row the
                # snapshot also keeps: a fresh merge target is created before
                # the snapshot, which carries no key for it, and takes the
                # source's key after. Strip it there now -- this flush lands
                # before the real keys below, so the unique index never sees
                # the key twice, and the survivor loses the carried key.
                for other in current.values():
                    if other.id != row["id"] and other.vocab_key == key:
                        other.vocab_key = None
            obj = current.get(row["id"])
            if obj is None:
                fields = {k: v for k, v in row.items() if k not in ("id", "name", "vocab_key")}
                obj = model(id=row["id"], org_id=org_id, name=f"__restore_{row['id']}__", **fields)
                db.add(obj)
                current[row["id"]] = obj
            else:
                obj.name = f"__restore_{row['id']}__"
            if "vocab_key" in row:
                # The first pass holds no carried key, so a re-INSERTed
                # source never meets the survivor still holding its key; the
                # real keys land in the pass below. A row the payload carries
                # no key for is left alone.
                obj.vocab_key = None
        db.flush()
        for row in rows:
            obj = current[row["id"]]
            for k, v in row.items():
                if k != "id":
                    setattr(obj, k, v)
        db.flush()


def _restore_catalog_links(db, org_id: str, payload: dict, office_map: dict) -> None:
    """Step 4: `specialty_id` on practices and providers, the
    `office_subspecialties` links, and each tag's name and `subspecialty_id`."""
    # Each kind read once and written as one UPDATE per 500
    # rows, not one read and one write per row.
    for model, key in ((Practice, "practices"), (Provider, "providers")):
        rows = payload.get(key, [])
        if not rows:
            continue
        loaded = _org_rows(db, model, org_id, {row["id"] for row in rows})
        _bulk_write(db, model, org_id, loaded, {
            row["id"]: {"specialty_id": row["specialty_id"]} for row in rows
            if row["id"] in loaded and loaded[row["id"]].specialty_id != row["specialty_id"]
        })
    for link in payload.get("office_subspecialties", []):
        if link["office_id"] in office_map:
            db.add(OfficeSubspecialty(office_id=link["office_id"], subspecialty_id=link["subspecialty_id"]))
    _restore_office_specialties(db, org_id, payload, office_map)
    # Each kind restores only when its key is present.
    _restore_specialty_links(db, org_id, payload, "practice_specialties", PracticeSpecialty,
                             "practice_id", Practice)
    _restore_specialty_links(db, org_id, payload, "provider_specialties", ProviderSpecialty,
                             "provider_id", Provider)
    _restore_specialty_links(db, org_id, payload, "subspecialty_specialties", SubspecialtySpecialty,
                             "subspecialty_id", Subspecialty)
    tags = _org_rows(db, Tag, org_id, {row["id"] for row in payload.get("tags", [])})
    for row in payload.get("tags", []):
        t = tags.get(row["id"])
        if t is not None:
            t.name = row["name"]
            t.subspecialty_id = row["subspecialty_id"]
            if "vocab_key" in row:
                t.vocab_key = row["vocab_key"]
            if "is_active" in row:
                t.is_active = row["is_active"]
    db.flush()


def _restore_row_stamps(db, model, org_id: str, rows_by_id: dict, saved_by_id: dict,
                        static_keys: set[str]) -> None:
    """Step 7, for one row kind: put back the snapshot's stamp
    state for the keys Undo covers on that kind. `touch.restore_stamps`
    works on a stand-in; only the rows whose stamps it changes are written,
    one UPDATE per 500 rows."""
    writes = {}
    for rid, row in rows_by_id.items():
        saved = saved_by_id.get(rid) or saved_by_id.get(str(rid))
        current_fields = row.touched_fields or {}
        saved_fields = (saved or {}).get("touched_fields", {})
        keys = set(static_keys)
        keys |= {k for k in current_fields if k.startswith("insurance:") or k.startswith("custom:")}
        keys |= {k for k in saved_fields if k.startswith("insurance:") or k.startswith("custom:")}
        out = SimpleNamespace(touched_fields=row.touched_fields, touched_at=row.touched_at)
        touch.restore_stamps(out, saved, keys)
        if out.touched_fields != row.touched_fields or out.touched_at != row.touched_at:
            writes[rid] = {"touched_fields": out.touched_fields, "touched_at": out.touched_at}
    _bulk_write(db, model, org_id, rows_by_id, writes)


def lock_clinic_list(db, org_id: str) -> None:
    """One clinic's list changes, one at a time: the batch add (`routers.vocabulary`), a
    restore, the specialty and subspecialty catalog routes (`routers.specialties`) and
    the office saves that key or create catalog rows (office create and edit, an approval, the onboarding list match)
    take it before they write, so an Undo never interleaves any of them. An advisory lock per
    clinic for the rest of the transaction (Postgres; SQLite has one writer -- the pattern of
    `saved_filters._lock_person`)."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('vocab_library_add:' || :org_id))"),
                   {"org_id": org_id})


def restore_snapshot(db, org_id, snapshot: Snapshot, user=None):
    """Restore `snapshot`'s payload onto `org_id`'s current catalog.

    A custom-column value in the snapshot that now looks like patient
    information is restored as `""` instead of the stored value -- refusing
    the whole restore over one field would make every snapshot taken before
    this check existed permanently unrestorable, which is worse than losing one
    value a person can re-enter. Each one blanked this way writes the same
    `phi.swept` event the daily sweep writes, and the organization's Masters
    get the same `phi_removed` notice -- so a restore that quietly cleared a
    value is never actually quiet.

    A payload with a
    `"specialties"` key also restores the specialty/subspecialty catalog, the
    ids that pointed at it, and every restored row's touch stamp. An older
    payload lacks that key -- it restores exactly
    as it always did, and stamps each key whose value it changed.
    """
    # The batch add's per-clinic lock, first, so an Undo never interleaves a batch add.
    lock_clinic_list(db, org_id)
    payload = snapshot.payload
    check_restorable(snapshot)
    _refuse_pre_link_restore(db, org_id, payload)
    _refuse_pre_list_insurance_restore(db, org_id, payload)
    _refuse_pre_list_specialty_restore(db, org_id, payload)
    # A directory source's seed is undone first: the offices it added are not in the payload (see the function).
    remove_seeded_offices(db, org_id, snapshot)
    has_catalog = "specialties" in payload
    # Loaded ahead of step 2, which blanks every `specialty_id` (the
    # session's rows follow it): `before` is each office's value before the
    # restore (see below).
    office_map = {o.id: o for o in db.query(Office).filter_by(org_id=org_id).all()}
    before = {o.id: (o.specialty, o.subspecialty, o.specialty_id) for o in office_map.values()}

    if has_catalog:
        _check_catalog_restore(db, org_id, payload)
        _clear_catalog_way(db, org_id, payload, drop_added_tags=snapshot.action == ADD_STANDARD_NAMES)
        _restore_catalog_rows(db, org_id, payload)

    # The offices' values go out as one UPDATE per
    # 500 rows, and the hook runs only for an office whose value changed
    # against `before` -- read ahead of step 2, which blanks every
    # `specialty_id` and so made every office look changed.
    writes: dict = {}
    hooked: list = []
    for row in payload["offices"]:
        o = office_map.get(row["id"])
        if o is not None:  # offices added after the snapshot are left alone -- see module docstring
            before_specialty, before_sub, before_specialty_id = before[o.id]
            wanted = {"specialty": row["specialty"], "subspecialty": row["subspecialty"]}
            if has_catalog:
                wanted["specialty_id"] = row.get("specialty_id")
            cols = {k: v for k, v in wanted.items() if getattr(o, k) != v}
            if cols:
                writes[o.id] = cols
            hooked.append((o, before_specialty, before_sub, before_specialty_id))
    _bulk_write(db, Office, org_id, office_map, writes)
    retag: list = []
    tags_only = None
    for o, _before_specialty, before_sub, _before_specialty_id in hooked:
        if o.subspecialty != before_sub:
            if tags_only is None:
                tags_only = clinic_tags.tags_only(db, org_id)
            if tags_only:
                # `before_sub` is
                # the cell from before the restore. Collected only -- the
                # sync runs below, after `_restore_catalog_links` puts the
                # tag names back.
                retag.append((o, before_sub))

    if has_catalog:
        _restore_catalog_links(db, org_id, payload, office_map)

    for saved_o, saved_before in retag:
        clinic_tags.sync_office_tags(db, org_id, saved_o, saved_before)

    # The engine's insurance citations (insurance_status_sources, master
    # only, RESTRICT): the status rows they cite are kept, never deleted --
    # see `_restore_insurance_statuses`.
    cited = _cited_statuses(db, org_id)
    plans_now = _restore_insurance_plans(db, org_id, payload["insurance_plans"],
                                         pre_list=not payload.get("standard_lists"))
    _reconcile_catalog(db, org_id, CustomColumn, payload["custom_columns"])
    # A version-2 payload puts the areas back; an older one's
    # location_mappings rows are ignored and the current areas are kept.
    if payload.get("payload_version", 1) >= 2:
        _restore_areas(db, org_id, payload)
    db.flush()

    if has_catalog:
        practice_map = {p.id: p for p in db.query(Practice).filter_by(org_id=org_id).all()
                        if p.id in {r["id"] for r in payload.get("practices", [])}}
        provider_map = {p.id: p for p in db.query(Provider).filter_by(org_id=org_id).all()
                        if p.id in {r["id"] for r in payload.get("providers", [])}}
        _restore_row_stamps(db, Office, org_id, office_map, payload.get("touch", {}).get("offices", {}),
                            _OFFICE_STATIC_TOUCH_KEYS)
        _restore_row_stamps(db, Practice, org_id, practice_map, payload.get("touch", {}).get("practices", {}),
                            _CATALOG_LINK_TOUCH_KEYS)
        _restore_row_stamps(db, Provider, org_id, provider_map, payload.get("touch", {}).get("providers", {}),
                            _CATALOG_LINK_TOUCH_KEYS)

    office_ids = list(office_map.keys())
    if office_ids:
        # synchronize_session="fetch": these rows may already be tracked in the
        # session's identity map (e.g. loaded while building this same snapshot
        # payload earlier) -- "fetch" keeps that map consistent with the delete,
        # unlike the default, which would leave stale objects behind to collide
        # with the freshly-inserted rows below.
        db.query(OfficeCustomValue).filter(OfficeCustomValue.office_id.in_(office_ids)).delete(
            synchronize_session="fetch"
        )
    _restore_insurance_statuses(db, payload, office_map, cited, plans_now)

    masters = None  # resolved lazily -- most restores blank nothing at all
    for row in payload["office_custom_values"]:
        if row["office_id"] not in office_map:
            continue
        value = row.get("value") or ""
        findings = phi.detect(value)
        if not findings:
            db.add(OfficeCustomValue(**row))
            continue
        cleared = dict(row, value="")
        db.add(OfficeCustomValue(**cleared))
        office = office_map[row["office_id"]]
        db.add(UsageEvent(
            org_id=org_id, user_id=None, event_type="phi.swept",
            details={
                "source": "office_custom_values.value", "field": "value",
                "office_id": office.id,
                "ref_id": f"{row['office_id']}:{row['column_id']}",
                "rules": [f.rule for f in findings],
            },
        ))
        if masters is None:
            masters = _masters(db, org_id)
        payload_out = {
            "source": "office_custom_values.value",
            "field_label": phi_guard.FIELD_LABELS[("office_custom_values", "value")],
            "office_id": office.id, "office_name": (office.provider_name or "")[:120],
            "rules": [f.rule for f in findings], "labels": [f.label for f in findings],
            "removed_at": datetime.now(timezone.utc).isoformat(),
        }
        for master in masters:
            create_notification(db, master.id, "phi_removed", payload_out)


AREA_NAME_CLASH = ("A switched-off area from an older town list still holds a name this restore needs. Ask us to "
                   "clear it, then restore again.")


def check_restorable(snapshot: Snapshot) -> None:
    """409 in one plain sentence for a pre-change snapshot (no version) taken before a town mapping was removed:
    all it held of value was that mapping, which nothing reads any more, so a restore would quietly do nothing."""
    payload = snapshot.payload or {}
    if payload.get("payload_version", 1) < 2 and snapshot.action in OLD_MAPPING_ACTIONS:
        raise HTTPException(409, OLD_MAPPING_SNAPSHOT)


def _restore_areas(db, org_id: str, payload: dict) -> None:
    """The clinic's regions and region_towns as the snapshot holds them, by id. A region added since goes, unless
    a legacy towns.region_id still names it (then it is switched off, holding no towns); one deleted since comes
    back with its id. Only towns the clinic still has are put back in an area."""
    saved = {r["id"]: r for r in payload.get("regions", [])}
    current = {r.id: r for r in db.query(Region).filter_by(org_id=org_id).all()}
    db.query(RegionTown).filter(RegionTown.org_id == org_id).delete(synchronize_session=False)
    db.flush()
    named = {rid for (rid,) in db.query(Town.region_id).filter(Town.org_id == org_id, Town.region_id.isnot(None))}
    for rid, row in current.items():
        if rid in saved:
            continue
        if rid in named:
            row.is_active = False
        else:
            db.delete(row)
    db.flush()
    # Names are unique per clinic (uq_regions_org_name, case-folded). A row kept above (switched off) holding a name
    # the snapshot gives another area: refused in one sentence, nothing changed. Else two phases, so areas that
    # swapped names since never meet mid-restore: every saved row that exists takes a placeholder, then its name.
    kept = {row.name.strip().lower() for rid, row in current.items() if rid not in saved and rid in named}
    if any(row["name"].strip().lower() in kept for row in saved.values()):
        raise HTTPException(409, AREA_NAME_CLASH)
    # The placeholder is plain text: Postgres refuses a NUL in a text value (psycopg2 ValueError, a 500 on Undo for
    # every clinic with areas), and a random tail keeps it from meeting a real area name.
    tail = secrets.token_hex(8)
    for rid in saved:
        if rid in current:
            current[rid].name = f"restore {rid} {tail}"
    db.flush()
    for rid, row in saved.items():
        obj = current.get(rid)
        if obj is None:
            obj = Region(id=rid, org_id=org_id)
            db.add(obj)
        obj.name, obj.sort_order, obj.is_active = row["name"], row.get("sort_order", 0), row.get("is_active", True)
    db.flush()
    towns = {tid for (tid,) in db.query(Town.id).filter(Town.org_id == org_id)}
    for rt in payload.get("region_towns", []):
        if rt["region_id"] in saved and rt["town_id"] in towns:
            db.add(RegionTown(org_id=org_id, region_id=rt["region_id"], town_id=rt["town_id"]))


def _cited_statuses(db, org_id: str) -> set[tuple[int, int]]:
    """(office_id, plan_id) of every status row an insurance citation names.
    The table is the engine's: it holds rows on the master only (a clinic's
    copy leaves it empty), and a database that
    has not run the engine migration has no such table at all -- checked
    first, because a failed read would abort the restore's transaction."""
    if not sa_inspect(db.connection()).has_table(InsuranceStatusSource.__tablename__):
        return set()
    return {
        (office_id, plan_id) for office_id, plan_id in db.query(
            InsuranceStatusSource.office_id, InsuranceStatusSource.plan_id,
        ).filter(InsuranceStatusSource.org_id == org_id).distinct().all()
    }


def _restore_insurance_statuses(db, payload: dict, office_map: dict, cited: set, plans_now: set) -> None:
    """Put every office's insurance statuses back as the snapshot holds them.

    In place: a row in both keeps its identity and
    takes the snapshot's status; a row only in the snapshot is added; a row
    only in the current state is deleted -- unless an insurance citation
    names it. Deleting every row and inserting the snapshot's (the old way)
    answered 500 on the master, where `insurance_status_sources` cites
    status rows with ON DELETE RESTRICT; it also dropped every row's engine
    `verified_at` date. A row whose status the restore changes loses its
    date (the engine verified the status being replaced); an unchanged row
    keeps it. A cited row the snapshot lacks is kept as it is: it is the
    engine's sourced record, and the master is the reservoir.
    """
    office_ids = list(office_map.keys())
    if not office_ids:
        return
    current = {
        (s.office_id, s.plan_id): s for s in db.query(OfficeInsuranceStatus).filter(
            OfficeInsuranceStatus.office_id.in_(office_ids)).all()
    }
    # Only rows of a plan the clinic holds after `_restore_insurance_plans` (its answer, so no
    # extra statement).
    wanted = {
        (row["office_id"], row["plan_id"]): row for row in payload["office_insurance_status"]
        if row["office_id"] in office_map and row["plan_id"] in plans_now
    }
    dated = insurance_verified_available(db)
    # A plan the payload does not name is hidden by the restore, never deleted, and keeps
    # its rows (`_restore_insurance_plans`); only the rows of plans the payload names are put back as it holds them.
    named_plans = {row["id"] for row in payload["insurance_plans"]}
    flipped = defaultdict(list)
    for key, obj in current.items():
        if key in wanted:
            status = wanted[key]["status"]
            if (obj.status.value if hasattr(obj.status, "value") else obj.status) != status:
                flipped[status].append(key)
        elif key not in cited and key[1] in named_plans:
            db.delete(obj)
    # One UPDATE per status per 500 rows, not one per row.
    table = OfficeInsuranceStatus.__table__
    for status, keys in flipped.items():
        values = {"status": status}
        if dated:
            # The engine's date verified the status being replaced, not the
            # one put back: it goes with it.
            values["verified_at"] = None
        for i in range(0, len(keys), _BULK_CHUNK):
            chunk = keys[i:i + _BULK_CHUNK]
            db.execute(table.update().where(tuple_(table.c.office_id, table.c.plan_id).in_(chunk)).values(values))
            for key in chunk:
                for col, value in values.items():
                    set_committed_value(current[key], col, value)
    db.flush()
    for key, row in wanted.items():
        if key not in current:
            db.add(OfficeInsuranceStatus(**row))


# ---------------------------------------------------------------------------
# The insurance catalog's own restore. The shared
# `_reconcile_catalog` (custom columns) is left as it is.
# ---------------------------------------------------------------------------

PRE_LIST_UNDO = "This undo is from before the standard lists and can't be applied."


def _reference_lines(db, ids=(), names=()) -> tuple[dict, dict]:
    """({id: InsuranceNode}, {name: InsuranceNode}) of the tree's LINE nodes among `ids` and `names` (a plan is
    always a line node; an insurer node of the same name is never one)."""
    from .models import InsuranceNode

    by_id, by_name = {}, {}
    ids, names = sorted({i for i in ids if i}), sorted({n for n in names if n})
    lines = db.query(InsuranceNode).filter(InsuranceNode.level == "line")
    if ids:
        by_id = {r.id: r for r in lines.filter(InsuranceNode.id.in_(ids))}
    if names:
        by_name = {r.name: r for r in lines.filter(InsuranceNode.name.in_(names))}
    return by_id, by_name


def _refuse_pre_list_insurance_restore(db, org_id: str, payload: dict) -> None:
    """Before anything is written: a payload naming a plan that is neither present now (its id, or its name, in
    the clinic) nor on the standard list (its reference id, or its name) is refused, changing nothing."""
    rows = payload.get("insurance_plans") or []
    if not rows:
        return
    current = db.query(InsurancePlan.id, InsurancePlan.name).filter(InsurancePlan.org_id == org_id).all()
    ids, names = {pid for pid, _ in current}, {name for _, name in current}
    gone = [r for r in rows if r["id"] not in ids and r["name"] not in names]
    if not gone:
        return
    by_id, by_name = _reference_lines(db, [r.get("insurance_node_id") for r in gone], [r["name"] for r in gone])
    if any(r.get("insurance_node_id") not in by_id and r["name"] not in by_name for r in gone):
        raise HTTPException(409, PRE_LIST_UNDO)


def _refuse_pre_list_specialty_restore(db, org_id: str, payload: dict) -> None:
    """Before anything is written (specialty part): a payload from before the standard lists
    (no `standard_lists` mark) naming a specialty or subspecialty row that is neither present now (its id, or its name in any case, in the clinic) nor on the
    standard list (its vocabulary key, or its name) is refused with PRE_LIST_UNDO, changing nothing."""
    from . import vocabulary

    if payload.get("standard_lists"):
        return
    vocab = vocabulary.load()
    for model, key, on_list in (
            (Specialty, "specialties", lambda name: bool(vocab.lookup("specialty", name))),
            (Subspecialty, "subspecialties", lambda name: bool(vocab.lookup_token(name)))):
        rows = payload.get(key) or []
        if not rows:
            continue
        current = db.query(model.id, model.name).filter(model.org_id == org_id).all()
        ids = {rid for rid, _ in current}
        names = {vocabulary.normalise(name) for _, name in current}
        for row in rows:
            if row["id"] in ids or vocabulary.normalise(row.get("name") or "") in names:
                continue
            if (row.get("vocab_key") and vocab.entry(row["vocab_key"]) is not None) or on_list(row.get("name") or ""):
                continue
            raise HTTPException(409, PRE_LIST_UNDO)


def _restore_insurance_plans(db, org_id: str, rows: list, pre_list: bool = False) -> set:
    """Put the clinic's plans back as the payload holds them. A plan in both keeps its id and takes the payload's
    hidden flag (and, for a plan typed before the lists, its name; a list plan keeps the reference's name). A plan
    only in the payload is re-created, linked to the reference line of its id or name. A plan only in the current
    catalog is hidden, never deleted, so its office statuses stay. An older payload (no `insurance_node_id` or
    `hidden` key) reads as unlinked and shown for a plan it re-creates. A payload from before the
    lists (`pre_list`, no `standard_lists` mark), or a row with no `hidden` key, never changes a typed (unlinked)
    plan's hidden flag or name, so a merged or retired typed option is never shown again. A typed
    plan's name is put back only when no other plan holds that name now. Returns the ids of the plans the clinic
    holds after it."""
    current = {p.id: p for p in db.query(InsurancePlan).filter_by(org_id=org_id).all()}
    by_id, by_name = _reference_lines(db, [r.get("insurance_node_id") for r in rows], [r["name"] for r in rows])
    taken = {p.name for p in current.values()}
    held = set(current)
    named = set()
    for row in rows:
        named.add(row["id"])
        hidden = bool(row.get("hidden", False))
        plan = current.get(row["id"])
        if plan is not None:
            keep_typed = plan.insurance_node_id is None and (pre_list or "hidden" not in row)
            if plan.insurance_node_id is None:
                if (not keep_typed and plan.name != row["name"]
                        and not any(p.name == row["name"] for p in current.values() if p.id != plan.id)):
                    plan.name = row["name"]
                if row.get("insurance_node_id") in by_id:
                    plan.insurance_node_id = row["insurance_node_id"]
            if not keep_typed and bool(plan.hidden) != hidden:
                plan.hidden = hidden
            continue
        ref = by_id.get(row.get("insurance_node_id")) or by_name.get(row["name"])
        if (ref.name if ref is not None else row["name"]) in taken:
            continue  # held now under another id: that plan stands (its statuses are not the payload's)
        db.add(InsurancePlan(id=row["id"], org_id=org_id, name=ref.name if ref is not None else row["name"],
                             insurance_node_id=ref.id if ref is not None else None, hidden=hidden))
        held.add(row["id"])
    for pid, plan in current.items():
        if pid not in named and not plan.hidden:
            plan.hidden = True
    return held


# ---------------------------------------------------------------------------
# Time-ordered snapshot ids. Kept at the end of the module;
# `create_snapshot` looks it up at call time.
# ---------------------------------------------------------------------------

import secrets  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

_snapshot_key_lock = threading.Lock()
_last_snapshot_ns = 0


def ordered_snapshot_id() -> str:
    """A new snapshot's id, in the UUID's own 8-4-4-4-12 shape, that sorts
    after every id this function handed out before it: the first 64 bits are the wall clock in nanoseconds, held strictly
    increasing within the process, the last 64 are random (so two
    processes never mint the same id). Fixed-width lowercase hex, so string
    order is time order, which a random uuid4 never gave: Undo's label-nudge
    step orders snapshots by `(created_at, id)`, and needs the id to break a
    `created_at` tie correctly (`_undone_by_this_restore`)."""
    global _last_snapshot_ns
    with _snapshot_key_lock:
        ns = max(time.time_ns(), _last_snapshot_ns + 1)
        _last_snapshot_ns = ns
    h = f"{ns & 0xFFFFFFFFFFFFFFFF:016x}{secrets.randbits(64):016x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


# ---------------------------------------------------------------------------
# Office specialty links in History/Undo.
# Kept at the end of the module, like `ordered_snapshot_id`.
#
# A payload written before this change has no "office_specialties" key. Such
# a snapshot (7-day retention) leaves every link exactly as it is: clearing
# them, with nothing to put back, would wipe every link in the organization.
# ---------------------------------------------------------------------------

def _office_specialty_rows(db, org_id) -> list:
    return _specialty_link_rows(db, org_id, OfficeSpecialty, "office_id")


def _specialty_link_rows(db, org_id, model, row_key: str) -> list:
    """Every link row of one kind: the row id, the catalog id, main, order
    and when the offering ended (every link row carries
    `ended_at`)."""
    return [
        {row_key: getattr(l, row_key), "specialty_id": l.specialty_id, "is_main": bool(l.is_main),
         "position": l.position, "ended_at": l.ended_at.isoformat() if l.ended_at else None}
        for l in db.query(model).filter(model.org_id == org_id)
        .order_by(getattr(model, row_key), model.specialty_id).all()
    ]


_LINK_MODELS = (OfficeSpecialty, PracticeSpecialty, ProviderSpecialty, SubspecialtySpecialty)


def _link_pointing(db, org_id, specialty_id, payload):
    """A link that still points at catalog row `specialty_id` after step 2
    cleared the snapshot's rows' links (or, for an older payload, any link
    at all) -- it pins that row like an office's `specialty_id` does. All
    four link tables."""
    for model in _LINK_MODELS:
        if db.query(model.org_id).filter(
                model.org_id == org_id, model.specialty_id == specialty_id).first():
            return True
    return False


def _clear_office_specialties(db, org_id, payload, office_ids) -> None:
    """Step 2: the snapshot's offices lose their links, to be put back in
    step 4 -- only when the payload holds them."""
    if "office_specialties" not in payload or not office_ids:
        return
    db.query(OfficeSpecialty).filter(
        OfficeSpecialty.org_id == org_id, OfficeSpecialty.office_id.in_(office_ids)
    ).delete(synchronize_session="fetch")


def _clear_specialty_links(db, org_id, payload, key: str, model, column: str, row_ids) -> None:
    """Step 2 for one more link kind: the snapshot's rows lose their links,
    to be put back in step 4 -- only when the payload holds that key."""
    if key not in payload or not row_ids:
        return
    db.query(model).filter(
        model.org_id == org_id, getattr(model, column).in_(row_ids)
    ).delete(synchronize_session="fetch")


def _restore_office_specialties(db, org_id, payload, office_map) -> None:
    """Step 4: put the snapshot's links back, main and order included, for
    offices that still exist and catalog rows step 3 restored."""
    if "office_specialties" not in payload:
        return
    db.flush()
    restored_ids = {r["id"] for r in payload.get("specialties", [])}
    for link in payload["office_specialties"]:
        if link["office_id"] not in office_map or link["specialty_id"] not in restored_ids:
            continue
        db.add(OfficeSpecialty(
            org_id=org_id, office_id=link["office_id"], specialty_id=link["specialty_id"],
            is_main=bool(link.get("is_main")), position=int(link.get("position") or 0),
            ended_at=datetime.fromisoformat(link["ended_at"]) if link.get("ended_at") else None))


def _restore_specialty_links(db, org_id, payload, key: str, model, column: str, row_model) -> None:
    """Step 4 for one more link kind: put the snapshot's links back, main,
    order and `ended_at` included, for rows that still exist and catalog
    rows step 3 restored -- only when the payload holds that key."""
    if key not in payload:
        return
    db.flush()
    restored_ids = {r["id"] for r in payload.get("specialties", [])}
    rows = {r.id for r in db.query(row_model.id).filter(row_model.org_id == org_id).all()}
    for link in payload[key]:
        if link[column] not in rows or link["specialty_id"] not in restored_ids:
            continue
        db.add(model(
            org_id=org_id, **{column: link[column]}, specialty_id=link["specialty_id"],
            is_main=bool(link.get("is_main")), position=int(link.get("position") or 0),
            ended_at=datetime.fromisoformat(link["ended_at"]) if link.get("ended_at") else None))


# One link key per row kind: the payload key, the link table, the row-id
# column on it, and the payload key naming that kind's rows.
_LINK_KEYS = (
    ("office_specialties", OfficeSpecialty, "office_id", "offices"),
    ("practice_specialties", PracticeSpecialty, "practice_id", "practices"),
    ("provider_specialties", ProviderSpecialty, "provider_id", "providers"),
    ("subspecialty_specialties", SubspecialtySpecialty, "subspecialty_id", "subspecialties"),
)


def _refuse_pre_link_restore(db, org_id: str, payload: dict) -> None:
    """The first check in
    `restore_snapshot`, before `_check_catalog_restore` and
    `_clear_catalog_way` (which nulls every named row's `specialty_id`).

    When the payload lacks a link key and the org holds ANY link of that
    kind (ended links included) on a row the payload names, the snapshot
    was saved before this clinic's specialties were linked -- undoing it
    now would leave text, main columns and links out of step, so the
    restore is refused and nothing is written. A present key that is an
    empty list is not missing: it clears that kind's links on the named
    rows (a snapshot from an organization with links on keeps empty keys; only
    one with links off drops them).
    """
    for key, model, column, rows_key in _LINK_KEYS:
        if key in payload:
            continue
        named = {r["id"] for r in payload.get(rows_key, [])}
        if not named:
            continue
        if db.query(model).filter(
                model.org_id == org_id, getattr(model, column).in_(named)).first() is not None:
            raise HTTPException(
                409,
                "This undo point was saved before this clinic's specialties were linked. "
                "Undoing it now would leave them out of step, so make the change again by hand.",
            )


# ---------------------------------------------------------------------------
# Lean restore. Kept at the end of the module, like the sections above.
#
# A restore in a very large clinic (thousands of offices) can run past a
# client's 60 s timeout: psycopg2 sends the ORM's batch UPDATE
# one row at a time, so every office and provider cost a network round trip
# or more. These write a kind's rows as one UPDATE per 500 rows instead.
# ---------------------------------------------------------------------------

from collections import defaultdict  # noqa: E402

from sqlalchemy import case, cast, literal, tuple_  # noqa: E402
from sqlalchemy.orm.attributes import set_committed_value  # noqa: E402

_BULK_CHUNK = 500


def _org_rows(db, model, org_id: str, ids) -> dict:
    """`{id: row}` for the org's rows of `model` among `ids`, in one read
    per 500 ids."""
    ids = sorted(ids)
    out = {}
    for i in range(0, len(ids), _BULK_CHUNK):
        chunk = ids[i:i + _BULK_CHUNK]
        out.update((r.id, r) for r in db.query(model).filter(model.org_id == org_id, model.id.in_(chunk)))
    return out


def _bulk_write(db, model, org_id: str, loaded: dict, writes: dict) -> None:
    """Write `writes` (`{id: {column: value}}`) to `model`'s rows in `org_id`:
    one `UPDATE ... SET col = CASE id WHEN ... END WHERE id IN (...)` per
    column set per 500 rows, on SQLite and Postgres alike. The loaded rows
    (`loaded`, `{id: row}`) take the same values as committed state, so the
    session never writes them a second time and every later read in this
    request -- the route's contributor read included -- sees what was
    written. The table's own `onupdate` (`updated_at = now()`) still runs."""
    if not writes:
        return
    table = model.__table__
    pg = db.get_bind().dialect.name == "postgresql"
    by_cols = defaultdict(list)
    for rid, cols in writes.items():
        by_cols[tuple(sorted(cols))].append(rid)
    for cols, ids in by_cols.items():
        for i in range(0, len(ids), _BULK_CHUNK):
            chunk = ids[i:i + _BULK_CHUNK]
            values = {}
            for col in cols:
                column = table.c[col]
                # Postgres types a bare parameter in a CASE as text; the cast
                # gives each branch the column's own type (jsonb, integer).
                whens = {rid: (cast(literal(writes[rid][col], column.type), column.type) if pg
                               else literal(writes[rid][col], column.type)) for rid in chunk}
                values[col] = case(whens, value=table.c.id)
            db.execute(table.update().where(table.c.org_id == org_id, table.c.id.in_(chunk)).values(values))
    stamped = "updated_at" in table.c
    for rid, cols in writes.items():
        row = loaded.get(rid)
        if row is not None:
            for col, value in cols.items():
                set_committed_value(row, col, value)
            if stamped:
                # The database's `now()`, as an ORM flush would leave it: read again if anything asks.
                db.expire(row, ["updated_at"])


# ---------------------------------------------------------------------------
# Undoing a seed from a directory source (app/sources/seed.py).
# ---------------------------------------------------------------------------

from sqlalchemy import delete as sa_delete  # noqa: E402
from sqlalchemy import select  # noqa: E402

from .models import Base, ChangeRequest, OfficeProvider  # noqa: E402

# The seed's snapshot action and the history type of each office it adds.
SOURCE_SEED_ACTION = "directory_seed"
SOURCE_SEED_TYPE = "directory_seed"
# A spreadsheet loaded from the app (app/list_load.py): its snapshot action, and the history type of each office it
# adds (list_import_add.CLINIC_LIST).
LIST_LOAD_ACTION = "clinic_list"
LIST_LOAD_TYPE = "clinic_list"
# The snapshot actions whose restore removes the offices the run added, each with its offices' history type.
_ADDING_ACTIONS = {SOURCE_SEED_ACTION: SOURCE_SEED_TYPE, LIST_LOAD_ACTION: LIST_LOAD_TYPE}
# The rows a seeded office may hold that the seed itself wrote, by their `office_id`: its specialty and tag links,
# its insurance answers and its closed state. A person's change to any of them stamps the office (app/touch.py), so
# an untouched office's rows are still the seed's. Any other row pointing at an office means someone used or
# changed it since.
_SEED_LINK_TABLES = frozenset({"office_specialties", "office_subspecialties", "office_tags",
                               "office_insurance_status", "office_closures", "office_scheduled_closures",
                               # Where the office's map point came from: written by the lookup pass, never a person.
                               "office_points"})


def _office_reference_columns():
    """(table, column) for every column of the schema that points at `offices.id`."""
    out = []
    for table in Base.metadata.sorted_tables:
        if table.name == "offices":
            continue
        for fk in table.foreign_keys:
            if fk.column.table.name == "offices" and fk.column.name == "id":
                out.append((table, fk.parent))
    return out


def remove_seeded_offices(db, org_id: str, snapshot: Snapshot) -> int:
    """For a seed's own snapshot (`SOURCE_SEED_ACTION`) or a spreadsheet load's (`LIST_LOAD_ACTION`): remove the
    offices that run added, so restoring the snapshot undoes it. Below, "seed row" means the history row of the
    action's own type (`directory_seed` or `clinic_list`). Every other restore keeps every office (the module docstring); this one removes only an
    office of `org_id` that is not in the snapshot, whose own history row is a `directory_seed` row, and that
    nothing has touched since: no other history row or request, no custom value or any other row pointing at it
    (a closure that stays naming it as successor included), no edit stamp and no verification. Such an office goes
    with its seed row and the rows the seed wrote for it (`_SEED_LINK_TABLES`: specialty and tag links, insurance
    answers, closed state). An office used since stays. Returns how many were removed."""
    change_type = _ADDING_ACTIONS.get(snapshot.action)
    if change_type is None:
        return 0
    kept = {row["id"] for row in (snapshot.payload or {}).get("offices", [])}
    # A spreadsheet load names itself on each office's history row (list_import_add.LOAD_KEY): undoing it removes
    # only the offices that load added, never one a later load added. A row from before loads named themselves
    # is any office of that type the snapshot does not hold, as it always was.
    seeded = set()
    for oid, payload in db.query(ChangeRequest.office_id, ChangeRequest.payload).filter(
            ChangeRequest.org_id == org_id, ChangeRequest.change_type == change_type,
            ChangeRequest.office_id.isnot(None)):
        load = (payload or {}).get("load") if isinstance(payload, dict) else None
        if load is None or load == snapshot.id:
            seeded.add(oid)
    candidates = {oid for (oid,) in db.query(Office.id).filter(
        Office.org_id == org_id, Office.id.in_(seeded or [-1]), Office.touched_at.is_(None),
        Office.verified_at.is_(None))} - kept
    if not candidates:
        return 0
    ids = sorted(candidates)
    used: set = set()
    # A closure names its successor office: {successor id: the closed offices naming it}.
    successor_of: dict = {}
    # A spreadsheet load links its offices to the doctors it named: those links go with the office.
    links = _SEED_LINK_TABLES | ({"office_providers"} if snapshot.action == LIST_LOAD_ACTION else set())
    for table, column in _office_reference_columns():
        if table.name in links and column.name == "office_id":
            continue
        if table.name == "office_closures" and column.name == "successor_office_id":
            for closed_id, successor_id in db.execute(select(table.c.office_id, column).where(column.in_(ids))):
                successor_of.setdefault(successor_id, set()).add(closed_id)
            continue
        query = select(column).where(column.in_(ids))
        if table.name == "change_requests":
            query = query.where(table.c.change_type != change_type)
        used |= {oid for (oid,) in db.execute(query)}
    # A request covering several offices names them in a JSON list, not a key.
    for (office_ids,) in db.query(ChangeRequest.office_ids).filter(
            ChangeRequest.org_id == org_id, ChangeRequest.office_ids.isnot(None)):
        used |= {oid for oid in (office_ids or []) if isinstance(oid, int)}
    gone = {oid for oid in ids if oid not in used}
    # A successor stays while a closure that stays names it. Keeping it keeps its own closure, which may name
    # another successor, so this repeats until nothing changes.
    while True:
        named = {oid for oid in gone if successor_of.get(oid, set()) - gone}
        if not named:
            break
        gone -= named
    gone = sorted(gone)
    if not gone:
        return 0
    tables = Base.metadata.tables
    # The doctors at the offices going, read before their links go (a list load adds doctors with its offices).
    at_gone = ({r[0] for r in db.query(OfficeProvider.provider_id).filter(
        OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(gone))}
        if snapshot.action == LIST_LOAD_ACTION else set())
    for name in sorted(links):
        table = tables[name]
        db.execute(sa_delete(table).where(table.c.office_id.in_(gone)))
    held = {row["id"] for row in (snapshot.payload or {}).get("providers", [])}
    added = sorted(at_gone - held)
    if added:
        # A doctor the load added goes too, once no office names them: only one at this load's offices, never one
        # the snapshot held, one with an NPI, or one a person has edited.
        linked = select(OfficeProvider.provider_id).where(OfficeProvider.org_id == org_id)
        db.query(Provider).filter(
            Provider.org_id == org_id, Provider.id.in_(added), Provider.id.notin_(linked),
            Provider.touched_at.is_(None), Provider.npi == "",
        ).delete(synchronize_session="fetch")
    db.query(ChangeRequest).filter(ChangeRequest.org_id == org_id, ChangeRequest.change_type == change_type,
                                   ChangeRequest.office_id.in_(gone)).delete(synchronize_session="fetch")
    db.query(Office).filter(Office.org_id == org_id, Office.id.in_(gone)).delete(synchronize_session="fetch")
    db.flush()
    return len(gone)

