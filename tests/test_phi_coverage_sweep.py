"""Exercise every typed body field and query parameter on write routes.

Model validators must refuse an identifier directly. Route checks receive a
real request built for that field. Exemptions document the restricted input
or the lookup that consumes it. All three lists track live FastAPI routes.
"""
from __future__ import annotations

import enum
import typing

import pytest
from fastapi.routing import APIRoute
from pydantic import BaseModel
from route_audit import _endpoint_routes

from app import phi_guard
from app.main import app

from . import test_phi_guard_routes as routes

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

SSN = "SYNTHETIC SSN 000-00-0000"

# The builders return valid requests with a synthetic identifier in the named field.
CHECKED = {
    **{(model, field): "office_" + verb + "_notes"
       for model, verb in [("OfficeUpdateGeo", "update"), ("OfficeCreateGeo", "create")]
       for field in ("website", "provider_name", "specialty", "subspecialty", "location", "region", "phone",
                     "fax", "booking_delay", "specialties", "notes", "custom", "insurance")},
    ("ChangeRequestCreate", "payload"): "change_request_update_notes",
    ("ChangeRequestCreate", "changes_summary"): "change_request_changes_summary",
    ("RemapApproveIn", "remap"): "change_request_approve_remap_notes",
    ("RejectIn", "reason"): "change_request_reject",
    ("NoteCreate", "text"): "note_create",
    ("NoteUpdate", "text"): "note_update",
    ("TicketCreateIn", "subject"): "ticket_create_subject",
    ("TicketCreateIn", "body"): "ticket_create_body",
    ("TicketCreateIn", "tech_details"): "ticket_create_body",
    ("TicketMessageIn", "body"): "ticket_message",
    ("MoveIn", "note"): "ticket_move_note",
    ("SendToTriageIn", "note"): "ticket_send_to_triage_note",
    ("ResolveIn", "reply"): "ticket_resolve_reply",
    ("TeamCreateIn", "name"): "team_create_name",
    ("TeamCreateIn", "description"): "team_create_description",
    ("TeamUpdateIn", "name"): "team_update_name",
    ("TeamUpdateIn", "description"): "team_update_description",
    ("AdditionIn", "text"): "addition_request_text",
    ("AdditionIn", "names"): "addition_request_text",
    ("AdditionIn", "tech_details"): "addition_request_text",
    ("DELETE /specialties/{value}", "replacement"): "query",
    ("DELETE /subspecialties/{value}", "replacement"): "query",
    ("UserCreate", "email"): "model",
    ("MeUpdate", "email"): "model",
    ("MeUpdate", "display_name"): "model",
    ("MeUpdate", "ui_prefs"): "model",
    ("UserCreate", "username"): "model",
    ("UserCreate", "display_name"): "model",
    ("UserUpdate", "username"): "model",
    ("UserUpdate", "display_name"): "model",
    ("SavedFilterCreate", "name"): "model",
    ("SavedFilterCreate", "filters"): "model",
    ("SavedFilterUpdate", "name"): "model",
    ("SavedFilterUpdate", "filters"): "model",
    ("AreaCreate", "name"): "model",
    ("AreaUpdate", "name"): "model",
    ("CustomColumnCreate", "name"): "model",
    ("InsurancePlanCreate", "name"): "model",
    ("InsurancePlanRename", "new_name"): "model",
    ("NewValue", "value"): "model",
    ("RenameValue", "new_value"): "model",
    ("MergeValues", "target_value"): "model",
}

# (model name, dotted field) -> why the check does not read it.
EXEMPT: dict[tuple[str, str], str] = {
    # Typed geography ids ('town:<geoid>', 'place:<geoid>:<key>'), refused unless the reference holds them.
    ("OfficeUpdateGeo", "town"): "geography id",
    ("OfficeUpdateGeo", "place"): "geography id",
    ("OfficeCreateGeo", "town"): "geography id",
    ("OfficeCreateGeo", "place"): "geography id",
    ("AreaCreate", "towns"): "geography ids",
    ("AreaUpdate", "towns"): "geography ids",
    # Age ranges: numbers and a fixed unit list, refused otherwise (app/age_filter.py).
    ("OfficeUpdateGeo", "age_ranges"): "numbers and fixed units",
    ("OfficeUpdateGeo", "age_ranges_cleared"): "numbers and fixed units",
    ("OfficeCreateGeo", "age_ranges"): "numbers and fixed units",
    ("OfficeCreateGeo", "age_ranges_cleared"): "numbers and fixed units",
    # A fixed list of values, refused otherwise.
    ("ChangeRequestCreate", "change_type"): "fixed list",
    ("AdditionIn", "kind"): "fixed list",
    ("AdditionIn", "lines"): "fixed list (Commercial, Medicaid, Medicare, Duals)",
    ("RemapApproveIn", "take"): "per field, 'verified' or 'typed'; the server copies the value itself",
    ("TicketCreateIn", "context_route"): "fixed list of app pages (ticket_flow.clean_context_route)",
    ("PUT /ticket-routes", "body"): "ticket category -> team id; both checked against fixed lists",
    ("InsurancePlanCreate", "ref_id"): "a reference id, held to a fixed pattern",
    ("LibraryAddIn", "keys"): "keys of the built-in standard list; any other key is refused",
    # A spreadsheet's rows and column names: list_import.parse_list runs phi_guard on every cell and name, then the
    # list's patient-information screen, and a refusal names the row (or column) number only, never the value
    # (tests/test_list_load.py walks each column). The state is held to the state list, a plan's column must name
    # one of the sent insurance columns, and a reference id is looked up in the insurance list.
    ("ListLoadIn", "rows"): "every cell read by list_import.parse_list's screens",
    ("ListLoadIn", "columns"): "fixed column names; insurance column names read by list_import.parse_list's screens",
    ("ListLoadIn", "state"): "a state, held to the state list",
    ("ListLoadIn", "plans.column"): "must equal a sent insurance column name, already screened",
    ("ListLoadIn", "plans.ref_id"): "a reference id, looked up in the insurance list",
    # An answer in the review: `typed` only names a value of the sent rows (already screened) and is never stored;
    # `choice` is applied only when it equals one of the server's own suggestions (or "keep").
    ("ListLoadIn", "answers.typed"): "a key naming a sent, screened value; never stored",
    ("ListLoadIn", "answers.ref"): "the review entry's own key, sent back; only looked up, never stored",
    ("ListLoadIn", "plans.ref_ids"): "ids of insurance list lines, looked up, never stored as typed text",
    ("ListLoadIn", "answers.choice"): "applied only when it is one of the server's suggestions, or 'keep'",
    ("ListLoadIn", "answers.state"): "a state, held to the state list",
    # Ids of rows the caller can reach, looked up, never stored as typed text.
    ("UserCreate", "team_ids"): "ids",
    ("UserUpdate", "team_ids"): "ids",
    ("TicketCreateIn", "team_id"): "id",
    ("TicketCreateIn", "about.id"): "id",
    ("AssignIn", "user_id"): "id",
    ("MoveIn", "team_id"): "id",
    ("SendToTriageIn", "suggested_team_id"): "id",
    ("TeamUpdateIn", "destination_team_id"): "id",
    ("TeamArchiveIn", "destination_team_id"): "id",
    ("TeamUpdateIn", "preview_token"): "a value the server issued, compared, never stored",
    # A name the caller points at, looked up and never stored: the stored side is checked (new_value, target).
    ("RenameValue", "old_value"): "lookup of a stored value",
    ("MergeValues", "source_values"): "lookups of stored values",
    # Export accepts a bounded code, restricted to lowercase letters, digits, dot and underscore.
    ("POST /logs/export", "event_type"): "validated event code",
    # Read to find an account, never stored.
    ("ForgotPasswordIn", "identifier"): "lookup, never stored",
    ("ForgotPasswordIn", "captcha_token"): "verified with the captcha provider, never stored",
    ("SignInAddressIn", "identifier"): "lookup, never stored",
    # A setup link's single-use code: hashed and compared, never stored as sent.
    ("SignInLinkIn", "code"): "a setup link's code, hashed for lookup, never stored or echoed",
    # A Master's new setup link with the person's work address: stored only when it is one plain address
    # (app/mail_address.py `checked_address`, through app/sign_in_links.py `check_address`), else refused.
    ("ResetPasswordIn", "email"): "one plain address or refused (sign_in_links.check_address)",
}

# A valid body for each model the `model` entries name, without the field under test.
_MODEL_BASES: dict[str, dict] = {
    "MeUpdate": {},
    "UserCreate": {"username": "synthetic", "display_name": "Synthetic"},
    "UserUpdate": {},
    "SavedFilterCreate": {"name": "Synthetic", "filters": {}},
    "SavedFilterUpdate": {},
    "AreaCreate": {"name": "Synthetic", "towns": []},
    "AreaUpdate": {},
    "CustomColumnCreate": {"name": "Synthetic"},
    "InsurancePlanCreate": {"name": "Synthetic"},
    "InsurancePlanRename": {},
    "NewValue": {"value": "Synthetic"},
    "RenameValue": {"old_value": "Synthetic", "new_value": "Synthetic"},
    "MergeValues": {"source_values": ["Synthetic"], "target_value": "Other"},
}


def _types(annotation):
    """Descend through unions, annotated fields and containers of models."""
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return
    args = typing.get_args(annotation)
    if origin is typing.Annotated:
        yield from _types(args[0])
    elif args:
        for item in args:
            yield from _types(item)
    else:
        yield annotation


def _can_hold_text(annotation) -> bool:
    for item in _types(annotation):
        if item in (typing.Any, object, dict, list, set, tuple, str, bytes):
            return True
        if isinstance(item, type) and issubclass(item, str) and not issubclass(item, enum.Enum):
            return True
    return False


def _models_in(annotation):
    return [item for item in _types(annotation) if isinstance(item, type) and issubclass(item, BaseModel)]


def _text_fields(model: type[BaseModel], prefix: str = "", seen: frozenset = frozenset()):
    if model in seen:
        return
    if model.model_config.get("extra") == "allow":
        yield f"{prefix}*"
    for name, info in model.model_fields.items():
        for sub in _models_in(info.annotation):
            yield from _text_fields(sub, f"{prefix}{name}.", seen | {model})
        if _can_hold_text(info.annotation):
            yield f"{prefix}{name}"


def _dependencies(route):
    stack = [route.dependant]
    while stack:
        dep = stack.pop()
        yield dep
        stack.extend(dep.dependencies)


def _write_route_text_fields() -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    models = {}
    for route in _endpoint_routes(app.routes):
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods & WRITE_METHODS:
            where = f"{method} {route.path}"
            for dep in _dependencies(route):
                for param in dep.query_params + dep.body_params:
                    annotation = param.field_info.annotation
                    for model in _models_in(annotation):
                        assert models.setdefault(model.__name__, model) is model, model.__name__
                        for field in _text_fields(model):
                            found.setdefault((model.__name__, field), set()).add(where)
                    if _can_hold_text(annotation):
                        found.setdefault((where, param.name), set()).add(where)
    return found


def test_every_free_text_field_on_a_write_route_is_checked_or_exempt():
    found = _write_route_text_fields()
    assert found, "the route walk found no request fields at all"
    undecided = {key: sorted(routes) for key, routes in found.items() if key not in CHECKED and key not in EXEMPT}
    assert undecided == {}, (
        "A write route accepts text the patient-information check does not read. Check it (and add it to CHECKED) "
        f"or add it to EXEMPT with the reason: {undecided}")


def test_inventory_detects_new_nested_and_optional_fields(monkeypatch):
    """Exercise a future write route without registering it on the API."""
    from fastapi import FastAPI
    from pydantic import create_model

    item = create_model("ExampleItem", comment=(str | None, None))
    body = create_model("ExampleInput", items=(list[item], ...), metadata=(dict[str, typing.Any], ...))
    example = FastAPI()

    def save(data):
        return None

    save.__annotations__["data"] = body
    example.post("/example")(save)
    monkeypatch.setitem(globals(), "app", example)
    assert _write_route_text_fields() == {
        ("ExampleInput", "items.comment"): {"POST /example"},
        ("ExampleInput", "metadata"): {"POST /example"},
    }
    with pytest.raises(AssertionError, match="items.comment"):
        test_every_free_text_field_on_a_write_route_is_checked_or_exempt()


def test_the_lists_name_only_fields_that_exist_and_never_both():
    found = _write_route_text_fields()
    assert all(reason.strip() for reason in EXEMPT.values())
    assert set(CHECKED) & set(EXEMPT) == set()
    assert sorted(set(CHECKED) - set(found)) == []
    assert sorted(set(EXEMPT) - set(found)) == []


@pytest.mark.parametrize("key", sorted(k for k, how in CHECKED.items() if how == "model"),
                         ids=lambda k: f"{k[0]}.{k[1]}")
def test_a_model_checked_field_refuses_a_synthetic_identifier(key):
    model_name, field = key
    model = _model_named(model_name)
    value = {"q": SSN} if field in ("filters", "ui_prefs") else (
        "000-00-0000" if field == "username" else f"Synthetic {SSN}")
    if field == "email":
        value = "000-00-0000@example.org"
    body = {**_MODEL_BASES[model_name], field: value}
    with pytest.raises(phi_guard.PhiRefused) as exc:
        model.model_validate(body)
    assert exc.value.rules == ("ssn",)


@pytest.mark.parametrize("key", sorted(k for k, how in CHECKED.items() if how != "model"),
                         ids=lambda k: f"{k[0]}.{k[1]}")
def test_a_route_checked_field_refuses_a_synthetic_identifier(client, db_session, seeded, key):
    model, field = key
    case = CHECKED[key]
    if case == "query":
        url = model.split(" ", 1)[1].format(value="Cardiology")
        response = client.delete(url, params={field: SSN}, headers=routes.auth_headers(routes.STEWARD))
    else:
        method, url, body, headers = routes.CASES[case](client, db_session, seeded, SSN)
        if model in ("OfficeUpdateGeo", "OfficeCreateGeo"):
            body.pop("notes")
            body[field] = {"insurance": {SSN: "unknown"}, "custom": {"Procedures": SSN},
                           "specialties": [SSN]}.get(field, SSN)
        elif field == "tech_details":
            body["text" if model == "AdditionIn" else "body"] = "Clean"
            body[field] = {"browser": SSN}
        elif field == "names":
            body = {"kind": "specialty", "names": [{"name": SSN, "list": "specialty"}]}
        assert SSN in str(body[field])
        response = client.request(method, url, json=body, headers=headers)
    assert "0000" not in response.text
    if field == "names":
        assert response.status_code == 400 and "patient" in response.text
    else:
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["rules"] == ["ssn"]


def _model_named(name: str) -> type[BaseModel]:
    for route in _endpoint_routes(app.routes):
        if isinstance(route, APIRoute):
            for dep in _dependencies(route):
                for param in dep.body_params:
                    for model in _models_in(param.field_info.annotation):
                        if model.__name__ == name:
                            return model
    raise LookupError(name)
