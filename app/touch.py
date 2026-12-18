"""Touch marking: the one owner of `touched_at`/`touched_fields`.

The rule: every human write to a directory row in a clinic
stamps exactly the fields whose stored value that request changed. A pipeline
write (the directory source seed, the daily phi_sweep) never stamps.

"""
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

CORE_WRITE_REFUSAL = "The shared catalog is not edited here."

# One key per fact. Kept as plain module-level sets so a test can
# read them. A column an office write can change gets a key here, so the
# write can stamp it.
OFFICE_KEYS = {
    "provider_name", "specialty", "specialties", "subspecialty", "location", "region",
    "phone", "fax", "new_patients", "pedi", "spanish", "booking_delay", "notes", "website",
    "address_line", "postal_code", "site_label",
    "is_closed",
    "providers", "tags", "contact_lines",
    "age_ranges", "age_ranges_office_wide",
}

PRACTICE_KEYS = {"name", "website", "specialty", "specialties", "tags", "contact_lines"}

PROVIDER_KEYS = {
    "full_name", "first_name", "last_name", "credentials", "npi", "npi_matched_at",
    "npi_source", "bio_url",
    "specialty", "specialties", "tags", "affiliations", "licenses", "age_ranges",
}

GROUP_KEYS = {
    "name", "legal_name", "kind", "website", "npi", "business_record_id",
    "business_record_state", "tags", "aliases",
}

FACILITY_KEYS = {
    "name", "kind", "address_line", "state", "postal_code", "website", "npi",
    "tags", "town",
}

CONTACT_LINE_KEYS = {"label", "phone", "fax", "source_url", "source_class", "retrieved_at"}
PROVIDER_LICENSE_KEYS = {"state", "number", "status", "checked_at", "source_url", "source_class"}
PROVIDER_AFFILIATION_KEYS = {"kind", "name", "source_url", "source_class", "retrieved_at"}

# The vocabulary a bare `stamp(row, field, ...)` accepts, by the row's table
# name. Insurance and custom values are keyed by id, not name (a rename must
# not go stale), so the literal key isn't in these sets -- `_valid_key` below
# accepts the `insurance:<id>` / `custom:<id>` shape for offices instead.
_KEYS_BY_TABLE = {
    "offices": OFFICE_KEYS,
    "practices": PRACTICE_KEYS,
    "providers": PROVIDER_KEYS,
    "directory_groups": GROUP_KEYS,
    "facilities": FACILITY_KEYS,
    "contact_lines": CONTACT_LINE_KEYS,
    "provider_licenses": PROVIDER_LICENSE_KEYS,
    "provider_affiliations": PROVIDER_AFFILIATION_KEYS,
}


def _valid_key(row, field: str) -> bool:
    table = getattr(row.__class__, "__tablename__", None)
    keys = _KEYS_BY_TABLE.get(table)
    if keys is None:
        return True  # an unrecognized table has no declared vocabulary to check against
    if field in keys:
        return True
    # `insurance_node:<node id>` marks an office's own answer on an insurer, network or product.
    if table == "offices" and field.startswith(("insurance:", "insurance_node:", "custom:")):
        return True
    return False


def refuse_core_write(db: Session, org_id: str) -> None:
    """409 when `org_id` names the one core organization.

    Every directory write route calls this first: before
    `phi_guard.check_fields`, and before `create_snapshot`, which itself
    writes. One sentence, from one constant, across the whole app.
    """
    from .models import Organization  # local import: avoids a cycle at module load

    org = db.query(Organization.kind).filter(Organization.id == org_id).first()
    if org is not None and org[0] == "core":
        raise HTTPException(409, CORE_WRITE_REFUSAL)


def now() -> datetime:
    """UTC now. A route calls this once and passes `at` down, so every stamp
    a single request writes shares one timestamp."""
    return datetime.now(timezone.utc)


def stamp(row, field: str, at: datetime | None = None) -> bool:
    """The bare stamp: sets `field` in `row.touched_fields` only when the key
    is absent, so the first-edit time is kept. Never runs the hook. Returns
    whether the key was added.

    Always reassigns the dict -- `touched_fields` has no mutation tracking
    (a plain JSON column), so `row.touched_fields[k] = v` would be silently
    lost.
    """
    if not _valid_key(row, field):
        raise ValueError(f"{field!r} is not a touch key for {row.__class__.__name__}")
    at = at or now()
    current = row.touched_fields or {}
    if field in current:
        return False
    row.touched_fields = {**current, field: at.isoformat()}
    if row.touched_at is None:
        row.touched_at = at
    return True


def mark_touched(
    db: Session, row, field: str, user, previous=None, *, at: datetime | None = None, **hook,
) -> bool:
    """`stamp` the key. Returns whether the key was added. `user`, `previous` and
    `hook` are accepted so every caller keeps its shape; nothing reads them."""
    return stamp(row, field, at=at)


def mark_changed(
    db: Session, row, before: Mapping[str, object], after: Mapping[str, object], user,
    *, at: datetime,
) -> list[str]:
    """`mark_touched(db, row, key, user, before[key], at=at)` for each key
    whose value in `after` differs from `before`."""
    changed = []
    for key, new_value in after.items():
        old_value = before.get(key)
        if old_value != new_value:
            mark_touched(db, row, key, user, old_value, at=at)
            changed.append(key)
    return changed


def stamp_rows(
    db: Session, model, org_id: str, ids: Iterable[int], field: str, user, *, at: datetime,
) -> int:
    """Bulk catalog paths: a specialty/subspecialty rename, delete or merge
    that updates many offices with one `UPDATE ... synchronize_session=False`.

    The caller selects the affected ids with the same filter the bulk UPDATE
    used, *before* running it (this function does not filter again). Because
    a snapshot is usually taken first (`build_snapshot_payload` loads every
    office of the organization into the session), a plain query here would
    hand back those same pre-update objects. So the session is flushed first
    -- so no pending change on a loaded row is lost -- then each chunk is
    loaded with `populate_existing()`, which overwrites the loaded state from
    the database, so the hook and every later read in this transaction see
    the post-update values.
    """
    ids = list(ids)
    if not ids:
        return 0
    db.flush()
    n = 0
    chunk_size = 500
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start:start + chunk_size]
        rows = (
            db.query(model)
            .populate_existing()
            .filter(model.org_id == org_id, model.id.in_(chunk))
            .all()
        )
        for row in rows:
            stamp(row, field, at=at)
            n += 1
    return n


def restore_stamps(row, saved: Mapping | None, keys: Iterable[str]) -> None:
    """Undo's own writer: put back `row.touched_fields`'
    state for exactly `keys`, from `saved` (a snapshot's stamp entry for this
    row, or None when the snapshot has none for it).

    A key present in `saved` gets its old time back; a key in `keys` but
    absent from `saved` is removed (the edit the snapshot predates never
    happened, as far as the stamp is concerned). Every other key on the row
    -- one Undo does not cover -- is left untouched. `touched_at` becomes the
    earliest remaining stamp, or null when none remain.
    """
    saved_fields = (saved or {}).get("touched_fields") or {}
    current = dict(row.touched_fields or {})
    for key in keys:
        if key in saved_fields:
            current[key] = saved_fields[key]
        else:
            current.pop(key, None)
    row.touched_fields = current
    if current:
        row.touched_at = min(datetime.fromisoformat(v) for v in current.values())
    else:
        row.touched_at = None
