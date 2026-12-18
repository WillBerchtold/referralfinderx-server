"""How an "add" route says whether it stored something new.

The catalog creates (insurance plans, custom columns, locations) and the
specialty/subspecialty creates answer a name that is already there with the
stored entry and store nothing ("Already in your list"). `POST /teams` does
the same for an active team's name; the app turns its `existing` back into
the message "A team with that name already exists."

A scanner's User Agent Fuzzer replays the first create with several user
agents and compares each answer's status code and body with the first answer
(headers are never compared). A first create that answered 201 with every
replay answering 200 looks like a difference. So both answers are 201 with
the same body, and the difference travels in one response header:

    X-Add-Result: created    a new entry was stored
    X-Add-Result: existing   the name was already there; nothing was stored

An app that reads only the status shows "added" for a duplicate -- never an
error; an app that reads this header shows "Already in your list".
The header is in the CORS `expose_headers` list (app/main.py).
"""
from typing import Any

from fastapi import Response

ADD_RESULT_HEADER = "X-Add-Result"
CREATED = "created"
EXISTING = "existing"
DESCRIPTION = (
    f"The entry. `{ADD_RESULT_HEADER}: {CREATED}` when it was just stored; `{ADD_RESULT_HEADER}: {EXISTING}` "
    "when the name was already there (the stored entry, unchanged, nothing stored)."
)
# OpenAPI: the one success answer and its header.
RESPONSES: dict[int | str, dict[str, Any]] = {201: {"description": DESCRIPTION, "headers": {ADD_RESULT_HEADER: {
    "description": f"`{CREATED}` or `{EXISTING}`", "schema": {"type": "string", "enum": [CREATED, EXISTING]}}}}}


def created(response: Response, body):
    response.headers[ADD_RESULT_HEADER] = CREATED
    return body


def existing(response: Response, body):
    """The stored entry, answered exactly as its first create was (201)."""
    response.headers[ADD_RESULT_HEADER] = EXISTING
    return body
