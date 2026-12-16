"""
Writes the copy of the API's openapi.json that one fuzz pass reads (tools/api_fuzz_run.sh), with the ticket move fed
from the account's own lists.

POST /tickets/{ticket_id}/move needs two ids that agree: a ticket the account may move and an active queue other
than the ticket's own. Schemathesis's inferred links give one half per step (GET /tickets names the ticket, GET /teams
the queue; nothing names both), so on its own the move reaches 2xx only when a later step happens to pair them, or by
one request the coverage phase picks from captured values. This reads GET /teams and GET /tickets
as the account, right after the pass's reset, and adds:

  - examples on the move: every listed open ticket as `ticket_id` and every listed queue that takes tickets as the
    body's `team_id`, so the examples phase sends the pairs before any other route has changed a row;
  - links for the stateful phase: GET /teams -> move (the queue from the response, one link per listed ticket) and
    GET /tickets -> move (the ticket from the response, one link per listed queue).

Nothing is fixed to the seed: the ids come from the running API, so the same pass works on any database. An account
that lists nothing (refused, or no rows) gets the schema unchanged. A schema without the three routes fails, so a
renamed route is seen rather than left unfed.

POST /specialties and a merge's new target refuse a name off the standard vocabulary (409), so
the fuzzer's random names no longer reach either route's code. The same copy feeds both with the standard specialty
names GET /vocabulary/suggest lists to the account (kind=specialty, q=a, canonical entries only): a create of each, and
a merge of no sources into each, which writes the target row and the history line without using up a seeded row.
PATCH /specialties/rename refuses the same off-list `new_value` and answers 404 for an `old_value` the clinic does not
hold, so random pairs reach neither; it gets one example per listed specialty (GET /specialties) renamed onto a
standard name, paired in order.

POST /catalog/insurance-plans adds a plan only from the insurance tree's lines: a `ref_id` the list holds, or a
name the clinic holds or the tree spells; random input is neither. The copy gives it the line ids GET /catalog/insurers
lists to the account (at most MOST), one example each.

POST /requests/addition checks its `kind` by hand (a plain 400), so the schema declares it a free string and generated
bodies almost never name one of the three kinds. The copy gives the route one example per kind (an insurer with a line).

PUT /teams/{team_id}/members/{user_id} (Masters only) needs a working team and a clinic person. The seed makes team
"0" the Master triage team on purpose (the move's coverage pick), and the route refuses members there and on All staff
(409), so the fuzzer's own picks reached 2xx only by luck. The copy gives it the account's listed teams of kind
`team` that are not archived and the people GET /users lists that are not disabled (at most MOST each): path examples
for both and the body {"is_lead": false}, plus links GET /users -> the member PUT, one per listed team, the person
from the response.

    FUZZ_TOKEN=... python tools/api_fuzz_links.py FUZZ_URL OUT.json
"""
import json
import os
import sys
import urllib.error
import urllib.request

MOVE = ("/tickets/{ticket_id}/move", "post")
TEAMS = ("/teams", "get")
TICKET_LISTS = (("/tickets", "get"),)
OPEN_STATES = ("open", "in_progress", "waiting")  # app/ticket_flow.py OPEN_STATES
MOST = 6  # ids of each kind: 6 tickets x 6 queues stays a short examples phase
CREATE = ("/specialties", "post")
MERGE = ("/specialties/merge", "post")
RENAME = ("/specialties/rename", "patch")
SUGGEST = "/vocabulary/suggest?kind=specialty&q=a&limit=" + str(MOST)
ADDITION = ("/requests/addition", "post")
MEMBER = ("/teams/{team_id}/members/{user_id}", "put")
USERS = ("/users", "get")
PLAN_ADD = ("/catalog/insurance-plans", "post")
INSURERS = "/catalog/insurers"
ADDITION_EXAMPLES = ({"kind": "insurer", "text": "Synthetic reach insurer", "lines": ["Medicaid"]},
                     {"kind": "specialty", "text": "Synthetic reach specialty"},
                     {"kind": "town", "text": "Synthetic reach town"})


def fetch(url: str, token: str):
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError:
        return None


def listed(base: str, token: str) -> tuple[list[str], list[str]]:
    """(open ticket ids, queue ids that take tickets) the account can see, at most MOST of each."""
    teams = fetch(f"{base}/teams", token)
    tickets = fetch(f"{base}/tickets?view=all&limit=100", token)
    team_ids = [t["id"] for t in teams or [] if isinstance(t, dict) and t.get("takes_tickets") and not t.get("archived")]
    ticket_ids = [t["id"] for t in tickets or [] if isinstance(t, dict) and t.get("status") in OPEN_STATES]
    return ticket_ids[:MOST], team_ids[:MOST]


def standard_names(base: str, token: str) -> list[str]:
    """Standard specialty names the account's type-ahead offers, at most MOST (none when it is refused)."""
    answer = fetch(f"{base}{SUGGEST}", token)
    matches = answer.get("matches") if isinstance(answer, dict) else None
    return [m["canonical"] for m in matches or [] if isinstance(m, dict) and m.get("rule") == "canonical"
            and m.get("kind") == "specialty" and isinstance(m.get("canonical"), str)][:MOST]


def held_specialties(base: str, token: str) -> list[str]:
    """The specialty values GET /specialties lists to the account, at most MOST (none when it is refused)."""
    rows = fetch(f"{base}/specialties", token)
    return [r["value"] for r in rows if isinstance(r, dict) and isinstance(r.get("value"), str)][:MOST] \
        if isinstance(rows, list) else []


def operation(spec: dict, route: tuple[str, str]) -> dict:
    op = (spec.get("paths") or {}).get(route[0], {}).get(route[1])
    if not isinstance(op, dict):
        raise SystemExit(f"api_fuzz_links: the schema has no {route[1].upper()} {route[0]}; update tools/api_fuzz_links.py")
    return op


def _links(spec: dict, route: tuple[str, str]) -> dict:
    return operation(spec, route).setdefault("responses", {}).setdefault("200", {}).setdefault("links", {})


def add_links(spec: dict, ticket_ids: list[str], team_ids: list[str]) -> None:
    move = operation(spec, MOVE)
    for route in (TEAMS, *TICKET_LISTS):
        operation(spec, route)
    target = move["operationId"]
    # is_inferred lets Schemathesis read the `*` in a pointer as "any element" (it samples one per step).
    extension = {"is_inferred": True, "merge_body": True}
    for i, ticket_id in enumerate(ticket_ids):
        _links(spec, TEAMS)[f"MoveListedTicket{i}"] = {
            "operationId": target, "parameters": {"path.ticket_id": ticket_id},
            "requestBody": {"team_id": "$response.body#/*/id"}, "x-schemathesis": extension}
    for route in TICKET_LISTS:
        for i, team_id in enumerate(team_ids):
            _links(spec, route)[f"MoveToListedQueue{i}"] = {
                "operationId": target, "parameters": {"path.ticket_id": "$response.body#/*/id"},
                "requestBody": {"team_id": team_id}, "x-schemathesis": extension}
    for param in move.get("parameters", []):
        if param.get("in") == "path" and param.get("name") == "ticket_id" and ticket_ids:
            param["examples"] = {f"listed{i}": {"value": v} for i, v in enumerate(ticket_ids)}
    media = move.get("requestBody", {}).get("content", {}).get("application/json")
    if media is not None and team_ids:
        media["examples"] = {f"listed{i}": {"value": {"team_id": v}} for i, v in enumerate(team_ids)}


def add_standard_names(spec: dict, names: list[str]) -> None:
    """Examples on POST /specialties and POST /specialties/merge naming standard specialties."""
    create, merge = operation(spec, CREATE), operation(spec, MERGE)
    if not names:
        return
    for op, body in ((create, lambda n: {"value": n}), (merge, lambda n: {"source_values": [], "target_value": n})):
        media = op.get("requestBody", {}).get("content", {}).get("application/json")
        if media is None:
            raise SystemExit(f"api_fuzz_links: {op.get('operationId')} takes no JSON body; update tools/api_fuzz_links.py")
        media["examples"] = {f"standard{i}": {"value": body(n)} for i, n in enumerate(names)}


def add_rename_examples(spec: dict, held: list[str], names: list[str]) -> None:
    """Examples on PATCH /specialties/rename: a held specialty onto a standard name, paired in order."""
    media = operation(spec, RENAME).get("requestBody", {}).get("content", {}).get("application/json")
    if media is None:
        raise SystemExit("api_fuzz_links: PATCH /specialties/rename takes no JSON body; update tools/api_fuzz_links.py")
    pairs = list(zip(held, names))
    if pairs:
        media["examples"] = {f"held{i}": {"value": {"old_value": o, "new_value": n}} for i, (o, n) in enumerate(pairs)}


def listed_lines(base: str, token: str) -> list[str]:
    """The insurer line ids GET /catalog/insurers lists to the account, at most MOST (none when it is refused)."""
    rows = fetch(f"{base}{INSURERS}", token)
    return [r["ref_id"] for r in rows if isinstance(r, dict) and isinstance(r.get("ref_id"), str)][:MOST] \
        if isinstance(rows, list) else []


def add_plan_examples(spec: dict, ref_ids: list[str]) -> None:
    """One example body per listed line on POST /catalog/insurance-plans."""
    media = operation(spec, PLAN_ADD).get("requestBody", {}).get("content", {}).get("application/json")
    if media is None:
        raise SystemExit("api_fuzz_links: POST /catalog/insurance-plans takes no JSON body; update tools/api_fuzz_links.py")
    if ref_ids:
        media["examples"] = {f"line{i}": {"value": {"ref_id": r}} for i, r in enumerate(ref_ids)}


def add_addition_examples(spec: dict) -> None:
    """One example body per addition kind on POST /requests/addition."""
    media = operation(spec, ADDITION).get("requestBody", {}).get("content", {}).get("application/json")
    if media is None:
        raise SystemExit("api_fuzz_links: POST /requests/addition takes no JSON body; update tools/api_fuzz_links.py")
    media["examples"] = {f"kind{i}": {"value": dict(body)} for i, body in enumerate(ADDITION_EXAMPLES)}


def listed_members(base: str, token: str) -> tuple[list[str], list[str]]:
    """(working team ids, active person ids) the account lists, at most MOST of each (none when refused)."""
    teams = fetch(f"{base}/teams", token)
    people = fetch(f"{base}/users", token)
    team_ids = [t["id"] for t in teams if isinstance(t, dict) and t.get("kind") == "team" and not t.get("archived")] \
        if isinstance(teams, list) else []
    user_ids = [p["id"] for p in people if isinstance(p, dict) and isinstance(p.get("id"), str)
                and p.get("disabled_at") is None] if isinstance(people, list) else []
    return team_ids[:MOST], user_ids[:MOST]


def add_member_examples(spec: dict, team_ids: list[str], user_ids: list[str]) -> None:
    """Examples on PUT /teams/{team_id}/members/{user_id} (listed teams and people, body {"is_lead": false}) and
    links GET /users -> the member PUT, one per listed team."""
    member = operation(spec, MEMBER)
    operation(spec, USERS)
    if not team_ids or not user_ids:
        return
    for param in member.get("parameters", []):
        if param.get("in") != "path":
            continue
        if param.get("name") == "team_id":
            param["examples"] = {f"listed{i}": {"value": v} for i, v in enumerate(team_ids)}
        elif param.get("name") == "user_id":
            param["examples"] = {f"listed{i}": {"value": v} for i, v in enumerate(user_ids)}
    media = member.get("requestBody", {}).get("content", {}).get("application/json")
    if media is None:
        raise SystemExit("api_fuzz_links: PUT /teams/{team_id}/members/{user_id} takes no JSON body; "
                         "update tools/api_fuzz_links.py")
    media["examples"] = {"member": {"value": {"is_lead": False}}}
    target = member["operationId"]
    extension = {"is_inferred": True, "merge_body": True}
    for i, team_id in enumerate(team_ids):
        _links(spec, USERS)[f"PlaceOnListedTeam{i}"] = {
            "operationId": target, "parameters": {"path.team_id": team_id, "path.user_id": "$response.body#/*/id"},
            "x-schemathesis": extension}


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: FUZZ_TOKEN=... python tools/api_fuzz_links.py FUZZ_URL OUT.json")
    base, out = sys.argv[1].rstrip("/"), sys.argv[2]
    token = os.environ.get("FUZZ_TOKEN") or sys.exit("api_fuzz_links: FUZZ_TOKEN is not set")
    with urllib.request.urlopen(f"{base}/openapi.json", timeout=30) as response:
        spec = json.load(response)
    ticket_ids, team_ids = listed(base, token)
    add_links(spec, ticket_ids, team_ids)
    names = standard_names(base, token)
    add_standard_names(spec, names)
    held = held_specialties(base, token)
    add_rename_examples(spec, held, names)
    add_addition_examples(spec)
    lines = listed_lines(base, token)
    add_plan_examples(spec, lines)
    member_teams, member_people = listed_members(base, token)
    add_member_examples(spec, member_teams, member_people)
    with open(out, "w") as fh:
        json.dump(spec, fh)
    print(f"api_fuzz_links: move fed {len(ticket_ids)} ticket(s) x {len(team_ids)} queue(s); "
          f"specialty create and merge fed {len(names)} standard name(s); rename fed {min(len(held), len(names))} "
          f"pair(s); plan add fed {len(lines)} line(s); member place fed {len(member_teams)} team(s) x "
          f"{len(member_people)} person(s)")


if __name__ == "__main__":
    main()
