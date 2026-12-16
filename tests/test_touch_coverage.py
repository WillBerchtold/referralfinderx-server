"""An AST walk that proves every write to a directory row runs through
touch marking.

A function is a "write site" when it does any of the these four things
(assigns a tracked attribute on a directory row, calls `setattr` with a
non-literal or tracked-literal name, deletes a catalog row through `db.delete`
inside a function naming one of the catalog models, or calls `.update(`/
`.delete(` on a query of a directory or link table). A write site passes only
when it (or, transitively, every function in these files that calls it) calls
one of the stamping functions -- `touch.stamp`, `touch.mark_touched`,
`touch.mark_changed`, `touch.stamp_rows` or `touch.restore_stamps` -- so a
helper such as `_catalog_rename` or `_repoint` passes through the routes that
stamp around it. `touch.refuse_core_write` alone never counts. Anything left
over must be named on `ALLOWED`, with its reason.

This test fails when an allow-list entry names a function that no longer
exists, and it fails a new edit path that forgets to stamp.
"""
import ast
import glob
import os

import pytest

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WALKED_GLOBS = [
    os.path.join(BACKEND_ROOT, "app", "routers", "*.py"),
    os.path.join(BACKEND_ROOT, "app", "snapshots.py"),
    os.path.join(BACKEND_ROOT, "app", "label_follow.py"),
    os.path.join(BACKEND_ROOT, "app", "phi_sweep.py"),
]

OFFICE_KEYS = {
    "provider_name", "specialty", "subspecialty", "location", "region",
    "phone", "fax", "new_patients", "pedi", "spanish", "booking_delay", "notes", "website",
    "address_line", "postal_code", "site_label", "is_closed",
    "providers", "tags", "contact_lines", "age_ranges", "age_ranges_office_wide",
}
PRACTICE_KEYS = {"name", "website", "specialty", "tags", "contact_lines"}
PROVIDER_KEYS = {
    "full_name", "first_name", "last_name", "credentials", "npi", "npi_matched_at",
    "npi_source", "bio_url", "specialty", "tags", "affiliations", "licenses", "age_ranges",
}
TRACKED_ATTR_NAMES = OFFICE_KEYS | PRACTICE_KEYS | PROVIDER_KEYS | {
    "specialty_id", "town_id", "subspecialty_id",
}

DIRECTORY_RECEIVER_NAMES = {"office", "o", "practice", "provider", "row", "target"}
DIRECTORY_CONSTRUCTOR_NAMES = {"Office", "Practice", "Provider", "Specialty", "Subspecialty"}
CATALOG_DELETE_MODELS = {"InsurancePlan", "CustomColumn", "Specialty", "Subspecialty", "Tag"}
QUERY_WRITE_MODELS = {
    "Office", "Practice", "Provider", "OfficeInsuranceStatus", "OfficeCustomValue",
    "OfficeSubspecialty", "Specialty", "Subspecialty", "Tag",
}

STAMPING_CALLS = {
    ("touch", "stamp"), ("touch", "mark_touched"), ("touch", "mark_changed"),
    ("touch", "stamp_rows"), ("touch", "restore_stamps"),
}

# Each entry: function name -> reason. A function on this list is never
# required to stamp, whether or not it turns out to be a write site.
ALLOWED = {
    "verify_office": "verified_at only -- not a tracked field",
    "cleanup_old_snapshots": "snapshot rows, not directory rows",
    "_sweep_short_columns": "scheduled cleanup preserves the human edit timestamps",
    "_sweep_offices_notes": "a pipeline clear, not a clinic decision",
    "_sweep_office_custom_values": "a pipeline clear",
    "_sweep_office_closures": "a pipeline clear",
    "create_specialty": "catalog only; calls only refuse_core_write",
    "create_subspecialty": "catalog only; calls only refuse_core_write",
    "add_insurance_plan": "catalog only; no office value changes; calls only refuse_core_write",
    "add_custom_column": "catalog only; no office value changes; calls only refuse_core_write",
}


def _dotted_call_name(node: ast.AST):
    """`("touch", "stamp")` for `touch.stamp(...)`, `("setattr", None)` for a
    bare `setattr(...)`, or `None` when the call is neither shape."""
    func = node.func
    if isinstance(func, ast.Name):
        return (func.id, None)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return (func.value.id, func.attr)
    return None


class _FunctionInfo:
    def __init__(self, name: str, node: ast.FunctionDef, file: str):
        self.name = name
        self.node = node
        self.file = file
        self.is_write_site = False
        self.write_reasons: list[str] = []
        self.calls_stamp_directly = False
        self.calls: set[str] = set()  # names of in-file functions this one calls


def _collect(file_path: str) -> dict[str, _FunctionInfo]:
    with open(file_path, "r", encoding="utf-8-sig") as fh:
        tree = ast.parse(fh.read(), filename=file_path)

    funcs: dict[str, _FunctionInfo] = {}
    # Top-level and nested function defs both count as "functions" for this
    # walk (a route's local helper is still a write site if it writes).
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = _FunctionInfo(node.name, node, file_path)

    for info in funcs.values():
        _inspect(info)
    return funcs


def _enclosing_function_names(tree_node: ast.AST, all_funcs: dict[str, ast.AST]) -> None:
    pass  # kept for readability; nesting is resolved by ast.walk per-function below


def _inspect(info: _FunctionInfo) -> None:
    node = info.node
    for child in ast.walk(node):
        # Skip into nested function defs when they are NOT `node` itself --
        # they are inspected as their own _FunctionInfo, and their writes
        # must not double as this function's writes. ast.walk already
        # flattens everything under `node`, including nested defs' bodies,
        # so nested defs are excluded explicitly.
        if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        # Rule 1: attribute assignment on a directory row.
        if isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Attribute) and target.attr in TRACKED_ATTR_NAMES:
                    receiver_ok = (
                        isinstance(target.value, ast.Name)
                        and target.value.id in DIRECTORY_RECEIVER_NAMES
                    ) or info.name in DIRECTORY_CONSTRUCTOR_NAMES
                    if receiver_ok:
                        info.is_write_site = True
                        info.write_reasons.append(f"{target.attr}= on {ast.dump(target.value)[:40]}")

        if isinstance(child, ast.Call):
            dotted = _dotted_call_name(child)

            # Track in-file call edges (both `helper(...)` and `self.helper`
            # shapes are irrelevant here -- everything in these modules is a
            # bare module-level or nested function).
            if isinstance(child.func, ast.Name):
                info.calls.add(child.func.id)

            if dotted is not None and dotted in STAMPING_CALLS:
                info.calls_stamp_directly = True

            # Rule 2: setattr with a non-literal name, or a literal in the
            # tracked sets.
            if isinstance(child.func, ast.Name) and child.func.id == "setattr" and child.args:
                name_arg = child.args[1] if len(child.args) > 1 else None
                if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
                    if name_arg.value in TRACKED_ATTR_NAMES:
                        info.is_write_site = True
                        info.write_reasons.append(f"setattr(..., {name_arg.value!r}, ...)")
                else:
                    info.is_write_site = True
                    info.write_reasons.append("setattr(..., <non-literal>, ...)")

            # Rule 3: db.delete(...) inside a function naming a catalog model.
            if (
                isinstance(child.func, ast.Attribute) and child.func.attr == "delete"
                and isinstance(child.func.value, ast.Name) and child.func.value.id == "db"
            ):
                names_in_fn = {
                    n.id for n in ast.walk(node)
                    if isinstance(n, ast.Name) and n.id in CATALOG_DELETE_MODELS
                }
                if names_in_fn:
                    info.is_write_site = True
                    info.write_reasons.append(f"db.delete(...) naming {sorted(names_in_fn)}")

            # Rule 4: .update(/.delete( on a query of a tracked model. Walk
            # the call chain looking for `db.query(Model...)` or
            # `db.query(Model).filter(...)` feeding into this call.
            if isinstance(child.func, ast.Attribute) and child.func.attr in ("update", "delete"):
                chain_names = {
                    n.id for n in ast.walk(child.func.value)
                    if isinstance(n, ast.Name) and n.id in QUERY_WRITE_MODELS
                }
                # also catches `ref` / `model` loop variables bound to one of
                # the tracked models via a `for ref in (Office, Practice, ...)`
                # loop in the same function (app/routers/specialties.py's
                # `_repoint`) -- those don't appear as literal Name nodes at
                # the call site, so fall back to "any tracked model literally
                # named anywhere in this function" once a query→update/delete
                # shape is seen at all.
                is_query_chain = any(
                    isinstance(n, ast.Attribute) and n.attr == "query"
                    for n in ast.walk(child.func.value)
                )
                if chain_names:
                    info.is_write_site = True
                    info.write_reasons.append(f".{child.func.attr}(...) on {sorted(chain_names)}")
                elif is_query_chain:
                    names_in_fn = {
                        n.id for n in ast.walk(node)
                        if isinstance(n, ast.Name) and n.id in QUERY_WRITE_MODELS
                    }
                    if names_in_fn:
                        info.is_write_site = True
                        info.write_reasons.append(
                            f".{child.func.attr}(...) query chain, model(s) in scope {sorted(names_in_fn)}"
                        )


def _load_all() -> dict[str, _FunctionInfo]:
    all_funcs: dict[str, _FunctionInfo] = {}
    for pattern in WALKED_GLOBS:
        for path in sorted(glob.glob(pattern)):
            for name, info in _collect(path).items():
                # Two files could define the same function name; keep both
                # under a qualified key but also index by bare name for the
                # allow-list and the caller-graph (bare names don't collide
                # across these particular files in practice).
                all_funcs[f"{os.path.basename(path)}::{name}"] = info
    return all_funcs


def _callees(info: _FunctionInfo, funcs: dict[str, _FunctionInfo]) -> list[str]:
    return [
        q for q, other in funcs.items()
        if other.file == info.file and other.name in info.calls
    ]


def _callers(info: _FunctionInfo, qualified_name: str, funcs: dict[str, _FunctionInfo]) -> list[str]:
    return [
        q for q, other in funcs.items()
        if other.file == info.file and info.name in other.calls and q != qualified_name
    ]


def _forward_passes(qualified_name: str, funcs: dict[str, _FunctionInfo], stack: frozenset) -> bool:
    """Does this function -- or anything it calls, transitively, within
    these files -- reach a stamping call?"""
    info = funcs[qualified_name]
    if info.calls_stamp_directly:
        return True
    if qualified_name in stack:
        return False  # a call cycle with no stamp anywhere in it
    stack = stack | {qualified_name}
    for callee in _callees(info, funcs):
        if _forward_passes(callee, funcs, stack):
            return True
    return False


def _passes(qualified_name: str, funcs: dict[str, _FunctionInfo], stack: frozenset) -> bool:
    """A write site passes when it (transitively) calls a stamping function,
    or, failing that, when every function in these files that calls it
    passes -- so a dispatch helper such as `_repoint` or `_catalog_rename`
    passes through the routes that stamp around it."""
    if _forward_passes(qualified_name, funcs, frozenset()):
        return True
    if qualified_name in stack:
        return False  # a caller cycle with nothing that stamps
    info = funcs[qualified_name]
    stack = stack | {qualified_name}
    callers = _callers(info, qualified_name, funcs)
    if not callers:
        return False  # a route (or other entry point) must itself reach a stamp
    return all(_passes(caller, funcs, stack) for caller in callers)


def test_every_write_site_stamps_or_is_allowed():
    funcs = _load_all()
    assert funcs, "the AST walk found no functions -- the glob patterns are wrong"

    failures = []
    for qualified_name, info in funcs.items():
        if not info.is_write_site:
            continue
        if info.name in ALLOWED:
            continue
        if not _passes(qualified_name, funcs, set()):
            failures.append(
                f"{qualified_name} looks like a write site ({'; '.join(info.write_reasons)}) "
                "but no path from it reaches a touch stamping call. Either stamp it, or add it "
                "to ALLOWED with a reason."
            )
    assert not failures, "\n".join(failures)


def test_allow_list_entries_still_exist():
    funcs = _load_all()
    bare_names = {info.name for info in funcs.values()}
    missing = sorted(name for name in ALLOWED if name not in bare_names)
    assert not missing, f"ALLOWED names a function that no longer exists: {missing}"
