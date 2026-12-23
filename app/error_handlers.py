"""The API's exception handlers: the write guards' refusals, and every 422 cleaned of submitted text.

`register(app)` adds them all to the application (app/main.py). Each handled exception is answered here and never
reaches a log line.
"""
import re

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import markup_guard, phi_guard


async def _phi_refused_handler(request: Request, exc: phi_guard.PhiRefused) -> JSONResponse:
    """A handled exception is never logged by Starlette, so a refusal this way
    never reaches a log line either -- the write path's whole point."""
    return phi_guard.refusal_response(request, exc)


async def _markup_refused_handler(request: Request, exc: markup_guard.MarkupRefused) -> JSONResponse:
    """Text shaped like web-page code in a typed field: 422 `markup_refused`, naming the field only, never the value.
    A handled exception, so it never reaches a log line either."""
    return markup_guard.refusal_response(exc)


async def _phi_payload_too_deep_handler(
    request: Request, exc: phi_guard.PhiPayloadTooDeep
) -> JSONResponse:
    """A payload nested past `phi_guard.MAX_WALK_DEPTH` -- refused before the
    walk goes any further, naming only the top-level field it started from.
    A handled exception, so this never reaches a log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} is nested too deeply"})


async def _invalid_text_handler(request: Request, exc: phi_guard.InvalidText) -> JSONResponse:
    """A lone UTF-16 surrogate code point -- refused at the door rather than
    reaching the database driver, which cannot encode it. Naming only the
    top-level field, the same discipline the other
    two handlers above keep. A handled exception, so this never reaches a
    log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} contains text that cannot be saved"})


async def _text_too_long_handler(request: Request, exc: phi_guard.TextTooLong) -> JSONResponse:
    """A value longer than `phi.MAX_INPUT_CODEPOINTS` -- refused before
    `phi.detect` is ever asked to scan it. Naming only the
    top-level field, the same discipline the other three handlers here
    keep -- never the value, never its length. A handled exception, so this
    never reaches a log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} is too long"})


# Every RequestValidationError's `loc` past the request-body field name is
# dynamic -- a dict key or a list index a *client* supplied (a change-request
# payload key doubling as an insurance plan name, a custom-column name) --
# never a fixed schema name past that point, so it is exactly as untrusted as
# a value would be. `["body", "custom", "<a patient-shaped custom-column
# name>"]` is the same echo `detail[].input` is stripped for, just carried in
# `loc` instead of `input`: the masking below is the same discipline extended
# to the other place a submitted string can ride along in a 422.
_MASKED_LOC_SEGMENT = "*"


def _mask_dynamic_loc(loc: list) -> list:
    if len(loc) <= 2:
        return loc
    return list(loc[:2]) + [_MASKED_LOC_SEGMENT] * (len(loc) - 2)


# A `field_validator` that raises `ValueError` feeds `msg` straight through --
# pydantic v2 composes it as "Value error, " + str(the exception). Stripping
# the "Value error, " prefix and capping the length is not enough: a
# validator's *own* interpolated text -- a submitted identifier, a rejected
# SSN-shaped string -- would ride straight through to the 422 body. There is
# no safe way
# to tell "this validator's dynamic text is a fixed app ceiling" from "this
# validator's dynamic text is the submitted value" by inspecting the string
# alone, so this stops trying to: every `msg` is checked against an explicit
# allow-list of this app's own known, fixed-vocabulary validator sentences
# (`_VALUE_ERROR_SENTENCES` below -- literal text for the ones with no
# dynamic part, and a narrow digits-only regex for the handful that report a
# fixed numeric ceiling, e.g. "at most 500 characters", which is app config,
# never client input). Anything that does not match one of those -- a
# validator this list has not seen, or one that echoes a submitted value such
# as "rejected SYNTHETIC SSN 000-00-0000" -- gets one fixed, generic sentence
# instead. A validator added later that composes its message from the bad
# value is masked by default.
_VALUE_ERROR_PREFIX = "Value error, "
_GENERIC_VALUE_ERROR_MSG = "That value is not valid."

# (pattern, sentence) pairs, tried in order. `sentence` of `None` means "the
# matched text itself is the sentence" -- safe there too, because those
# patterns only ever admit digits as their dynamic part (an app-owned
# ceiling, such as "at most 500 characters", never something a client
# typed). Sourced by reading (never editing) every `raise ValueError(` across
# the app -- schemas.py -- so a 422 from
# any of those routes keeps its real message; a route this list has not seen
# gets the generic sentence.
_VALUE_ERROR_LITERAL_SENTENCES = [
    # app/schemas.py
    "This change request is too large to submit",
    "That filter combination is too large to save",
    "Username must be lowercase letters, numbers, dots, underscores, or hyphens only",
    "That preference set is too large to save",
    "This field is required",
    "Enter a valid work email address",
    # The short-identifier bound (catalog names, towns, regions, saved
    # filter names). Fixed sentences, none of which carries submitted text.
    "A name cannot contain control characters",
    "A name cannot start with '/'",
    "A name cannot contain a backslash",
    "A name cannot contain '..'",
    "A name cannot contain '<' or '>'",
    # app/schemas.py
    "Enter a valid email address",
    "That address is reserved and cannot be used here",
    "That username is reserved. Choose another",
    "specialties must be a list of names",
    "specialties holds more than 10 names",
    "specialties cannot hold a blank name",
    "specialties holds a name that is too long",
    # POST /vocabulary/library/add
    "Each name may be sent once.",
    # app/team_schemas.py
    "Give the team a name",
    # app/schemas.py InsurancePlanCreate
    "Pick one insurer from the list.",
    "Send hidden: true or false.",
]

# Fixed message shapes whose only dynamic part is a digit-only ceiling from
# this app's own config.
_VALUE_ERROR_DIGIT_SHAPES = [
    r"channels: at most \d+ items",
    r"packet: at most \d+ items",
    r"packet item label: at most \d+ characters",
]

_VALUE_ERROR_SENTENCES: list[tuple[re.Pattern, str | None]] = [
    (re.compile(r"^" + re.escape(sentence) + r"$"), sentence)
    for sentence in _VALUE_ERROR_LITERAL_SENTENCES
] + [
    (re.compile(r"^" + shape + r"$"), None) for shape in _VALUE_ERROR_DIGIT_SHAPES
]


def _rebuild_value_error_msg(msg: object) -> str:
    text = str(msg)
    if text.startswith(_VALUE_ERROR_PREFIX):
        text = text[len(_VALUE_ERROR_PREFIX):]
    for pattern, sentence in _VALUE_ERROR_SENTENCES:
        if pattern.match(text):
            # A literal entry's sentence is the pattern itself; a digit-shape
            # entry has no submitted content in it either (only digits from
            # this app's own ceilings matched the pattern), so the matched
            # text itself is exactly as safe to return.
            return sentence if sentence is not None else text
    return _GENERIC_VALUE_ERROR_MSG


async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's default handler echoes the submitted value back in
    `detail[].input` -- a validation echo of exactly the free text the
    patient-information check keeps off the wire (an over-length note, say,
    would otherwise return the patient-shaped text it failed on). Stripped
    for every 422, not only the guarded fields, since the web app never reads
    `input` anyway.

    `loc` is masked past the request-body field name for the same reason (see
    `_mask_dynamic_loc`), and a `value_error`'s `msg` is rebuilt rather than
    passed through verbatim (see `_rebuild_value_error_msg`)."""
    cleaned = []
    for err in exc.errors():
        err = dict(err)
        err.pop("input", None)
        if "loc" in err:
            err["loc"] = _mask_dynamic_loc(list(err["loc"]))
        if err.get("type") == "value_error" and "msg" in err:
            err["msg"] = _rebuild_value_error_msg(err["msg"])
        cleaned.append(err)
    return JSONResponse(status_code=422, content=jsonable_encoder({"detail": cleaned}))


def register(app: FastAPI) -> None:
    """Add every handler above to `app`."""
    app.add_exception_handler(phi_guard.PhiRefused, _phi_refused_handler)  # type: ignore[arg-type]
    app.add_exception_handler(markup_guard.MarkupRefused, _markup_refused_handler)  # type: ignore[arg-type]
    app.add_exception_handler(phi_guard.PhiPayloadTooDeep, _phi_payload_too_deep_handler)  # type: ignore[arg-type]
    app.add_exception_handler(phi_guard.InvalidText, _invalid_text_handler)  # type: ignore[arg-type]
    app.add_exception_handler(phi_guard.TextTooLong, _text_too_long_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)  # type: ignore[arg-type]
