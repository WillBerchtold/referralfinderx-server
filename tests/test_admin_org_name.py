"""A clinic's name changes only through `python -m app.admin org name`: a dry run by default, recorded in the clinic's
Logs, and the short name every other command finds the clinic by stays."""
from __future__ import annotations

import io

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.admin import cli, org_name
from app.models import Organization, Role, UsageEvent, User


def _admin(url: str, *argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_org_name_command(tmp_path):
    url = f"sqlite:///{tmp_path / 'name.db'}"
    assert _admin(url, "db", "upgrade")[0] == 0
    with Session(create_engine(url)) as db:
        db.add(Organization(name="Eastside Community Health", slug="eastside-health", kind="tenant"))
        db.commit()
        argv = ("org", "name", "--org", "eastside-health", "--name", "Harbor  Community Health")

        code, out, _ = _admin(url, *argv)
        assert code == 0 and "would become Harbor Community Health" in out and "Dry run: nothing changed" in out
        assert db.scalars(select(Organization.name).where(Organization.slug == "eastside-health")).one().startswith("East")

        code, out, _ = _admin(url, *argv, "--apply")
        assert code == 0 and "is now Harbor Community Health (it was Eastside Community Health)" in out
        code, out, _ = _admin(url, *argv, "--apply")
        assert code == 0 and "Nothing to change" in out
        db.expire_all()
        org = db.scalars(select(Organization).where(Organization.slug == "eastside-health")).one()
        assert org.name == "Harbor Community Health"
        row = db.scalars(select(UsageEvent).where(UsageEvent.event_type == org_name.EVENT)).one()
        assert row.org_id == org.id and row.details["previous"] == "Eastside Community Health"
        assert db.get(User, row.user_id).role != Role.owner  # the clinic's system account, no person

        for refused, why in ((("--org", "harbor-health", "--name", "Harbor"), "There is no clinic"),
                             (("--org", "eastside-health", "--name", "  "), "--name is required"),
                             (("--org", "eastside-health", "--name", "Harbor DOB 01/02/1990"), "patient details")):
            code, _, err = _admin(url, "org", "name", *refused, "--apply")
            assert code == 2 and why in err, err
