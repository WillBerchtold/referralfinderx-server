"""Every surface that could carry a refused value into a log line or a stored
error report, closed: the database engine never logs bound parameters, a 422
never echoes the submitted text back, and a handled `PhiRefused` is never
logged by Starlette at all. See app/phi_guard.py and app/db.py.
"""
import logging

from app import emailer
from app.db import engine

from . import _mail_fake
from .conftest import auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"
SYNTHETIC_MRN = "SYNTHETIC MRN TEST0000"


def test_the_engine_hides_bound_parameters():
    """No traceback or SQLAlchemy log can carry a row's text -- see the
    comment on `create_engine` in app/db.py."""
    assert engine.hide_parameters is True


def test_a_refusal_is_not_logged_by_starlette(client, seeded, caplog):
    """A handled exception (`app.add_exception_handler(PhiRefused, ...)`) is
    never logged by Starlette's default unhandled-exception path."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    with caplog.at_level(logging.DEBUG):
        resp = client.post(f"/notes/{office_id}", json={"text": SYNTHETIC_MRN}, headers=auth_headers(STAFF))

    assert resp.status_code == 422
    assert SYNTHETIC_MRN not in caplog.text
    assert "TEST0000" not in caplog.text
    assert "Traceback" not in caplog.text


def test_the_validation_handler_strips_input_from_every_422(client, seeded):
    """A ticket subject over the schema's own `Field(max_length=...)` trips a
    genuine pydantic `RequestValidationError` -- exactly the case whose
    default FastAPI body echoes the submitted value in `detail[].input`. The
    override in app/main.py strips it from every 422, not only the ones the
    guarded fields produce, so this also covers fields no PHI check
    touches at all.
    """
    over_length_subject = ("x" * 190) + SYNTHETIC_MRN  # over MAX_TICKET_SUBJECT, 200
    resp = client.post(
        "/tickets",
        json={"category": "data_problem", "subject": over_length_subject, "body": "Clean body"},
        headers=auth_headers(STAFF),
    )

    assert resp.status_code == 422, resp.text
    assert SYNTHETIC_MRN not in resp.text
    detail = resp.json()["detail"]
    assert isinstance(detail, list) and detail, detail
    for err in detail:
        assert "input" not in err


def test_emailer_exposes_only_the_known_senders():
    """Proves nothing new emails note or ticket text: the only functions
    that can reach the mail provider is the setup-link sender, sending a
    fixed template plus a link, a username, and the sending Master's name and
    organization -- each of those names run through the identifier check
    first and left out if it trips (`emailer._clean_name`, pinned in
    test_setup_mail_design.py). The admin notice (`send_admin_notice`) sends
    a fixed template and the alert's own fixed sentence. No note or ticket
    text is sent.

    """
    public_callables = {
        name for name in dir(emailer)
        if not name.startswith("_") and callable(getattr(emailer, name))
        and getattr(getattr(emailer, name), "__module__", None) == emailer.__name__
    }
    assert public_callables == {
        "send_setup_email", "send_admin_notice", "email_configured",
    }


def test_provider_error_logging_never_includes_the_response_body(monkeypatch, caplog):
    """A refused send's response body is a third-party response that can
    echo back parts of what was sent, so emailer.py never logs it. It logs
    only the provider's numeric code and a dotted error name, and drops a
    `message` that is not shaped like one."""
    _mail_fake.FakeCloudflare(
        status=400, body=_mail_fake.error(10001, f"contains {SYNTHETIC_MRN}"),
    ).install(monkeypatch)

    with caplog.at_level(logging.DEBUG):
        sent = emailer.send_setup_email("someone@example.org", "https://example.org/setup/token")

    assert sent is False
    assert SYNTHETIC_MRN not in caplog.text
    assert "10001" in caplog.text


def test_provider_error_name_is_logged_when_it_is_a_code(monkeypatch, caplog):
    _mail_fake.FakeCloudflare(
        status=429, body=_mail_fake.error(10004, "email.sending.error.throttled"),
    ).install(monkeypatch)

    with caplog.at_level(logging.DEBUG):
        sent = emailer.send_setup_email("someone@example.org", "https://example.org/setup/token")

    assert sent is False
    assert "429 10004 email.sending.error.throttled" in caplog.text
    assert "example.org/setup/token" not in caplog.text


# --- no typed value or key in an error a covered route can produce --------

def test_change_request_invalid_status_error_names_no_typed_value(client, seeded):
    """The door check (change_requests.py's widened, whole-payload
    `check_value`) refuses this before `_validate_payload_statuses` can
    ever see it -- so this is a phi_refused 422, not the validator's own
    400, and either way the text is absent."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": SYNTHETIC_MRN}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "phi_refused"
    assert SYNTHETIC_MRN not in resp.text


def test_change_request_invalid_status_with_clean_text_names_no_value_either(client, seeded):
    """A value that fails `_validate_payload_statuses` for an unrelated
    reason -- not a real Status, but not patient-shaped either -- pins the
    validator's *own* message, independent of the door check."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": "not-a-real-status"}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert "not-a-real-status" not in resp.text
    assert "Ashcombe Health" not in resp.text


def test_closure_request_unknown_field_names_no_typed_key(client, seeded):
    """`_validate_closure_payload`'s own message, with a key that carries no
    match at all -- the door check would refuse a phi-shaped key earlier,
    so this specifically pins that the *count* is reported, never the key
    text."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "close_office", "office_id": office_id,
              "payload": {"reason": "Synthetic clean reason", "not_a_real_field": "x"}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert "not_a_real_field" not in resp.text


def test_office_unknown_insurance_plan_names_no_typed_value(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"insurance": {"Not a real plan name": "accepted"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 400, resp.text
    assert "Not a real plan name" not in resp.text


def test_office_unknown_custom_column_names_no_typed_value(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": {"Not a real column name": "x"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 400, resp.text
    assert "Not a real column name" not in resp.text


# --- nothing typed in a 422 past `input` either: `loc` and `msg` ------------


def test_office_custom_value_type_error_masks_the_key_in_loc(client, seeded):
    """A key that carries no match at all, so this pins the `loc` masking in
    main.py's validation handler specifically: `custom: dict[str, str]`
    fails pydantic's own type coercion for a non-string value, and the
    handler keeps the dict key out of `loc`."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": {"Not a real column name": 5}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 422, resp.text
    assert "Not a real column name" not in resp.text
    detail = resp.json()["detail"][0]
    assert detail["loc"][0] == "body"
    assert detail["loc"][1] == "custom"
    assert detail["loc"][2] == "*"


def test_office_custom_phi_shaped_key_is_refused_by_the_door_check(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": {SYNTHETIC_MRN: "x"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 422, resp.text
    assert SYNTHETIC_MRN not in resp.text
    assert resp.json()["detail"][0]["type"] == "phi_refused"


# --- a value_error's `msg` never carries a submitted value, only an
# allow-listed fixed sentence or the generic fallback. ----------------------

def test_value_error_msg_drops_an_interpolated_identifier():
    """Direct unit test of `_rebuild_value_error_msg`. Stripping the pydantic
    prefix and capping the length is not enough: a validator that composed
    its ValueError from the bad value (a future one, or a bug in an existing
    one) would echo it straight into a 422. The allow-list turns any
    unrecognized shape -- including one with an interpolated identifier --
    into one fixed, generic sentence."""
    from app.main import _rebuild_value_error_msg
    out = _rebuild_value_error_msg("Value error, rejected SYNTHETIC SSN 000-00-0000")
    assert "000-00-0000" not in out
    assert "SYNTHETIC" not in out


# --- an uncaught DBAPIError never logs the driver's own message -------------

def test_db_error_guard_logs_only_the_error_class_and_pgcode(caplog):
    """psycopg2 inlines parameters client-side, so a DBAPIError's own
    str()/repr() can carry the offending row's text verbatim -- `hide_
    parameters=True` (db.py) hides only SQLAlchemy's own bound-parameter
    suffix, never the driver's own message. The middleware must log
    neither `str(exc)` nor `exc.orig`, only the exception class name and
    `pgcode`."""
    import asyncio

    from sqlalchemy.exc import DBAPIError
    from starlette.requests import Request

    from app import main as main_module

    orig = Exception(f"LINE 1: ...{SYNTHETIC_MRN}...")
    # 23502 (not-null), not 23505: a unique-key refusal answers 409 with a warning
    # (tests/test_check_constraint_shapes.py checks its log the same way); this test keeps the 500 path's log.
    orig.pgcode = "23502"
    forced = DBAPIError("INSERT INTO offices (notes) VALUES (%s)", {}, orig)

    async def _raise(_request):
        raise forced

    async def _run():
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
        return await main_module.db_error_guard(Request(scope), _raise)

    with caplog.at_level(logging.ERROR):
        response = asyncio.run(_run())

    assert response.status_code == 500
    assert SYNTHETIC_MRN not in caplog.text
    assert SYNTHETIC_MRN not in response.body.decode()
    assert "23502" in caplog.text
    assert type(orig).__name__ in caplog.text  # "Exception"


def test_db_error_guard_answers_503_for_a_disconnect_and_logs_no_message(caplog):
    """The pooler dropping a connection is not this application's bug, so
    the guard answers 503 with a retry hint there and keeps 500 for every other
    database error. Either way the driver's own message, which can carry the
    row's text verbatim, is never logged."""
    import asyncio

    from sqlalchemy.exc import DBAPIError
    from starlette.requests import Request

    from app import main as main_module

    orig = Exception(f"server closed the connection unexpectedly ...{SYNTHETIC_MRN}...")
    forced = DBAPIError("SELECT offices.notes FROM offices", {}, orig, connection_invalidated=True)

    async def _raise(_request):
        raise forced

    async def _run():
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
        return await main_module.db_error_guard(Request(scope), _raise)

    with caplog.at_level(logging.ERROR):
        response = asyncio.run(_run())

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert SYNTHETIC_MRN not in caplog.text
    assert SYNTHETIC_MRN not in response.body.decode()
    assert "disconnect=True" in caplog.text


def test_db_error_guard_lets_a_clean_response_through_unchanged():
    """Not a blanket exception handler -- anything other than a DBAPIError,
    and any ordinary successful call, passes through untouched."""
    import asyncio

    from starlette.requests import Request

    from app import main as main_module

    async def _ok(_request):
        return "an-ordinary-response"

    async def _run():
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
        return await main_module.db_error_guard(Request(scope), _ok)

    assert asyncio.run(_run()) == "an-ordinary-response"


# --- uvicorn's access log never carries a search-box query string -----------

def test_access_log_filter_strips_the_query_string(client):
    """`client` is unused beyond forcing `app.main` to have been imported --
    which registers the filter on the real "uvicorn.access" logger at
    import time -- so this exercises the actual object production uses,
    not a fresh instance."""
    logger = logging.getLogger("uvicorn.access")
    term = SYNTHETIC_MRN.replace(" ", "%20")
    with caplog_at_level_on_logger(logger, logging.INFO) as records:
        logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1", "GET", f"/offices?search_field=notes&name={term}", "1.1", 200,
        )
    assert len(records) == 1
    message = records[0].getMessage()
    assert "SYNTHETIC" not in message
    assert "search_field" not in message
    assert "/offices" in message
    assert "200" in message


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class caplog_at_level_on_logger:
    """A minimal stand-in for `caplog.at_level(..., logger=...)`: attaches a
    handler directly to `logger` for the block's duration. Used here instead
    of pytest's `caplog` fixture because this test cares about the *args*
    `record.args` the filter mutated, which `caplog.records` gives just as
    directly, but a dedicated handler makes the "attached to this exact
    logger object" relationship explicit."""

    def __init__(self, logger: logging.Logger, level: int):
        self.logger = logger
        self.level = level
        self.handler = _ListHandler()

    def __enter__(self):
        self._old_level = self.logger.level
        self.logger.setLevel(self.level)
        self.logger.addHandler(self.handler)
        return self.handler.records

    def __exit__(self, *exc):
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self._old_level)


def test_access_log_filter_leaves_a_query_free_record_and_odd_records_alone():
    """A direct unit test of the filter object itself: a path with no query
    string is untouched, and a record shaped nothing like uvicorn's 5-tuple
    access-log args -- the filter is registered on a real logger other code
    could also log through -- does not raise."""
    from app.main import _AccessLogNoQueryFilter

    filt = _AccessLogNoQueryFilter()

    clean = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1", "GET", "/offices", "1.1", 200), None,
    )
    assert filt.filter(clean) is True
    assert clean.args[2] == "/offices"

    odd = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain message", None, None)
    assert filt.filter(odd) is True
