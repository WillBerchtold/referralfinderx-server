from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit, phi, touch
from .. import snapshots as snapshot_store
from ..auth import require_role
from ..db import get_db
from ..models import Role, Snapshot, User
from ..snapshots import check_restorable, create_snapshot, restore_snapshot
from ..unique_clash import is_unique_violation, unique_keys_of

router = APIRouter(prefix="/snapshots", tags=["snapshots"])

# The catalog and link tables a restore rewrites (app/snapshots.py): their unique keys.
RESTORE_KEYS = unique_keys_of(
    "insurance_plans", "custom_columns", "location_mappings", "specialties", "subspecialties", "tags",
    "office_specialties", "practice_specialties", "provider_specialties", "subspecialty_specialties",
    "office_subspecialties", "office_insurance_status", "office_custom_values", "office_tags", "age_ranges",
    # A version-2 restore rewrites the clinic's areas.
    "regions", "region_towns",
) + (
    # Name indexes a deployed database may carry (lower(name) per org) on the two catalog tables the restore
    # re-INSERTs; the models do not declare them. The restore never writes regions, users,
    # organizations or field_sources, and only UPDATEs offices/practices/providers (never core_source_id), so
    # their uq_*_org_core_source, uq_regions_org_name, uq_users_one_support_per_org, uq_organizations_access_code
    # and uq_field_sources_office_field stay out; main.py's generic 23505 backstop covers them.
    "uq_specialties_org_name", "uq_subspecialties_org_name",
    # The one-row-per-name index on regions (a restore rewrites areas).
    "uq_regions_org_name",
)
RESTORE_CLASH = "Another change landed during the restore. Try again."


@router.get("")
def list_snapshots(db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    # The listed columns only, never `payload`: each snapshot holds a copy of
    # the directory (~145 KB at 900 offices), and loading every one to list
    # them can triple the API's memory under load.
    rows = (
        db.query(Snapshot.id, Snapshot.action, Snapshot.description,
                 Snapshot.created_by, Snapshot.created_at)
        .filter(Snapshot.org_id == user.org_id)
        .order_by(Snapshot.created_at.desc())
        .all()
    )
    return [
        {"id": s.id, "action": s.action, "description": s.description,
         "created_by": s.created_by, "created_at": s.created_at}
        for s in rows
    ]


def _masked_payload(payload: dict) -> dict:
    """The snapshot's payload with any custom-column value that now looks like
    patient information replaced by "" in the response only -- the stored row
    is untouched. A pre-restore safety snapshot is taken every time a Master
    restores an older one (see `restore`), so this response is reachable for a
    snapshot nobody has restored yet; masking it here means a match sits in
    the database at rest but is never displayed."""
    values = payload.get("office_custom_values")
    if not values:
        return payload
    masked = [
        dict(row, value="") if phi.detect(row.get("value") or "") else row
        for row in values
    ]
    return dict(payload, office_custom_values=masked)


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    snap = db.query(Snapshot).filter(Snapshot.id == snapshot_id, Snapshot.org_id == user.org_id).first()
    if snap is None:
        raise HTTPException(404, "Snapshot not found")
    return {"id": snap.id, "action": snap.action, "description": snap.description,
            "created_at": snap.created_at, "payload": _masked_payload(snap.payload)}


@router.post("/{snapshot_id}/restore")
def restore(snapshot_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    """Master role only: this is the most powerful action in the system. A safety
    snapshot of the CURRENT state is taken first, so the restore itself can
    always be undone."""
    # The clinic's list lock, first -- before the safety snapshot, whose clean-up deletes the
    # clinic's expired snapshots. The catalog routes take the lock and then snapshot, so a restore that snapshotted
    # first and locked second could deadlock with them. `restore_snapshot` takes it again (per transaction: harmless).
    snapshot_store.lock_clinic_list(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    snap = db.query(Snapshot).filter(Snapshot.id == snapshot_id, Snapshot.org_id == user.org_id).first()
    if snap is None:
        raise HTTPException(404, "Snapshot not found")
    # An old town-mapping undo point is refused before the safety snapshot writes anything.
    check_restorable(snap)
    safety = create_snapshot(db, user.org_id, "pre_restore_safety", f"Before restoring {snapshot_id}", user.id)
    try:
        restore_snapshot(db, user.org_id, snap, user)
        audit.record(db, user, "snapshot.restored",
                     snapshot_id=snapshot_id, safety_snapshot_id=safety.id)
        db.commit()
    except IntegrityError as exc:
        # A second restore at once, or a catalog add landing mid-restore, meets
        # a catalog key the restore recreates. Nothing is kept (the safety
        # snapshot included); a 409 the caller can retry, not a 500. Any other integrity error still raises.
        db.rollback()
        if not is_unique_violation(exc, RESTORE_KEYS):
            raise
        raise HTTPException(409, RESTORE_CLASH) from None
    return {"restored_from": snapshot_id, "safety_snapshot_id": safety.id}
