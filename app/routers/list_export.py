"""A Master downloads the clinic's whole list as a spreadsheet the list import can load again (app/list_export.py).
Master only, own organization only: the route takes no organization and no filter.

    POST /list-export          every open office, as CSV
"""
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import audit, list_export
from ..auth import require_role
from ..db import get_db
from ..models import Role, User

router = APIRouter(tags=["list-export"])

EXPORT_EVENT = "directory.list_exported"
FILE_NAME = "referralfinderx-offices.csv"


@router.post("/list-export")
def export_list(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    """The clinic's list as a CSV file. A POST, like POST /logs/export: it writes its own `directory.list_exported`
    audit row (counts only), committed before the first byte is sent."""
    export = list_export.Export(db, user.org_id)
    audit.record(db, user, EXPORT_EVENT, offices=len(export.office_ids), plans=len(export.plans))
    db.commit()
    return StreamingResponse(export.chunks(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{FILE_NAME}"'})
