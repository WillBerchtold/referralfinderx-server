"""The map's fixtures.

- `load_sample(db, org)`: the invented sample directory (`sample-data/`, the web app's own sample: 528 made-up
  offices, 480 in twelve cities and 48 hand-written ones in Wisconsin and Oregon, every street number outside its
  street's real range, each with a map point) added to
  `org` through the seed path (`app/sources/seed.py`, a `FileSource` on that folder), as a server would seed it,
  with the sample's town centers (`sample-data/town-centers.json`, Census internal points of towns, public domain)
  loaded into `town_centers`. Ids are the database's own; the sample's `ref` is kept in `offices.source_ref`.
- `make_example_org(db, n=500)`: a fictional organization of `n` offices for speed and paging. Every name is made up,
  every website is under `.example`, every tenth office has no point and every twenty-fifth is closed. Points are
  random (a seeded generator) inside a box, not offices.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

from sqlalchemy import insert

from app import town_centers
from app.models import Office, Organization, Role, User
from app.sources import FileSource
from app.sources.seed import seed

SAMPLE = Path(__file__).resolve().parent.parent / "sample-data"

EXAMPLE_SLUG = "map-example-clinic"
EXAMPLE_DOMAIN = "map-example.example"
# The box the example points fall in (west, south, east, north).
EXAMPLE_BOX = (-71.9, 41.3, -70.9, 42.5)
_FICTIONAL = ("Alder", "Birchwood", "Cobble", "Dunmore", "Elmstead", "Fernhill", "Glenrock", "Hollis", "Ivybrook",
              "Juniper")
_KINDS = ("Cardiology", "Dermatology", "Endocrinology", "Gastroenterology", "Neurology", "Orthopedics", "Podiatry",
          "Pulmonology", "Rheumatology", "Urology")


def sample_records() -> list[dict]:
    """The sample directory's office records, as the file holds them."""
    return json.loads((SAMPLE / "offices.json").read_text(encoding="utf-8"))["offices"]


def sample_town_centers() -> dict:
    """{"<Town>, <ST>" or "<Town>": {"geoid", "lat", "lon"}}, as sample-data/town-centers.json holds them."""
    return json.loads((SAMPLE / "town-centers.json").read_text(encoding="utf-8"))["towns"]


def sample_town_center(record: dict):
    """The town center the map gives `record`'s town ({"geoid", "lat", "lon"}), or None for a town with none (a
    neighborhood or village with no Census place of its own). A key with no state is the town of the state its
    GEOID starts with."""
    centers = sample_town_centers()
    found = centers.get(f"{record['town']}, {record['state']}")
    if found is None:
        found = centers.get(record["town"])
        if found is not None and town_centers.STATE_BY_FIPS.get(found["geoid"][:2]) != record["state"]:
            found = None
    return found


def load_sample(db, org) -> dict:
    """The sample's offices into `org` (the seed path) and its town centers into `town_centers`. Returns
    {"report": the seed's report, "by_ref": {ref: office id}, "placed": [office ids], "unplaced": [office ids]}
    for the organization's whole directory (its own offices included)."""
    town_centers.load(db, town_centers.read_file(SAMPLE / "town-centers.json"), apply=True)
    report = seed(db, org, FileSource(SAMPLE), apply=True)
    rows = db.query(Office.id, Office.source_ref, Office.lat).filter(Office.org_id == org.id) \
        .order_by(Office.id).all()
    return {
        "report": report,
        "by_ref": {r.source_ref: r.id for r in rows if r.source_ref},
        "placed": [r.id for r in rows if r.lat is not None],
        "unplaced": [r.id for r in rows if r.lat is None],
    }


def make_example_org(db, *, n: int = 500, slug: str = EXAMPLE_SLUG, map_view: bool = True) -> dict:
    """A fictional organization with one account at every role and `n` offices. Returns {"org", "users", "ids"}."""
    org = Organization(name="Map Example Clinic", slug=slug, map_view=map_view)
    db.add(org)
    db.flush()
    users = {
        role: User(org_id=org.id, username=f"{slug}-{role}", email=f"{role}@{slug}.{EXAMPLE_DOMAIN}",
                   auth_email=f"{role}@{slug}.{EXAMPLE_DOMAIN}", role=Role(role))
        for role in ("lite", "staff", "steward", "owner")
    }
    db.add_all(users.values())
    db.flush()
    rng = random.Random(500)
    west, south, east, north = EXAMPLE_BOX
    rows = []
    for i in range(1, n + 1):
        placed = i % 10 != 0
        rows.append({
            "org_id": org.id,
            "provider_name": f"{_FICTIONAL[i % len(_FICTIONAL)]} {_KINDS[(i // 10) % len(_KINDS)]} Office {i:03d}",
            "specialty": _KINDS[(i // 10) % len(_KINDS)],
            "location": "",
            "website": f"https://office-{i:03d}.{EXAMPLE_DOMAIN}",
            "lat": round(rng.uniform(south, north), 6) if placed else None,
            "lon": round(rng.uniform(west, east), 6) if placed else None,
            "is_closed": i % 25 == 0,
        })
    db.execute(insert(Office), rows)
    db.commit()
    ids = [r.id for r in db.query(Office.id).filter(Office.org_id == org.id).order_by(Office.id)]
    return {"org": org, "users": users, "ids": ids}
