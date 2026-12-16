"""The OpenAPI document must be complete and self-contained, so a scanner's
importer can read every route.

A ZAP log once named `#/components/schemas/Role`, `GroupStatus`,
`WorksAtPlaceRef` and `WorksAtOut` as unresolved. The cause was not in this
document: every `$ref` here resolves. ZAP's importer was handed a file path
containing a space and failed to parse that path as a URI, so it could not
resolve any ref; the fix is to hand it a space-free copy of the spec. These
tests pin the API half of the contract (they pass whatever path the scanner
is given): all refs are local `#/...` pointers and every one points at
something that exists, and `GET /openapi.json` serves the same document
`app.openapi()` builds, so the file a scanner imports is the one the API
serves.
"""
from urllib.parse import unquote

from app.main import app

FLAGGED_NAMES = ("Role", "GroupStatus", "WorksAtPlaceRef", "WorksAtOut")


def _iter_refs(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield path, value
            else:
                yield from _iter_refs(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _iter_refs(item, f"{path}/{index}")


def _resolve(spec, ref):
    """Follow a local JSON pointer; raise KeyError when it does not resolve."""
    assert ref.startswith("#/"), f"external or malformed ref: {ref}"
    node = spec
    for part in ref[2:].split("/"):
        part = unquote(part).replace("~1", "/").replace("~0", "~")
        if isinstance(node, list):
            node = node[int(part)]
        else:
            node = node[part]
    return node


def test_every_ref_in_openapi_resolves():
    spec = app.openapi()
    refs = list(_iter_refs(spec))
    assert refs, "the spec has no $ref at all; the walker is broken"
    unresolved = []
    for where, ref in refs:
        try:
            _resolve(spec, ref)
        except (KeyError, IndexError, ValueError):
            unresolved.append((where, ref))
    assert not unresolved, unresolved[:10]


def test_every_ref_is_a_local_schema_pointer():
    spec = app.openapi()
    # A scanner that imports from a file or URL can only follow refs that live in
    # the same document; none may point elsewhere.
    for where, ref in _iter_refs(spec):
        assert ref.startswith("#/components/schemas/"), (where, ref)


def test_the_four_logged_names_are_defined():
    schemas = app.openapi()["components"]["schemas"]
    for name in FLAGGED_NAMES:
        assert name in schemas, name
    # The two enums are real schemas, not empty stubs, and the two models carry
    # their fields (a ref that resolves to nothing useful would still fail ZAP).
    assert schemas["Role"].get("enum")
    assert schemas["GroupStatus"].get("enum")
    assert "office_id" in schemas["WorksAtOut"]["properties"]
    assert "town" in schemas["WorksAtPlaceRef"]["properties"]


def test_served_openapi_json_matches_and_resolves(client):
    # What the scanner actually downloads is the served document, not
    # app.openapi() called in-process.
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    spec = resp.json()
    assert spec == app.openapi()
    for _where, ref in _iter_refs(spec):
        _resolve(spec, ref)
    for name in FLAGGED_NAMES:
        assert name in spec["components"]["schemas"]


def test_every_defined_schema_is_a_non_empty_mapping():
    spec = app.openapi()
    for name, schema in spec["components"]["schemas"].items():
        assert isinstance(schema, dict) and schema, name
