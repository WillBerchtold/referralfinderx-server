"""The vendored insurance lists, read once and checksum verified. There are two, and a database holds one:

    app/data/insurance/insurance-tree-us-2026.4.json  (+ .sha256)  the "us" list, for a real clinic
    app/data/insurance/insurance-tree-sample.1.json   (+ .sha256)  the "sample" list, for the sample directory

The "us" list is built from public CMS and Medicaid.gov files by tools/build_insurers.py (its sources and
checksums are in the file): U.S. insurers with their lines and the states where each sells a line, Medicare, each
state's Medicaid program, TRICARE, VA health care and Self-pay, plus `other_names` (short forms people type, such
as "UHC" or "BCBS RI"). It says which insurers exist, never who accepts them, and lists no individual plan
products.

The "sample" tree is invented: five made-up insurers (Ashcombe Health, Bramblecote Health Plan, Northfield Health
Plan, Tarnwell Health, Upland Crest Health) plus the Medicare and Medicaid programs, the insurers the sample
directory (`sample-data/`) answers for. A deployment replaces it with its own tree of the same shape.

Nodes {id, parent_id, level, name, insurer, line|null, kind, states[], official_ids}, parents first: `level` insurer |
line | network | product; an insurer node has no parent, any other node's parent is a level above it, and a line
node's parent is an insurer node. `id` is a stable slug, never reused. A LINE node is a clinic option: `line` one of
LINES or null for a single-line program, `name` the display name a clinic's plan carries exactly (office answers
stay keyed by plan name), `kind` carrier | program. The shipped file holds 7 insurer nodes and 16 line nodes; it
has no network or product nodes.

`successors` (optional) maps an id an earlier version had to the id of this version that took its place (an insurer
renamed or merged); `db upgrade-reference` moves a clinic's plan along it.

The file is refused (ChecksumMismatch) when its sha256 is not the first word of its .sha256 side file, when it has no
side file, when its inner "version" is not the version in its name, when it is the pinned version and its sha256 is
not PINNED_SHA256, or when a node is outside the contract (an unknown level, line or kind, an id twice, a name twice
on one level, a parent missing, later in the file or not a level above): a rebuilt file cannot stand in for the
reviewed one without a code change here.

`python -m app.admin db load-reference` loads these rows into `insurance_nodes` (+ `insurer_reference`); the routes
read that table, never this file.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

INSURANCE_DIR = Path(__file__).resolve().parent / "data" / "insurance"
PINNED_VERSION = "sample.1"
PINNED_SHA256 = "3107e39f82e466603ff05915e42f35640058eb9c9b34744e97d9905aed863bab"
FILE_PREFIX = "insurance-tree-"
REFERENCE_FILE = INSURANCE_DIR / f"{FILE_PREFIX}{PINNED_VERSION}.json"
# The lists this code carries: list name -> (version, sha256). A database never moves from one list to the other
# (list_of says which list a loaded version belongs to).
LISTS = {
    "sample": (PINNED_VERSION, PINNED_SHA256),
    "us": ("us-2026.4", "1690ec52eaa4e0a17d5aa5af74540a013038322a793e0879c9ec7f1557217ae1"),
}


def list_of(version: str) -> str:
    """The list a version belongs to: "us-2026.4" -> "us"; any other version ("sample.1", or a deployment's own
    tree of the sample's shape) -> "sample"."""
    return "us" if (version or "").startswith("us-") else "sample"


def file_of(list_name: str) -> Path:
    """The vendored file of a list ("sample" or "us")."""
    if list_name not in LISTS:
        raise KeyError(f"no insurance list named {list_name!r}; there are: {', '.join(LISTS)}")
    return INSURANCE_DIR / f"{FILE_PREFIX}{LISTS[list_name][0]}.json"

FIELDS = ("id", "parent_id", "level", "name", "insurer", "line", "kind", "states", "official_ids")
LEVELS = ("insurer", "line", "network", "product")
LINES = ("Commercial", "Medicaid", "Medicare", "Duals")
KINDS = ("carrier", "program")
_LINE_ORDER = {line: i for i, line in enumerate(LINES)}


class ChecksumMismatch(Exception):
    """The reference file is not the file its .sha256 names (or its name, the pin, or the contract): refused."""


def side_file(path: Path) -> Path | None:
    """The checksum beside `path`: `insurance-tree-<version>.sha256`, else `<name>.json.sha256`."""
    for side in (path.with_suffix(".sha256"), Path(str(path) + ".sha256")):
        if side.exists():
            return side
    return None


def _version_of(path: Path) -> str:
    name = path.name
    if name.startswith(FILE_PREFIX) and name.endswith(".json"):
        return name[len(FILE_PREFIX):-len(".json")]
    return ""


@dataclass(frozen=True)
class Reference:
    path: str
    version: str
    sha256: str
    nodes: dict     # id -> node, in the file's order (parents first)
    other_names: tuple = ()  # {name, stands_for[], kind, state?, line?} (the "us" list; the sample's are in
    #                          vocabulary_sources); "state": the name means these insurers in that state only
    successors: dict = None  # {id an earlier version had: the id of this one that took its place}

    def __post_init__(self):
        if self.successors is None:
            object.__setattr__(self, "successors", {})

    @property
    def entries(self) -> dict:
        """The line nodes (a clinic's options), id -> node."""
        return {k: n for k, n in self.nodes.items() if n["level"] == "line"}

    def rows(self) -> list[dict]:
        """Every node as a table row, parents first (the file's order)."""
        return [dict(n, states=list(n["states"]), official_ids=dict(n["official_ids"])) for n in self.nodes.values()]


def _nodes_of(doc) -> list:
    if isinstance(doc, dict) and isinstance(doc.get("nodes"), list):
        return doc["nodes"]
    raise ChecksumMismatch("no nodes list in the reference")


def _entry(raw, name: str) -> dict:
    if not isinstance(raw, dict):
        raise ChecksumMismatch(f"{name}: an entry is not an object")
    try:
        row = {k: raw[k] for k in FIELDS}
    except KeyError as missing:
        raise ChecksumMismatch(f"{name}: an entry lacks {missing}") from None
    states = row["states"]
    if (not isinstance(row["id"], str) or not row["id"] or not isinstance(row["insurer"], str)
            or not isinstance(row["name"], str) or not row["name"]
            or not (row["parent_id"] is None or isinstance(row["parent_id"], str))
            or not isinstance(row["official_ids"], dict)
            or not isinstance(states, list) or not all(isinstance(s, str) for s in states)):
        raise ChecksumMismatch(f"{name}: entry {row.get('id')!r} has a field of the wrong type")
    if row["level"] not in LEVELS:
        raise ChecksumMismatch(f"{name}: entry {row['id']!r} has a level outside {', '.join(LEVELS)}")
    if row["line"] is not None and row["line"] not in LINES:
        raise ChecksumMismatch(f"{name}: entry {row['id']!r} names a line outside {', '.join(LINES)}")
    if row["kind"] not in KINDS:
        raise ChecksumMismatch(f"{name}: entry {row['id']!r} has a kind outside {', '.join(KINDS)}")
    row["states"] = list(states)
    row["official_ids"] = dict(row["official_ids"])
    return row


def _check_parent(row: dict, held: dict, name: str) -> None:
    if row["level"] == "insurer":
        if row["parent_id"] is not None:
            raise ChecksumMismatch(f"{name}: insurer node {row['id']!r} has a parent")
        return
    parent = held.get(row["parent_id"])
    if parent is None:
        raise ChecksumMismatch(f"{name}: node {row['id']!r} names a parent that is not an earlier node")
    if LEVELS.index(parent["level"]) >= LEVELS.index(row["level"]):
        raise ChecksumMismatch(f"{name}: node {row['id']!r} is not below its parent")
    if row["level"] == "line" and parent["level"] != "insurer":
        raise ChecksumMismatch(f"{name}: line node {row['id']!r} does not hang under an insurer node")


def load(path: str | Path | None = None) -> Reference:
    """Read and verify a reference file (the vendored one by default). Not cached: see reference()."""
    p = Path(path) if path else REFERENCE_FILE
    data = p.read_bytes()
    side = side_file(p)
    if side is None:
        raise ChecksumMismatch(f"{p.name}: no {p.with_suffix('.sha256').name} beside it")
    want = side.read_text(encoding="utf-8").split()
    got = hashlib.sha256(data).hexdigest()
    if not want or want[0] != got:
        raise ChecksumMismatch(f"{p.name}: checksum {got} is not the one in {side.name}")
    doc = json.loads(data.decode("utf-8"))
    version = doc.get("version") if isinstance(doc, dict) else None
    if version is None:
        version = _version_of(p)
    if version != _version_of(p):
        raise ChecksumMismatch(f"{p.name}: inner version {version!r} is not the version in its name")
    pins = {v: sha for name, (v, sha) in LISTS.items() if name != "sample"}
    pins[PINNED_VERSION] = PINNED_SHA256
    if version in pins and got != pins[version]:
        raise ChecksumMismatch(f"{p.name}: checksum {got} is not the pinned {pins[version] or '(none yet)'}")
    nodes: dict = {}
    names: set = set()
    for raw in _nodes_of(doc):
        row = _entry(raw, p.name)
        if row["id"] in nodes:
            raise ChecksumMismatch(f"{p.name}: the id {row['id']!r} appears twice")
        if (row["level"], row["name"]) in names:
            raise ChecksumMismatch(f"{p.name}: two {row['level']} nodes share one name (entry {row['id']!r})")
        _check_parent(row, nodes, p.name)
        nodes[row["id"]] = row
        names.add((row["level"], row["name"]))
    others = []
    insurers = {n["name"] for n in nodes.values() if n["level"] == "insurer"}
    for o in (doc.get("other_names") or []) if isinstance(doc, dict) else []:
        if (not isinstance(o, dict) or not isinstance(o.get("name"), str) or not isinstance(o.get("stands_for"), list)
                or not all(isinstance(x, str) for x in o["stands_for"])):
            raise ChecksumMismatch(f"{p.name}: an other name is not {{name, stands_for[], kind}}")
        if not set(o["stands_for"]) <= insurers:
            raise ChecksumMismatch(f"{p.name}: the other name {o['name']!r} stands for an insurer the list lacks")
        if not isinstance(o.get("state", ""), str) or not isinstance(o.get("line", ""), str):
            raise ChecksumMismatch(f"{p.name}: the other name {o['name']!r} has a state or line that is not text")
        row = {"name": o["name"], "stands_for": list(o["stands_for"]), "kind": o.get("kind", "")}
        row.update({k: o[k] for k in ("state", "line") if o.get(k)})
        others.append(row)
    successors = (doc.get("successors") or {}) if isinstance(doc, dict) else {}
    if not isinstance(successors, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and k not in nodes and v in nodes for k, v in successors.items()):
        raise ChecksumMismatch(f"{p.name}: a successor names an id this list holds, or one it lacks")
    return Reference(path=str(p), version=version, sha256=got, nodes=nodes, other_names=tuple(others),
                     successors=dict(successors))


@lru_cache(maxsize=4)
def reference(list_name: str = "sample") -> Reference:
    """A vendored list ("sample" by default), loaded and verified once per process."""
    return load(file_of(list_name))


def in_state_first(rows, states) -> list:
    """`rows` ({insurer, line, states, ...}) ordered for a clinic whose offices are in `states`: insurers selling in
    one of those states first (a line with no states is national: in every state), then the rest; each part by
    insurer (case-blind), each insurer's lines in LINES order with a single-line program (null) last."""
    states = {s.upper() for s in (states or ())}
    local = {r["insurer"] for r in rows
             if not r.get("states") or states & {s.upper() for s in r["states"]}}

    def key(r):
        return (0 if r["insurer"] in local else 1, r["insurer"].casefold(),
                _LINE_ORDER.get(r.get("line"), len(LINES)), r.get("name", ""))

    return sorted(rows, key=key)
