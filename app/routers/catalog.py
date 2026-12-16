"""Catalog admin: insurance plans, custom columns, location mapping. Every
mutation is steward+.

The three list endpoints are `require_role(Role.lite)` -- i.e. any signed-in
account. They are not an admin surface: they populate the Search page's filter
dropdowns, so gating them at staff would hand a Lite user a search form with
three empty selects and no error to explain it. They read `Role.lite` rather
than `get_current_user` so the intent survives the next role being added."""
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import add_result, geo_filter, touch
from ..auth import require_role
from ..db import get_db
from ..geo_legacy import legacy_to_typed
from ..models import (
    CustomColumn, InsurancePlan, InsuranceStatusSource, LocationMapping, Office, OfficeCustomValue,
    OfficeInsuranceStatus, Role, Town, User,
)
from ..schemas import (
    CustomColumnCreate, CustomColumnOut, InsurancePlanCreate, InsurancePlanOut, InsurancePlanRename,
    LocationOptionOut, PlacesOut,
)
from ..snapshots import create_snapshot

router = APIRouter(prefix="/catalog", tags=["catalog"])

# A rename onto a name another plan in the clinic already holds would hit
# uq_insurance_plan_org_name, and a delete of a plan a prior-auth link still
# names would hit its foreign key. Both answer a refusal instead of a 500: one
# fixed sentence each, never echoing the typed name.
PLAN_NAME_TAKEN = "Another insurance plan in this clinic already has that name."
PLAN_IN_USE = ("This insurance plan is still linked to prior-authorization records, "
               "so it cannot be removed. Remove those links first.")

# The three create routes answer a duplicate (same name in the same clinic)
# with the stored row, a new name with the new row; same body shape both ways.
# A 409 here reads to a web scanner such as OWASP ZAP as SQL injection (two
# probe variants answering the same 409 body) or path traversal (a "does not
# exist" probe getting a non-2xx). Every body carries the row's own id, so two
# different names never answer the same body. Both answers are 201, since a
# scanner compares a replay's status with the first create's;
# `X-Add-Result: created | existing` tells them apart (app/add_result.py).


def _existing(response: Response, row):
    return add_result.existing(response, row)


def _add_or_existing(db: Session, response: Response, row, find):
    """Store `row` (201, `created`). Two identical creates at the same moment
    can both pass the duplicate check; the second insert then hits the clinic's
    unique constraint. That loser answers like any duplicate -- the stored row
    (201, `existing`), found by the same `find` -- instead of a 500. Any other integrity
    error (no stored match) is re-raised unchanged."""
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        exists = find()
        if exists is None:
            raise
        return _existing(response, exists)
    db.refresh(row)
    return add_result.created(response, row)


# ─── Insurance plans ─────────────────────────────────────────────────────
#
# A clinic's options are the LINE nodes of the insurance tree
# (insurance_nodes); an insurer, network or product node is never an option.
# A plan added from the list carries the reference's display name exactly, so
# office answers, filters and saved searches stay keyed by plan NAME. Nothing
# is deleted: a removed plan is hidden -- left out of every clinic read (this
# list for lite and staff, office answers, roll-ups, filter counts) with its
# rows kept. The older free-text calls still answer: a typed name equal to a
# reference name adds from the list, any other new name is refused; a rename
# is gone (410); DELETE hides.

from fastapi import Query  # noqa: E402
from sqlalchemy.orm import joinedload  # noqa: E402

from .. import insurer_reference as _insurer_reference  # noqa: E402
from .. import teams_access as _teams_access  # noqa: E402
from ..models import InsuranceNode  # noqa: E402
from ..schemas import InsurerOptionOut  # noqa: E402

PICK_FROM_LIST = "Reload the page to pick from the list."


def _plan_out(plan: InsurancePlan) -> dict:
    ref = plan.insurance_node
    return {"id": plan.id, "name": plan.name, "sort_order": plan.sort_order or 0,
            "insurer": ref.insurer if ref is not None else None, "line": ref.line if ref is not None else None,
            "ref_id": plan.insurance_node_id, "hidden": bool(plan.hidden),
            "from_list": plan.insurance_node_id is not None}


def _line_nodes(db: Session):
    """The tree's line nodes: the only nodes a clinic's plan can be."""
    return db.query(InsuranceNode).filter(InsuranceNode.level == "line")


def _org_plan(db: Session, org_id: str, plan_id: int) -> InsurancePlan:
    plan = db.query(InsurancePlan).filter(InsurancePlan.id == plan_id, InsurancePlan.org_id == org_id).first()
    if plan is None:
        raise HTTPException(404, "Insurance plan not found")
    return plan


def _org_states(db: Session, org_id: str) -> set[str]:
    """The two-letter states of the clinic's open offices' towns (the "in-state first" order)."""
    rows = (db.query(Town.state).join(Office, Office.town_id == Town.id)
            .filter(Office.org_id == org_id, Town.org_id == org_id, Office.is_closed.is_(False)).distinct().all())
    return {(state or "").strip().upper() for (state,) in rows if (state or "").strip()}


@router.get("/insurance-plans", response_model=list[InsurancePlanOut])
def list_insurance_plans(
    all_plans: bool = Query(False, alias="all"),
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite)),
):
    """Visible plans; a steward or owner asking `?all=1` also gets the hidden ones (lite and staff never do)."""
    query = db.query(InsurancePlan).options(joinedload(InsurancePlan.insurance_node)).filter(
        InsurancePlan.org_id == user.org_id)
    if not (all_plans and _teams_access.role_at_least(db, user, Role.steward)):
        query = query.filter(InsurancePlan.hidden.is_(False))
    return [_plan_out(p) for p in query.order_by(InsurancePlan.sort_order, InsurancePlan.name).all()]


@router.get("/insurers", response_model=list[InsurerOptionOut])
def list_insurers(db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    """The insurer x line options (the tree's line nodes), insurers selling in the clinic's office states first."""
    rows = [{"ref_id": r.id, "insurer": r.insurer, "line": r.line, "name": r.name, "states": list(r.states or [])}
            for r in _line_nodes(db).all()]
    return _insurer_reference.in_state_first(rows, _org_states(db, user.org_id))


def _add_from_list(db: Session, response: Response, user: User, ref: InsuranceNode):
    """The clinic's plan for `ref`: its own (201 existing; shown again if hidden), a plan of the same name typed
    before the lists (linked to `ref`, 201 existing), or a new one (201 created)."""
    def find():
        return db.query(InsurancePlan).filter(
            InsurancePlan.org_id == user.org_id, InsurancePlan.insurance_node_id == ref.id).first()

    plan = find()
    if plan is None:
        plan = db.query(InsurancePlan).filter(
            InsurancePlan.org_id == user.org_id, InsurancePlan.name == ref.name).first()
        if plan is not None and plan.insurance_node_id is not None:
            # The name is held by another line's plan (never two lines under one name).
            raise HTTPException(409, PLAN_NAME_TAKEN)
        if plan is not None:
            plan.insurance_node_id = ref.id
    if plan is not None:
        if plan.hidden:
            create_snapshot(db, user.org_id, "show_insurance_plan", plan.name, user.id)
            plan.hidden = False
        db.commit()
        db.refresh(plan)
        add_result.existing(response, plan)
        return _plan_out(plan)
    row = InsurancePlan(org_id=user.org_id, name=ref.name, insurance_node_id=ref.id,
                        added_at=datetime.now(timezone.utc))
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # Two adds of one line at the same moment: the loser answers with the stored row.
        db.rollback()
        exists = find()
        if exists is None:
            raise
        add_result.existing(response, exists)
        return _plan_out(exists)
    db.refresh(row)
    add_result.created(response, row)
    return _plan_out(row)


@router.post(
    "/insurance-plans", response_model=InsurancePlanOut, status_code=201,
    responses=add_result.RESPONSES,
)
def add_insurance_plan(
    body: InsurancePlanCreate, response: Response,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    touch.refuse_core_write(db, user.org_id)
    if body.ref_id is not None:
        ref = _line_nodes(db).filter(InsuranceNode.id == body.ref_id).first()
        if ref is None:
            raise HTTPException(409, PICK_FROM_LIST)
        return _add_from_list(db, response, user, ref)
    # The older free-text call: a name the clinic already holds answers with it.
    exists = db.query(InsurancePlan).filter(
        InsurancePlan.org_id == user.org_id, InsurancePlan.name == body.name).first()
    if exists is not None and not exists.hidden:
        add_result.existing(response, exists)
        return _plan_out(exists)
    # A hidden plan is never answered as added while it stays hidden. A reference name goes through
    # the list's add (which shows it, with an undo point); a hidden typed plan is not on the list.
    ref = _line_nodes(db).filter(InsuranceNode.name == body.name).first()
    if ref is None:
        raise HTTPException(409, PICK_FROM_LIST)
    return _add_from_list(db, response, user, ref)


@router.patch("/insurance-plans/{plan_id}", response_model=InsurancePlanOut)
def rename_insurance_plan(
    plan_id: int, body: InsurancePlanRename,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """`{hidden}` hides or shows the plan (an undo point first; office statuses are kept either way). A rename
    (`{new_name}`, the older call) is gone: a plan's name is the reference's."""
    touch.refuse_core_write(db, user.org_id)
    plan = _org_plan(db, user.org_id, plan_id)
    if body.new_name is not None:
        raise HTTPException(410, PICK_FROM_LIST)
    if bool(plan.hidden) != body.hidden:
        create_snapshot(db, user.org_id, "hide_insurance_plan" if body.hidden else "show_insurance_plan",
                        plan.name, user.id)
        plan.hidden = body.hidden
        db.commit()
        db.refresh(plan)
    return _plan_out(plan)


# ─── Custom columns ──────────────────────────────────────────────────────

@router.get("/custom-columns", response_model=list[CustomColumnOut])
def list_custom_columns(db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    return db.query(CustomColumn).filter(CustomColumn.org_id == user.org_id).all()


@router.post(
    "/custom-columns", response_model=CustomColumnOut, status_code=201,
    responses=add_result.RESPONSES,
)
def add_custom_column(
    body: CustomColumnCreate, response: Response,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    touch.refuse_core_write(db, user.org_id)

    def find():
        return db.query(CustomColumn).filter(
            CustomColumn.org_id == user.org_id, CustomColumn.name == body.name
        ).first()
    exists = find()
    if exists:
        return _existing(response, exists)
    return _add_or_existing(db, response, CustomColumn(org_id=user.org_id, name=body.name), find)


@router.delete("/custom-columns/{column_id}", status_code=204)
def remove_custom_column(
    column_id: int, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Takes no snapshot: its cascade deletes every office's value for this
    column, permanently -- there is no Undo path back to it. The touch stamp
    follows what the route changes, never whether it snapshots."""
    touch.refuse_core_write(db, user.org_id)
    col = db.query(CustomColumn).filter(CustomColumn.id == column_id, CustomColumn.org_id == user.org_id).first()
    if col is None:
        raise HTTPException(404, "Custom column not found")
    office_ids = [
        oid for (oid,) in db.query(OfficeCustomValue.office_id).filter(
            OfficeCustomValue.column_id == col.id
        ).all()
    ]
    touch_key = f"custom:{col.id}"
    at = datetime.now(timezone.utc)
    db.delete(col)  # cascades via FK on office_custom_values
    touch.stamp_rows(db, Office, user.org_id, office_ids, touch_key, user, at=at)
    db.commit()


# ─── Location mapping (town -> region) ───────────────────────────────────

@router.get("/locations", response_model=list[LocationOptionOut])
def list_locations(db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    mappings = db.query(LocationMapping).filter(LocationMapping.org_id == user.org_id).order_by(
        LocationMapping.region, LocationMapping.town
    ).all()
    # One more read, of this org's own towns, for `town_id` (see
    # LocationOptionOut): an ambiguous name maps to no id rather than a guess.
    town_ids: dict[str, list[int]] = {}
    for tid, tname in db.query(Town.id, Town.name).filter(Town.org_id == user.org_id, Town.is_active.is_(True)):
        town_ids.setdefault(tname.lower(), []).append(tid)
    rows = []
    for m in mappings:
        ids = town_ids.get(m.town.lower(), [])
        rows.append({"id": m.id, "town": m.town, "region": m.region, "town_id": ids[0] if len(ids) == 1 else None})
    return rows


@router.get("/places", response_model=PlacesOut)
def list_places(
    legacy: list[str] = Query(default=[]),
    scope: Literal["clinic", "reference"] = Query(default="clinic"),
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite)),
):
    """The typed location options of the caller's org (app/geo_filter.py): towns with offices,
    their counties, the places its offices carry and its areas, each with the offices picking it opens. `legacy`
    (repeatable) asks how old option texts map (app/geo_legacy.py). Lite and up, as GET /catalog/locations.
    `scope=reference` is the forms' town list instead: every official town (and the places a person picks) of the
    states the org has towns or offices in, so a new office can be filed in a town the clinic does not use yet;
    with those states' counties (a town's county_id names one); the same shape, count 0 where the org has no
    office; no areas."""
    if len(legacy) > geo_filter.MAX_LEGACY or any(len(t) > geo_filter.MAX_LEGACY_LENGTH for t in legacy):
        raise HTTPException(400, geo_filter.BAD_LEGACY)
    options = (geo_filter.reference_options(db, user.org_id) if scope == "reference"
               else geo_filter.place_options(db, user.org_id))
    return {
        "options": options,
        "legacy": {text: legacy_to_typed(db, user.org_id, text) for text in legacy},
    }
