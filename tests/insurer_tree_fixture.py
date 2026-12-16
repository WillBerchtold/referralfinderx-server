"""A small insurance tree for the insurance-list tests.

The same shape as the engine's `insurance-tree-<version>.json` ({version, nodes: [{id, parent_id, level, name,
insurer, line|null, kind, states[], official_ids}]}, parents first); invented insurer names only, no clinic data.
INSURERS are the insurer nodes, ENTRIES the line nodes (a clinic's options), BELOW a network and a product under one
line for the roll-up tests (seeded into a test database only; the vendored file has none yet). `write_reference`
writes a tree and its `.sha256` side file into a folder; `seed_reference` loads the rows into a test database the
way the real loader reads the file.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

VERSION = "2026-01-01.1"
DASH = " — "
NFP = "Northfield Health Plan"


def _node(id_, parent, level, name, insurer, line, kind, states):
    return {"id": id_, "parent_id": parent, "level": level, "name": name, "insurer": insurer, "line": line,
            "kind": kind, "states": list(states), "official_ids": {}}


INSURERS = [
    _node("ashcombe-health", None, "insurer", "Ashcombe Health", "Ashcombe Health", None, "carrier",
          ["OR", "WI"]),
    _node("bramblecote-health-plan", None, "insurer", "Bramblecote Health Plan", "Bramblecote Health Plan", None,
          "carrier", ["CA", "DC", "MD", "VA"]),
    _node("northfield-health-plan", None, "insurer", NFP, NFP, None, "carrier", ["WI"]),
    # A single-line program's line node holds the bare slug, so its insurer node is "<slug>.insurer".
    _node("tidewell-program.insurer", None, "insurer", "Tidewell Program", "Tidewell Program", None, "program", []),
]
ENTRIES = [
    _node("ashcombe-health.commercial", "ashcombe-health", "line", f"Ashcombe Health{DASH}Commercial",
          "Ashcombe Health", "Commercial", "carrier", ["OR", "WI"]),
    _node("ashcombe-health.medicare", "ashcombe-health", "line", f"Ashcombe Health{DASH}Medicare", "Ashcombe Health",
          "Medicare", "carrier", ["OR", "WI"]),
    _node("bramblecote-health-plan.commercial", "bramblecote-health-plan", "line",
          f"Bramblecote Health Plan{DASH}Commercial", "Bramblecote Health Plan", "Commercial", "carrier",
          ["CA", "DC", "MD", "VA"]),
    _node("northfield-health-plan.medicaid", "northfield-health-plan", "line", f"{NFP}{DASH}Medicaid", NFP,
          "Medicaid", "carrier", ["WI"]),
    _node("northfield-health-plan.duals", "northfield-health-plan", "line", f"{NFP}{DASH}Duals", NFP, "Duals",
          "carrier", ["WI"]),
    _node("tidewell-program", "tidewell-program.insurer", "line", "Tidewell Program", "Tidewell Program", None,
          "program", []),
]
BY_ID = {e["id"]: e for e in ENTRIES}
BELOW = [
    _node("ashcombe-health.commercial.open-access", "ashcombe-health.commercial", "network",
          "Ashcombe Open Access", "Ashcombe Health", "Commercial", "carrier", ["OR", "WI"]),
    _node("ashcombe-health.commercial.open-access.choice-pos", "ashcombe-health.commercial.open-access", "product",
          "Ashcombe Choice POS", "Ashcombe Health", "Commercial", "carrier", ["OR", "WI"]),
]


def nodes(entries=None) -> list[dict]:
    """The tree in file order: each insurer node, then its line nodes."""
    lines = list(ENTRIES if entries is None else entries)
    insurer_ids = {i["id"] for i in INSURERS}
    out = []
    for ins in INSURERS:
        out.append(dict(ins))
        out += [dict(e) for e in lines if e.get("parent_id") == ins["id"]]
    return out + [dict(e) for e in lines if e.get("parent_id") not in insurer_ids]   # a broken tree, for refusals


def document(version: str = VERSION, entries=None, nodes_=None) -> dict:
    return {"version": version, "nodes": list(nodes_ if nodes_ is not None else nodes(entries))}


def write_reference(folder: Path, version: str = VERSION, entries=None, *, nodes=None, side: bool = True) -> Path:
    """`insurance-tree-<version>.json` (+ `.sha256`) in `folder`; returns the json path. `entries` replaces the
    line nodes (under the fixture's insurers); `nodes` replaces the whole tree."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"insurance-tree-{version}.json"
    data = (json.dumps(document(version, entries, nodes), indent=1, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(data)
    if side:
        Path(str(path) + ".sha256").write_text(f"{hashlib.sha256(data).hexdigest()}  {path.name}\n",
                                               encoding="utf-8")
    return path


def sha256_of(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _add(db, rows) -> None:
    from app.models import InsuranceNode

    for n in rows:
        db.add(InsuranceNode(id=n["id"], parent_id=n["parent_id"], level=n["level"], name=n["name"],
                             insurer=n["insurer"], line=n["line"], kind=n["kind"], states=list(n["states"]),
                             official_ids=dict(n["official_ids"])))
        db.flush()


def seed_reference(db, entries=None, version: str = VERSION) -> None:
    """The tree's rows in a test database (the migration's load, without the file)."""
    from app.models import InsurerReference

    _add(db, nodes(entries))
    db.add(InsurerReference(version=version, sha256="0" * 64))
    db.commit()


def seed_tree_below(db) -> None:
    """The network and product nodes under the first insurer's commercial line (after seed_reference)."""
    _add(db, BELOW)
    db.commit()
